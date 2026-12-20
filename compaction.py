"""Bounded, restartable Parquet compaction. archive_parts is the live manifest."""

import argparse
import hashlib
import json
import logging
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import archive
import archive_metrics
from storage import DATA, database, encode, now_ms, put


MAX_FILES = 128
MAX_ROWS = 100_000
MAX_BYTES = 16 * 1024**2
MAX_DECODED = 40 * 1024**2
HOUR = 3_600_000
RESERVE = 512 * 1024**2
COLUMNS = 'path,day,market,kind,first_id,last_id,rows,bytes,checksum,created_ms'


class Part(NamedTuple):
    path: str
    day: str
    market: str
    kind: str
    first: int
    last: int
    rows: int
    size: int
    checksum: str
    created: int

    @property
    def group(self):
        return self.day, self.market, self.kind

    def file(self, root):
        if self.path != archive.part_path(self.group, self.first, self.last):
            raise ValueError(f'归档路径与索引不符: {self.path}')
        return archive.local_path(root, self.path)

    def checked_bytes(self, root):
        path = self.file(root)
        if path.stat().st_size != self.size:
            raise ValueError(f'归档大小不符: {self.path}')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.checksum:
            raise ValueError(f'归档 SHA-256 不符: {self.path}')
        return data

    def read(self, root):
        return self.validate(self.checked_bytes(root))

    def validate(self, data):
        """Validate the Parquet contents after the caller has checked size and digest."""
        import pyarrow.compute as pc
        table = archive.read_table(data)
        if table.num_rows != self.rows or not self.rows or not table.schema.equals(archive.schema()):
            raise ValueError(f'归档行数或字段不符: {self.path}')
        ids = table['id']
        if (ids.null_count or ids[0].as_py() != self.first or ids[-1].as_py() != self.last
                or self.rows > 1 and not pc.all(pc.greater(ids.slice(1), ids.slice(0, self.rows-1))).as_py()):
            raise ValueError(f'归档事件序号不符: {self.path}')
        for key in ('day', 'market', 'kind'):
            if table[key].unique().to_pylist() != [getattr(self, key)]:
                raise ValueError(f'归档分区不符: {self.path}')
        return table


def indexed(db, path):
    row = db.execute(f'SELECT {COLUMNS} FROM archive_parts WHERE path=?', (path,)).fetchone()
    return Part(*row) if row else None


def _catalog(db, after):
    # Canonical paths already sort by partition, then zero-padded first ID. Do not
    # hold a WAL read snapshot while processing files, or rescan the whole backlog.
    while True:
        page = db.execute(f'''SELECT {COLUMNS} FROM archive_parts WHERE path>?
                              ORDER BY path LIMIT 512''', (after,)).fetchall()
        for row in page:
            yield Part(*row)
        if len(page) < 512:
            return
        after = page[-1][0]


def candidates(db, after, now):
    batch = []
    rows = size = 0

    def ready(full=False):
        return len(batch) > 1 and (full or len(batch) >= 64 or now-batch[0].created >= HOUR)

    for part in _catalog(db, after):
        if not batch or part.day != batch[0].day:
            limit = archive_metrics.tier_for(part.day, now).source_bytes
        full = rows+part.rows > MAX_ROWS or size+part.size > limit
        if batch and (part.group != batch[0].group or full):
            if ready(full and part.group == batch[0].group):
                return batch
            batch = []
            rows = size = 0
        batch.append(part)
        rows += part.rows
        size += part.size
        if len(batch) == MAX_FILES:
            return batch
    return batch if ready() else []


def _combine(root, sources):
    pa, _ = archive._arrow()
    tables = []
    decoded = 0
    for i, part in enumerate(sources):
        if part.group != sources[0].group or (i and sources[i-1].last >= part.first):
            raise ValueError(f'归档分区混合或序号重叠: {part.path}')
        table = part.read(root)
        if i and decoded+table.nbytes > MAX_DECODED:
            break
        decoded += table.nbytes
        tables.append(table)
    return pa.concat_tables(tables), sources[:len(tables)]


def _switch(db, sources, target, profile):
    # Keep both tables and the cleanup intent in ONE synchronous commit. In
    # particular, an ID range is not a key: partitions have interleaved IDs.
    with db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute(f'''SELECT {COLUMNS} FROM archive_parts
            WHERE path BETWEEN ? AND ? ORDER BY path''', (sources[0].path, sources[-1].path)).fetchall()
        if current != sources:
            raise RuntimeError('合并时源分片索引已变化')
        db.executemany('DELETE FROM archive_parts WHERE path=?', ((part.path,) for part in sources))
        db.execute(f'INSERT INTO archive_parts ({COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?)', target)
        archive_metrics.record(db, target.path, profile)
        db.execute('''INSERT INTO archive_savings VALUES(1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            parts=parts+excluded.parts,rows=rows+excluded.rows,bytes=bytes+excluded.bytes,updated=excluded.updated''',
                   (len(sources)-1, target.rows, sum(part.size for part in sources)-target.size, now_ms()))
        updated = db.execute('UPDATE archive_merge SET target=? WHERE id=1 AND sources=? AND target IS NULL',
                             (encode(target), encode(sources)))
        if updated.rowcount != 1:
            raise RuntimeError('合并日志已变化')


def _cleanup(db, root, sources, target):
    # The committed output, including its digest, is authoritative after a
    # restart. Never retire a file just because a similarly named one exists.
    if (indexed(db, target.path) != target or target.rows != sum(p.rows for p in sources)
            or (target.first, target.last) != (sources[0].first, sources[-1].last)):
        raise RuntimeError('合并结果未登记或日志不符，暂停清理')
    target.checked_bytes(root)
    for part in sources:
        if part.group != target.group or indexed(db, part.path) is not None:
            raise RuntimeError(f'不能清理仍在使用的归档: {part.path}')
        path = part.file(root)
        try:
            part.checked_bytes(root)
        except FileNotFoundError:
            continue  # Already removed before an interruption.
        path.unlink()
    archive.sync_dir(target.file(root).parent)
    with db:
        db.execute('DELETE FROM archive_merge WHERE id=1')


def _merge(db, root, sources, resume):
    free = min(shutil.disk_usage(path).free for path in (root, root/'archive'))
    if free < RESERVE + 2*sum(part.size for part in sources):
        raise OSError('可用空间不足，暂停合并并保留源文件，请扩容')
    table, selected = _combine(root, sources)
    if resume and selected != sources:
        raise ValueError('未完成的合并批次与日志不符')
    if len(selected) < 2:
        return selected
    first, last = selected[0], selected[-1]
    path = archive.part_path(first.group, first.first, last.last)
    profile = archive_metrics.profile(table)
    if not resume:
        if archive.local_path(root, path).exists():
            raise FileExistsError(f'保留未登记的同名文件，跳过本批: {path}')
        # Pin the exact input set before creating a final path. Even if new
        # events arrive during downtime, recovery retries this same output.
        with db:
            db.execute('INSERT INTO archive_merge(id,sources) VALUES(1,?)', (encode(selected),))
    # The intent pins rows, not a codec level. Across a tier rollover (or a
    # downgrade), publish reuses an existing output only after row comparison.
    tier = archive_metrics.tier_for(first.day, now_ms())
    size, digest = archive.publish(root, path, table, level=tier.level)
    target = Part(path, *first.group, first.first, last.last, table.num_rows, size, digest,
                  max(part.created for part in selected))
    target.checked_bytes(root)
    if size > MAX_BYTES:
        # Re-encoding is not guaranteed to shrink its inputs. Never switch to a
        # file too large for historical playback or let this intent block every
        # other partition. Retain both the sources and the unregistered output.
        with db:
            db.execute('DELETE FROM archive_merge WHERE id=1 AND sources=? AND target IS NULL', (encode(selected),))
        raise ValueError(f'合并结果超出大小限制，保留源分片和未登记输出: {path}')
    _switch(db, selected, target, profile)
    _cleanup(db, root, selected, target)
    return selected


@dataclass
class Sweep:
    after: str = ''
    profile_after: str = ''
    profiling: bool = False


def compact_once(db, root=DATA, sweep=None):
    """Resume the durable intent first, then process at most one bounded batch."""
    root = Path(root)
    sweep = sweep or Sweep()
    with archive.exclusive(root, 'archive-compaction'):
        if db.execute('PRAGMA synchronous').fetchone()[0] < 2:
            raise RuntimeError('合并必须启用 SQLite synchronous=FULL')
        intent = db.execute('SELECT sources,target FROM archive_merge WHERE id=1').fetchone()
        if intent:
            sources = [Part(*row) for row in json.loads(intent[0])]
            if intent[1]:
                _cleanup(db, root, sources, Part(*json.loads(intent[1])))
            else:
                _merge(db, root, sources, resume=True)
            sweep.after = sources[-1].path
            return True
        while not sweep.profiling:
            sources = candidates(db, sweep.after, now_ms())
            if not sources:
                sweep.profiling = True
                break
            # A damaged input must not starve later partitions. Retry it in the
            # next pass; a published output instead always takes priority above.
            sweep.after = sources[-1].path
            selected = _merge(db, root, sources, resume=False)
            sweep.after = selected[-1].path
            if len(selected) >= 2:
                return True
        # A legacy day may contain just one part. Check and count it too, without
        # rewriting the only copy. Do this after the high-volume merge queue.
        paths = archive_metrics.unprofiled(db, 8, sweep.profile_after)
        for path in paths:
            sweep.profile_after = path
            source = indexed(db, path)
            profile = archive_metrics.profile(source.read(root))
            with db:
                archive_metrics.record(db, path, profile)
        return bool(paths)


def status(db, state, error):
    saved = db.execute('SELECT parts,rows,bytes,updated FROM archive_savings WHERE id=1').fetchone()
    parts, rows, size, updated = saved or (0, 0, 0, None)
    pending = db.execute('SELECT sources FROM archive_merge WHERE target IS NOT NULL').fetchone()
    return dict(state=state, error=error or None, mergedParts=parts, verifiedRows=rows, savedBytes=size,
                pendingCleanup=len(json.loads(pending[0])) if pending else 0, lastMergeMs=updated)


def run(stop):
    """Separate connection and pacing; never delay the raw queue's heartbeat."""
    db = database()
    sweep = Sweep()
    enabled = os.environ.get('MDH_COMPACTION', '1') != '0'
    try:
        while not stop.is_set():
            try:
                worked = enabled and compact_once(db, DATA, sweep)
                state = 'working' if worked else 'idle' if enabled else 'disabled'
                failure = None
            except BlockingIOError:
                # A backup can pin the active files with a shared maintenance lock.
                state, worked, failure = 'waiting', False, None
            except Exception as error:
                logging.exception('archive compaction failed')
                failure = str(error)[:500] or type(error).__name__
                state, worked = 'blocked', True
            try:
                with db:
                    put(db, '', 'compaction', now_ms(), status(db, state, failure))
            except Exception:
                logging.exception('cannot update compaction status')
            if not worked:
                sweep = Sweep()
            stop.wait(30 if not worked or state == 'blocked' else 0.25)
    finally:
        db.close()


def verify(root=DATA, stop=None):
    """Audit a stopped volume or consistent snapshot, without draining or merging."""
    uri = (root/'market.sqlite3').resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        count = rows = size = 0
        previous = None
        for part in _catalog(db, ''):
            if stop is not None and stop.is_set():
                raise InterruptedError('归档校验已中断')
            if previous and previous.group == part.group and previous.last >= part.first:
                raise ValueError(f'分片序号范围重叠: {part.path}')
            part.read(root)
            count += 1
            rows += part.rows
            size += part.size
            previous = part
        if archive_metrics.totals(db)[:3] != (count, rows, size):
            raise ValueError('归档索引与汇总不一致')
        pending = db.execute('SELECT count(*) FROM raw_events').fetchone()[0]
        if (db.execute("SELECT 1 FROM sqlite_master WHERE name='queue_totals'").fetchone()
                and db.execute('SELECT rows FROM queue_totals WHERE id=1').fetchone() != (pending,)):
            raise ValueError('待归档计数不一致')
        return dict(parts=count, archivedRows=rows, sizeBytes=size, pendingRows=pending)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='校验静态数据卷中全部已登记的分片，遇到异常即停止')
    parser.add_argument('--verify', action='store_true', required=True)
    parser.parse_args()
    print(encode(verify()))
