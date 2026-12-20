"""Crash-safe, daily Parquet archival for high-frequency raw market events."""

import fcntl
import hashlib
import os
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import archive_metrics
import stream_quality
import telemetry
from storage import DATA, database, now_ms


FIELDS = ('id', 'day', 'source', 'market', 'symbol', 'kind', 'event_time', 'received', 'event_key', 'payload')


def _arrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as error:
        raise RuntimeError('Parquet 归档需要 pyarrow') from error
    return pa, pq


def schema():
    pa, _ = _arrow()
    return pa.schema([(name, pa.int64() if name in ('id', 'event_time', 'received') else pa.string())
                      for name in FIELDS])


@contextmanager
def exclusive(root, name):
    with (root/f'.{name}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def part_path(group, first, last):
    day, market, kind = group
    if not all(re.fullmatch(r'[a-zA-Z0-9:_-]+', value) for value in group) or not 0 < first <= last:
        raise ValueError('归档分区或事件序号不合法')
    return f'archive/date={day}/market={market}/kind={kind}/part-{first:020d}-{last:020d}.parquet'


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def local_path(root, relative, create=False):
    path = root
    for name in Path(relative).parts:
        if name == '..' or os.path.isabs(name):
            raise ValueError('归档路径越界')
        path = path/name
        if path.is_symlink():
            raise ValueError(f'归档路径含符号链接: {relative}')
        if create and path != root/relative and not path.exists():
            path.mkdir(exist_ok=True)
            sync_dir(path.parent)
    return path


def read_table(data):
    pa, pq = _arrow()
    # ParquetFile reads exactly the stored fields, not extra Hive directory columns.
    with pq.ParquetFile(pa.BufferReader(data), page_checksum_verification=True) as reader:
        return reader.read(use_threads=False)


def publish(root, relative, table, level):
    """Publish without replacing an existing file, including a prior attempt's output."""
    _, pq = _arrow()
    target = local_path(root, relative, create=True)
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.mdh-', suffix='.tmp') as temporary:
            pq.write_table(table, temporary, compression='zstd', compression_level=level,
                           use_dictionary=['day', 'source', 'market', 'symbol', 'kind'],
                           write_page_checksum=True, write_statistics=['id', 'event_time', 'received', 'symbol'])
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.seek(0)
            data = temporary.read()
            if not read_table(data).equals(table):
                raise ValueError(f'归档写入回读不一致: {relative}')
            os.link(temporary.name, target)
    else:
        with target.open('rb') as previous:
            data = previous.read()
            if not read_table(data).equals(table):
                raise ValueError(f'同名归档内容不一致: {relative}')
            os.fsync(previous.fileno())
    sync_dir(target.parent)
    return len(data), hashlib.sha256(data).hexdigest()


def _write_part(root, group, rows):
    pa, _ = _arrow()
    relative = part_path(group, rows[0][0], rows[-1][0])
    columns = {name: [row[index] for row in rows] for index, name in enumerate(FIELDS)}
    table = pa.Table.from_pydict(columns, schema=schema())
    size, checksum = publish(root, relative, table, level=3)
    return relative, size, checksum, archive_metrics.profile(table)


def archive_once(db, root=DATA, limit=10000):
    # Do not allow a concurrent manual drain to claim the same queue prefix.
    with exclusive(Path(root), 'archive-writer'):
        return _archive_once(db, Path(root), limit)


def _archive_once(db, root, limit):
    # A crash can leave a subset of the files already published. Freeze the
    # exact prefix so incoming events or a changed batch size cannot rename it.
    intent = db.execute('SELECT first_id,last_id,rows FROM archive_write WHERE id=1').fetchone()
    if intent:
        head = db.execute('SELECT min(id) FROM raw_events').fetchone()[0]
        if head is None or head > intent[0]:
            # A rollback to v1.0.0 may have consumed part or all of the prefix.
            # Never delete files left behind by an older writer.
            with db:
                db.execute('DELETE FROM archive_write WHERE id=1')
            intent = None
    rows = db.execute('''SELECT id,day,source,market,symbol,kind,event_time,received,event_key,payload
                         FROM raw_events ORDER BY id LIMIT ?''', (intent[2] if intent else limit,)).fetchall()
    if not rows:
        return 0
    bounds = (rows[0][0], rows[-1][0], len(rows))
    if intent and bounds != intent:
        raise RuntimeError('归档队列与未完成的批次不符')
    if not intent:
        with db:
            db.execute('INSERT INTO archive_write VALUES(1,?,?,?)', bounds)
    groups = defaultdict(list)
    for row in rows:
        groups[(row[1], row[3], row[5])].append(row)
    parts = []
    for group, grouped in groups.items():
        relative, size, checksum, profile = _write_part(root, group, grouped)
        parts.append((relative, *group, grouped[0][0], grouped[-1][0], len(grouped), size, checksum, profile))
    created = now_ms()
    timings = {}
    watermarks = {}
    metrics = telemetry.Batch()
    for _, _, source, market, symbol, kind, stamp, received, key, _ in rows:
        if source == 'websocket' and kind == 'kline_multi' and key:
            kind = key.partition(':')[0]
        # Bound index writes by the distinct streams in this batch. Never let
        # historical trade repairs or derived depth samples stand in for WS.
        if source in ('websocket', 'candle', 'series') and kind not in ('market5m', 'depth', 'spot:depth'):
            identity = symbol, source, market, kind
            watermarks[identity] = max(stamp, watermarks.get(identity, stamp))
        stream_quality.measure(timings, source, market, kind, 'archive', created-received)
        if source == 'websocket' and kind != 'aggTrade_invalid':
            metrics.archived(symbol, created-received)
    with db:
        for *part, profile in parts:
            db.execute('''INSERT INTO archive_parts
                (path,day,market,kind,first_id,last_id,rows,bytes,checksum,created_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', (*part, created))
            archive_metrics.record(db, part[0], profile)
            archive_metrics.intake(db, created, part[2], part[3], part[6], part[7], profile, event_day=part[1])
        stream_quality.record(db, timings, created)
        stream_quality.archived(db, watermarks, created)
        metrics.record(db, created)
        removed = db.execute('DELETE FROM raw_events WHERE id BETWEEN ? AND ?', (rows[0][0], rows[-1][0]))
        if removed.rowcount != len(rows):
            raise RuntimeError('归档队列已变化，取消本批登记')
        db.execute('DELETE FROM archive_write WHERE id=1')
    return len(rows)


def drain(root=DATA, limit=10000, batches=None):
    db = database(Path(root)/'market.sqlite3', initialize=True)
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
