"""Crash-safe, daily Parquet archival for high-frequency raw market events."""

import hashlib
import os
from collections import defaultdict
from pathlib import Path

from storage import DATA, database, now_ms


FIELDS = ('id', 'day', 'source', 'market', 'symbol', 'kind', 'event_time', 'received', 'event_key', 'payload')


def _arrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise RuntimeError('Parquet 归档需要 pyarrow') from error
    return pa, pq


def _write_part(root, group, rows):
    pa, pq = _arrow()
    day, market, kind = group
    first, last = rows[0][0], rows[-1][0]
    relative = Path('archive')/f'date={day}'/f'market={market}'/f'kind={kind}'/f'part-{first:020d}-{last:020d}.parquet'
    target = root/relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temporary = target.with_suffix(f'.{os.getpid()}.tmp')
        columns = {name: [row[index] for row in rows] for index, name in enumerate(FIELDS)}
        schema = pa.schema([
            ('id', pa.int64()), ('day', pa.string()), ('source', pa.string()), ('market', pa.string()),
            ('symbol', pa.string()), ('kind', pa.string()), ('event_time', pa.int64()),
            ('received', pa.int64()), ('event_key', pa.string()), ('payload', pa.string()),
        ])
        table = pa.Table.from_pydict(columns, schema=schema)
        pq.write_table(table, temporary, compression='zstd', use_dictionary=['source', 'market', 'symbol', 'kind'])
        os.replace(temporary, target)
    digest = hashlib.sha256()
    with target.open('rb') as source:
        for block in iter(lambda: source.read(1024*1024), b''):
            digest.update(block)
    checksum = digest.hexdigest()
    return relative.as_posix(), target.stat().st_size, checksum


def archive_once(db, root=DATA, limit=10000):
    rows = list(db.execute('''SELECT id,day,source,market,symbol,kind,event_time,received,event_key,payload
                              FROM raw_events ORDER BY id LIMIT ?''', (limit,)))
    if not rows:
        return 0
    groups = defaultdict(list)
    for row in rows:
        groups[(row[1], row[3], row[5])].append(row)
    parts = []
    for group, grouped in groups.items():
        relative, size, checksum = _write_part(Path(root), group, grouped)
        parts.append((*group, grouped[0][0], grouped[-1][0], len(grouped), relative, size, checksum))
    created = now_ms()
    with db:
        db.executemany('''INSERT OR IGNORE INTO archive_parts
            (day,market,kind,first_id,last_id,rows,path,bytes,checksum,created_ms)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
            ((day, market, kind, first, last, count, path, size, checksum, created)
             for day, market, kind, first, last, count, path, size, checksum in parts))
        db.execute('DELETE FROM raw_events WHERE id BETWEEN ? AND ?', (rows[0][0], rows[-1][0]))
    return len(rows)


def drain(root=DATA, limit=10000, batches=None):
    db = database()
    total = 0
    try:
        while batches is None or batches > 0:
            count = archive_once(db, root, limit)
            total += count
            if not count:
                break
            if batches is not None:
                batches -= 1
        return total
    finally:
        db.close()


if __name__ == '__main__':
    print(f'archived rows: {drain()}')
