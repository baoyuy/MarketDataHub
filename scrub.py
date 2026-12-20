"""Read-only rolling audit of active Parquet files and isolated snapshot extraction."""

import argparse
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import archive
import backup
import compaction
from storage import DATA, DAY, database, encode, now_ms


PAGE = 8
BACKLOG = 50_000
MAX_PART = 64 * 1024**2


def initialize(db):
    db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS archive_scrub(
            id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL, requested INTEGER DEFAULT 0,
            updated INTEGER, started INTEGER, finished INTEGER, cursor TEXT, horizon TEXT,
            checked INTEGER DEFAULT 0, bytes INTEGER DEFAULT 0, failed INTEGER DEFAULT 0);
        INSERT OR IGNORE INTO archive_scrub(id,state) VALUES(1,'idle');
        CREATE TABLE IF NOT EXISTS archive_faults(
            id INTEGER PRIMARY KEY, path TEXT NOT NULL, checksum TEXT NOT NULL,
            reason TEXT NOT NULL, opened INTEGER NOT NULL, updated INTEGER NOT NULL, resolved INTEGER);
        CREATE UNIQUE INDEX IF NOT EXISTS archive_fault_open ON archive_faults(path) WHERE resolved IS NULL;
        CREATE INDEX IF NOT EXISTS archive_fault_recent ON archive_faults(updated,id) WHERE resolved IS NULL;
        CREATE TABLE IF NOT EXISTS scrub_observations(
            day INTEGER, symbol TEXT, checks INTEGER, failed INTEGER,
            PRIMARY KEY(day,symbol)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS archive_fault_retired AFTER DELETE ON archive_parts BEGIN
            UPDATE archive_faults SET resolved=CAST(strftime('%s','now') AS INTEGER)*1000
                WHERE path=OLD.path AND resolved IS NULL;
        END;
        COMMIT;
    ''')


def _ready(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_scrub'").fetchone()


def has_faults(db):
    return bool(_ready(db) and db.execute('SELECT 1 FROM archive_faults WHERE resolved IS NULL LIMIT 1').fetchone())


def status(db):
    result = dict(state='idle', updated=None, started=None, finished=None, checked=0, bytes=0,
                  failed=0, open=0, issues=[], requested=False)
    if not _ready(db):
        return result
    row = db.execute('''SELECT state,updated,started,finished,checked,bytes,failed,requested
                        FROM archive_scrub WHERE id=1''').fetchone()
    result.update(zip(('state','updated','started','finished','checked','bytes','failed'), row))
    result['requested'] = bool(row[-1])
    result['open'] = db.execute('SELECT count(*) FROM archive_faults WHERE resolved IS NULL').fetchone()[0]
    for item in db.execute('''SELECT f.id,f.path,p.day,p.market,p.kind,f.updated,f.reason,f.checksum,p.first_id,p.last_id
            FROM archive_faults f JOIN archive_parts p ON p.path=f.path WHERE f.resolved IS NULL
            ORDER BY f.updated DESC,f.id DESC LIMIT 20'''):
        i, path, day, market, kind, stamp, reason, checksum, first, last = item
        try:
            if path != archive.part_path((day, market, kind), first, last):
                raise ValueError
        except (ValueError, TypeError):
            path, day, market, kind = '', '', '', ''
        if not isinstance(checksum, str) or not re.fullmatch('[0-9a-f]{64}', checksum):
            checksum = ''
        result['issues'].append(dict(id=i, path=path, day=day, market=market, kind=kind,
                                     updated=stamp, reason=reason, checksum=checksum))
    return result


def request(db, now):
    if not _ready(db) or not db.execute('''UPDATE archive_scrub SET requested=1,updated=?
            WHERE id=1 AND requested=0 AND state NOT IN ('running','waiting')''', (now,)).rowcount:
        raise ValueError('巡检已安排或采集器尚未升级，请稍后查看。')


def _check(part, root):
    # Never expose the original exception (absolute paths, OS errors or file data) to Web.
    try:
        backup._file(part.file(root))
        data = part.checked_bytes(root)
        pa, _ = archive._arrow()
        try:
            part.validate(data)
        except pa.ArrowException:
            return 'Parquet 解码或页面校验异常'
    except InterruptedError:
        raise
    except FileNotFoundError:
        return '文件缺失'
    except PermissionError:
        return '无读取权限'
    except OSError:
        return '文件或 Parquet 页读取失败'
    except (ValueError, TypeError, IndexError, KeyError, OverflowError, NotImplementedError) as exc:
        if str(exc).startswith('归档 SHA-256'):
            return 'SHA-256 校验不符'
        if str(exc).startswith('归档大小'):
            return '文件大小不符'
        return '路径、分区或 Parquet 内容异常'
    return None


def step(db, root, now, stop=None):
    """One worker. Snapshot the last path, not a long-lived WAL read transaction."""
    state, requested, finished, after, horizon = db.execute('''SELECT state,requested,finished,cursor,horizon
        FROM archive_scrub WHERE id=1''').fetchone()
    if state not in ('running','waiting'):
        if not requested and finished is not None and 0 <= now-finished < DAY:
            return False
        after = ''
        horizon = db.execute('SELECT max(path) FROM archive_parts').fetchone()[0] or ''
        with db:
            db.execute('DELETE FROM scrub_observations WHERE day<?', (now//DAY-6,))
            db.execute('''UPDATE archive_scrub SET state='running',requested=0,started=?,updated=?,finished=NULL,
                          checked=0,bytes=0,failed=0,cursor='',horizon=? WHERE id=1''', (now,now,horizon))
    if db.execute('SELECT rows FROM queue_totals WHERE id=1').fetchone()[0] >= BACKLOG:
        if state != 'waiting':
            with db:
                db.execute("UPDATE archive_scrub SET state='waiting',updated=? WHERE id=1", (now,))
        return False
    page = db.execute(f'''SELECT {compaction.COLUMNS} FROM archive_parts WHERE path>? AND path<=?
                          ORDER BY path LIMIT ?''', (after,horizon,PAGE)).fetchall()
    results, size = [], 0
    for row in page:
        if stop is not None and stop.is_set():
            return False  # Re-read at most this page, never advance past an unchecked file.
        part = compaction.Part(*row)
        # SQLite's legacy manifest is not STRICT. One malformed value must not
        # break page accounting and trap the cursor at the same file forever.
        if type(part.size) is not int or part.size <= 0:
            results.append((part, '索引大小无效'))
            continue
        if part.size > MAX_PART:
            results.append((part, '超出在线巡检大小上限，需离线核验'))
            continue
        if results and size+part.size > compaction.MAX_BYTES:
            break
        results.append((part, _check(part, root)))
        size += part.size
    with db:
        db.execute('BEGIN IMMEDIATE')
        checked = failed = verified = 0
        for part, reason in results:
            after = part.path
            # Merge retires a path in SQL before unlinking it. Revalidate only
            # after the I/O so a concurrent switch is neither blocked nor a fault.
            if compaction.indexed(db, after) != part:
                continue
            checked += 1
            # Attribute only parts with an actual symbol profile. Do not assume
            # that a successful global sweep proves anything for an unseen pair.
            db.execute('''INSERT INTO scrub_observations
                SELECT ?,key,1,? FROM archive_profiles,json_each(
                    CASE WHEN json_valid(symbols) THEN symbols ELSE '{}' END) WHERE archive_profiles.path=?
                ON CONFLICT(day,symbol) DO UPDATE SET checks=checks+1,failed=failed+excluded.failed''',
                       (now//DAY, int(bool(reason)), after))
            if reason:
                failed += 1
                db.execute('''INSERT INTO archive_faults(path,checksum,reason,opened,updated) VALUES(?,?,?,?,?)
                    ON CONFLICT(path) WHERE resolved IS NULL DO UPDATE SET
                    checksum=excluded.checksum,reason=excluded.reason,updated=excluded.updated''',
                           (after,part.checksum,reason,now,now))
            else:
                verified += part.size
                db.execute('UPDATE archive_faults SET resolved=? WHERE path=? AND resolved IS NULL', (now,after))
        more = bool(db.execute('SELECT 1 FROM archive_parts WHERE path>? AND path<=? LIMIT 1',
                               (after,horizon)).fetchone())
        state = 'running' if more else 'error' if has_faults(db) else 'done'
        db.execute('''UPDATE archive_scrub SET state=?,updated=?,finished=?,cursor=?,checked=checked+?,
                      bytes=bytes+?,failed=failed+? WHERE id=1''',
                   (state,now,None if more else now,after,checked,verified,failed))
    return more


def run(stop):
    with closing(database()) as db:
        while not stop.is_set():
            try:
                more = step(db, DATA, now_ms(), stop)
            except Exception:
                db.rollback()
                logging.exception('archive scrub delayed')
                more = False
            stop.wait(1 if more else 15)


def restore(snapshot, relative, destination, checksum=None):
    """Verify just the catalog and requested file, even if another file is damaged."""
    root = backup._directory(snapshot)
    dest = backup._target(root, destination)
    if DATA.is_dir():
        backup._target(DATA.resolve(), dest)
    meta = backup._read_json(root/backup.MANIFEST)
    path = backup._file(root/backup.DB)
    if (meta.get('format') != 1 or meta.get('database') != backup._copy(path)
            or any(os.path.lexists(root/(backup.DB+s)) for s in ('-wal','-shm','-journal'))):
        raise ValueError('备份数据库与清单不符')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1', uri=True)) as db:
        part = compaction.indexed(db, relative)
    if not part or (checksum is not None and part.checksum != checksum):
        raise ValueError('清单无此分片或 SHA-256 与待恢复版本不同')
    source = backup._file(part.file(root))
    if type(part.size) is not int or not 0 < part.size <= MAX_PART or source.stat().st_size != part.size:
        raise ValueError('归档大小不符或超出单片恢复上限')
    backup._space(dest.parent, part.size)
    with backup._exclusive(dest.parent), backup._publish(dest) as stage:
        if backup._copy(source, stage/part.path) != [part.size,part.checksum]:
            raise ValueError('归档分片校验失败')
        part.read(stage)
    return dict(path=part.path, checksum=part.checksum, rows=part.rows, bytes=part.size)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='仅从已有快照恢复一个已登记分片至独立新目录')
    parser.add_argument('operation', choices=['restore'])
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('relative')
    parser.add_argument('destination', type=Path)
    parser.add_argument('--checksum', help='必须匹配的在线索引 SHA-256')
    args = parser.parse_args()
    print(encode(restore(args.snapshot, args.relative, args.destination, args.checksum)))
