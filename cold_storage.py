"""Opt-in, bounded replication of registered Parquet parts. No eviction or live restore."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager, nullcontext
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import archive
import backup
import compaction
from storage import DATA, DAY, database, encode, event_day, now_ms


STATUS = 'cold_storage_v1'
DEFAULT_LIMIT = 128
MAX_PART = 64 * 1024**2


def status(db):
    """Never expose the checkpoint, provider details, paths or exception text."""
    result = dict(state='idle', target=None, updated=None, copied=0, reused=0, bytes=0)
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return result
    row = db.execute('SELECT value FROM settings WHERE key=?', (STATUS,)).fetchone()
    if not row:
        return result
    try:
        saved = json.loads(row[0])
        if (saved['state'] not in ('running', 'done', 'partial', 'error') or saved['target'] not in ('local', 's3')
                or not all(type(saved[k]) is int and saved[k] >= 0 for k in ('copied', 'reused', 'bytes', 'updated'))):
            raise ValueError('冷副本统计无效')
        result.update({key: saved[key] for key in result})
        if result['state'] == 'running' and now_ms()-result['updated'] > DAY:
            result['state'] = 'error'
    except (ValueError, TypeError, KeyError, RecursionError):
        result['state'] = 'error'
    return result


def _save(db, progress, state, checkpoint=None, cursor=None):
    progress.update(state=state, updated=now_ms())
    with db:
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (STATUS, encode(progress)))
        if checkpoint:
            if cursor:
                db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (checkpoint, cursor))
            else:
                db.execute('DELETE FROM settings WHERE key=?', (checkpoint,))


@contextmanager
def _exclusive(root):
    fd = os.open(root/'.cold-storage.lock', os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('冷副本锁异常')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _catalog(root):
    for suffix in ('-wal', '-shm', '-journal'):
        path = root/(backup.DB+suffix)
        if os.path.lexists(path):
            backup._file(path)
    return backup._file(root/backup.DB)


def _key(root, part):
    part.file(root)  # Validate catalog path even if the original was lost.
    if not 0 < part.size <= MAX_PART or not re.fullmatch('[0-9a-f]{64}', part.checksum):
        raise ValueError('归档大小或校验值无效')
    return f'sha256/{part.checksum[:2]}/{part.checksum}.parquet'


class _Local:
    def __init__(self, root, location):
        if not Path(location).is_absolute():
            raise ValueError('冷副本目录需要绝对路径')
        self.directory = backup._backup_dir(root, location)
        info = self.directory.stat()
        self.identity = [str(self.directory), info.st_dev, info.st_ino]

    def transfer(self, key, size, data, source):
        path = archive.local_path(self.directory, key, create=data is not None)
        copied = False
        if data is not None and not path.exists():
            backup._space(path.parent, size)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.mdh-cold-') as temp:
                temp.write(data)
                temp.flush()
                os.fsync(temp.fileno())
                os.link(temp.name, path)  # Atomic create only; never replace a previous copy.
            archive.sync_dir(path.parent)
            copied = True
        with backup._read(path) as stored:
            info = os.fstat(stored.fileno())
            if info.st_size != size or source and os.path.samestat(info, source):
                raise ValueError('冷副本长度不匹配或与在线文件共用存储')
            return copied, stored.read(size+1)


class _S3:
    directory = None

    def __init__(self, location):
        from pyarrow import fs

        # Never delegate URI parsing to a provider: credentials, arbitrary
        # query options, insecure transports and path traversal are not inputs.
        if (not re.fullmatch(r's3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9](?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*/?', location)
                or len(location) > 768 or '..' in location.split('/')[2]):
            raise ValueError('S3 路径格式无效')
        if os.environ.get('AWS_ENDPOINT_URL') or os.environ.get('AWS_ENDPOINT_URL_S3'):
            raise ValueError('自定义 S3 端点请使用 MDH_S3_ENDPOINT')
        url = os.environ.get('MDH_S3_ENDPOINT', '')
        endpoint = None
        if url:
            if not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/?', url) or urlsplit(url).port == 0:
                raise ValueError('S3 端点仅支持 HTTPS 域名和可选端口')
            endpoint = urlsplit(url).netloc
        self.prefix = location[5:].rstrip('/')
        self.identity = [self.prefix, endpoint]
        self.fs = fs.S3FileSystem(scheme='https', endpoint_override=endpoint, background_writes=False)

    def transfer(self, key, size, data, source):
        from pyarrow.fs import FileType

        path = f'{self.prefix}/{key}'
        info = self.fs.get_file_info(path)
        copied = False
        if data is not None and info.type == FileType.NotFound:
            # Arrow has no conditional PUT. Require a dedicated single-writer
            # prefix. All retries use the same verified content-addressed key.
            with self.fs.open_output_stream(path, compression=None) as out:
                out.write(data)
            copied = True
        elif info.type != FileType.File or info.size != size:
            raise ValueError('S3 冷副本缺失或长度不匹配')
        with self.fs.open_input_stream(path, compression=None) as stored:
            return copied, stored.read(size+1)


def _store(root, location):
    return _S3(location) if location.startswith('s3://') else _Local(root, location)


def _transfer(store, key, part, data=None, source=None):
    copied, received = store.transfer(key, part.size, data, source)
    if len(received) != part.size or hashlib.sha256(received).hexdigest() != part.checksum:
        raise ValueError('冷副本回读校验失败')
    return copied, received


def _bounds(start, end):
    start = '0001-01-01' if start is None else start
    end = event_day(now_ms()-90*DAY) if end is None else end
    if start > end or any(date.fromisoformat(d).isoformat() != d for d in (start, end)):
        raise ValueError('请按 YYYY-MM-DD 指定有效的 UTC 日期范围')
    return f'archive/date={start}/', f'archive/date={end}/\uffff'


def _run(db, root, store, start, end, limit, progress):
    lower, upper = _bounds(start, end)
    # Use the *requested* range: a moving default UTC cutoff must not reset
    # in-progress scans at midnight. Different destinations have separate cursors.
    scope = encode([store.identity, start, end]).encode()
    checkpoint = STATUS+':'+hashlib.sha256(scope).hexdigest()
    row = db.execute('SELECT value FROM settings WHERE key=?', (checkpoint,)).fetchone()
    cursor = row[0] if row and lower < row[0] < upper else lower
    query = f'SELECT {compaction.COLUMNS} FROM archive_parts WHERE path>? AND path<? ORDER BY path LIMIT 1'
    for _ in range(limit):
        # Pin only one live file. Decode and do all external I/O *after*
        # releasing the shared merge lock and the short SQLite read view.
        with backup._freeze_merges(root, None):
            row = db.execute(query, (cursor, upper)).fetchone()
            if row is None:
                break
            part = compaction.Part(*row)
            key = _key(root, part)
            source = backup._file(part.file(root)).stat()
            data = part.checked_bytes(root)
        part.validate(data)
        copied, _ = _transfer(store, key, part, data, source)
        progress['copied' if copied else 'reused'] += 1
        progress['bytes'] += part.size
        cursor = part.path
        _save(db, progress, 'running', checkpoint, cursor)
    # Late arrivals and replacements before the cursor belong to the next
    # sweep. No per-object index or permanent skip list needs to be maintained.
    more = db.execute(query, (cursor, upper)).fetchone() is not None
    _save(db, progress, 'partial' if more else 'done', checkpoint, cursor if more else None)
    return progress


def sync(root, location, *, start=None, end=None, limit=DEFAULT_LIMIT):
    root, location = backup._directory(root), str(location)
    if type(limit) is not int or not 1 <= limit <= 1024:
        raise ValueError('单批分片数应为 1–1024')
    with _exclusive(root), closing(database(_catalog(root))) as db:
        progress = dict(target='s3' if location.startswith('s3://') else 'local', copied=0, reused=0, bytes=0)
        _save(db, progress, 'running')
        try:
            store = _store(root, location)
            with backup._exclusive(store.directory) if store.directory else nullcontext():
                return _run(db, root, store, start, end, limit, progress)
        except Exception:
            _save(db, progress, 'error')
            raise


def restore(root, location, path, destination):
    root = backup._directory(root)
    dest = backup._target(root, destination)
    store = _store(root, str(location))
    if store.directory:
        backup._target(store.directory, dest)
    with closing(sqlite3.connect(_catalog(root).as_uri()+'?mode=ro', uri=True)) as db:
        part = compaction.indexed(db, path)
    if not part:
        raise ValueError('只允许提取清单内的归档')
    key = _key(root, part)
    backup._space(dest.parent, part.size)
    with backup._exclusive(dest.parent), backup._publish(dest) as stage:
        _, data = _transfer(store, key, part)
        with archive.local_path(stage, part.path, create=True).open('xb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        part.read(stage)
    return dict(rows=part.rows, bytes=part.size, checksum=part.checksum)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='冷副本同步和单分片隔离提取')
    commands = parser.add_subparsers(dest='action', required=True)
    command = commands.add_parser('sync')
    command.add_argument('location')
    command.add_argument('--start')
    command.add_argument('--end')
    command.add_argument('--limit', type=int, default=DEFAULT_LIMIT)
    command = commands.add_parser('restore')
    command.add_argument('location')
    command.add_argument('path')
    command.add_argument('destination', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'sync':
            result = sync(DATA, args.location, start=args.start, end=args.end, limit=args.limit)
        else:
            result = restore(DATA, args.location, args.path, args.destination)
    except Exception as error:
        # Cloud SDK errors can include hosts, signed URLs and request details.
        parser.exit(1, f'冷副本操作失败：{type(error).__name__}，请检查路径、权限、剩余空间及分片完整性。\n')
    print(encode(result))
