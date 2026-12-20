"""Verified market snapshots. Never restore over an existing data directory."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

import archive
import archive_metrics
import compaction
import ingress
from atomic_file import write_atomic
from storage import DATA, DAY, SYMBOL, encode, event_day, now_ms
from hub_client import NAMES


DB = 'market.sqlite3'
INDEX = 'ledger.jsonl'
MANIFEST = 'snapshot.json'
STATUS = '.backup-status.json'
RESERVE = 1024**3
BLOCK = 1024**2
LOCAL = re.compile(r'(?:summary|plans/[0-9]{15}|[0-9]{8}T[0-9]{6,12}Z)\.json')


def _directory(path):
    # Validate before resolving, so symlinks cannot silently change the source.
    path = Path(path).absolute()
    if '..' in path.parts or any(p.is_symlink() for p in (path, *path.parents)) or not path.is_dir():
        raise ValueError('请选择存在且不含符号链接的目录')
    return path


def _target(source, destination):
    destination = Path(destination).absolute()
    parent = _directory(destination.parent)
    if (source in destination.parents or any(source.samefile(p) for p in (parent, *parent.parents))
            or destination.is_symlink() or destination.exists() or destination.name == '..'):
        raise ValueError('目标必须是独立且尚不存在的新目录')
    return destination


def _file(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('只允许普通文件，不接受符号链接')
    return path


def _read(path):
    return open(_file(path), 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW))


def _stop(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError('备份已中止')


def _space(path, required):
    if shutil.disk_usage(path).free < required + RESERVE:
        raise OSError('备份目标剩余空间不足')


@contextmanager
def _freeze_merges(root, stop):
    # Only the compactor retires active files. The queue writer and collector
    # are deliberately not locked. Use the same flock as compact_once().
    fd = os.open(root/'.archive-compaction.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('合并锁异常')
        deadline = time.monotonic()+30
        while True:
            _stop(stop)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.1)
        yield
    finally:
        os.close(fd)


def _copy(source, target=None, stop=None):
    digest = hashlib.sha256()
    size = 0
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
    with _read(source) as src, (target.open('xb') if target else nullcontext()) as dst:
        while chunk := src.read(BLOCK):
            _stop(stop)
            size += len(chunk)
            digest.update(chunk)
            if dst:
                dst.write(chunk)
        if dst:
            dst.flush()
            os.fsync(dst.fileno())
    return [size, digest.hexdigest()]


def _is_ledger(name):
    parts = name.split('/', 2)
    return (len(parts) == 3 and parts[0] == 'klines' and SYMBOL.fullmatch(parts[1])
            and (NAMES.fullmatch(parts[2]) or LOCAL.fullmatch(parts[2])))


def _ledger_files(root):
    folder = archive.local_path(root, 'klines')
    if not folder.exists():
        return
    for symbol in folder.iterdir():
        if not SYMBOL.fullmatch(symbol.name):
            continue
        for group in ('', 'predictions', 'reports', 'periods', 'plans'):
            directory = archive.local_path(folder, str(Path(symbol.name)/group))
            if directory.exists():
                with os.scandir(directory) as items:
                    for item in items:
                        name = str((directory/item.name).relative_to(root))
                        if _is_ledger(name):
                            yield name, _file(Path(item.path)).stat()


def _ledger_stamp(root, target=None, stop=None):
    # The verifier replaces JSON files atomically. Reject concurrent changes
    # bracketing the SQL snapshot, rather than accepting a mixed set of files.
    signature = hashlib.sha256()
    with ((target/INDEX).open('xb') if target else nullcontext()) as index:
        for name, info in _ledger_files(root):
            _stop(stop)
            signature.update(encode([name, info.st_ino, info.st_mtime_ns, info.st_size]).encode())
            if index:
                record = [name, _copy(root/name, target/name, stop)]
                index.write((encode(record)+'\n').encode())
        if index:
            index.flush()
            os.fsync(index.fileno())
    return signature.digest()


def _pin_ingress(root, source, stop):
    # Cut the receive side *before* pinning the market view. Batches arriving
    # after this cut belong to a future snapshot. Never publish a snapshot
    # missing a previously durable batch, nor copy a live SQLite file by hand.
    path = root/'stream-spool.sqlite3'
    for attempt in range(6):
        _stop(stop)
        pending = []
        if os.path.lexists(path):
            with closing(sqlite3.connect(_file(path).as_uri()+'?mode=ro', uri=True)) as spool:
                pending = spool.execute('SELECT token FROM inbox ORDER BY id LIMIT 2').fetchall()
        source.execute('BEGIN')
        ack = source.execute('SELECT value FROM settings WHERE key=?', (ingress.ACK,)).fetchone()
        if not pending or pending == [ack]:
            return
        source.rollback()
        time.sleep(.1)
    raise ValueError('行情缓冲仍有未确认批次，暂缓快照，请重试')


def _database_snapshot(root, stage, stop, ledger_stamp):
    for suffix in ('-wal', '-shm', '-journal'):
        path = root/(DB+suffix)
        if path.exists() or path.is_symlink():
            _file(path)
    uri = _file(root/DB).as_uri()+'?mode=ro'
    temporary = stage.parent/DB
    with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(temporary)) as out:
        if source.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
            raise ValueError('在线备份要求 WAL 模式')
        # Pin a single WAL view. Without a read transaction, repeated commits
        # can keep restarting the online backup. Release it before copying parts.
        _pin_ingress(root, source, stop)
        pages = source.execute('PRAGMA page_count').fetchone()[0]
        size = source.execute('PRAGMA page_size').fetchone()[0]
        _space(stage, pages*size+archive_metrics.totals(source)[2])
        # Ledger changes after this point belong to the next snapshot. Do not
        # require the verifier to stay idle while we copy a large database.
        if _ledger_stamp(root, stop=stop) != ledger_stamp:
            raise ValueError('备份期间预测台账已变更，请重试')
        source.backup(out, pages=256, progress=lambda *_: _stop(stop))
        source.rollback()
        # Produce a standalone DB. Collector initialization re-enables WAL.
        if out.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
            raise ValueError('备份数据库未独立落盘')
    # Some SQLite builds keep a stale -shm on this temporary copy even
    # after switching out of WAL. Publish the standalone main file only.
    temporary.rename(stage/DB)


def _copy_parts(root, stage, stop):
    with closing(sqlite3.connect((stage/DB).as_uri()+'?mode=ro', uri=True)) as db:
        for part in compaction._catalog(db, ''):
            if _copy(part.file(root), stage/part.path, stop) != [part.size, part.checksum]:
                raise ValueError('归档复制校验失败')


def _check_catalog(root):
    path = _file(root/DB)
    if any(os.path.lexists(root/(DB+s)) for s in ('-wal', '-shm', '-journal')):
        raise ValueError('快照不能依赖额外数据库日志')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError('SQLite 完整性校验失败')
        # The writer freezes a prefix before publishing. Its files are not
        # active until commit, so restore needs only the matching queue prefix.
        intent = db.execute('SELECT first_id,last_id,rows FROM archive_write WHERE id=1').fetchone()
        if intent and db.execute('SELECT min(id),max(id),count(*) FROM raw_events WHERE id<=?',
                                 (intent[1],)).fetchone() != intent:
            raise ValueError('归档写入意图与队列不匹配')
        merge = db.execute('SELECT sources,target FROM archive_merge WHERE id=1').fetchone()
        if merge:
            inputs = [compaction.Part(*row) for row in json.loads(merge[0])]
            # Before the switch retry the merge; after the switch only the
            # target is required. Cleanup tolerates already-retired sources.
            if (len(inputs) < 2 or any(p.group != inputs[0].group for p in inputs)
                    or any(a.last >= b.first for a, b in zip(inputs, inputs[1:]))):
                raise ValueError('归档合并意图分片无效')
            active = inputs
            if merge[1]:
                target = compaction.Part(*json.loads(merge[1]))
                if (target.group != inputs[0].group or target.rows != sum(p.rows for p in inputs)
                        or (target.first, target.last) != (inputs[0].first, inputs[-1].last)):
                    raise ValueError('归档合并目标不匹配')
                active = [target]
            if any(compaction.indexed(db, p.path) != p for p in active):
                raise ValueError('归档合并意图与索引不匹配')
    # Reuse the offline audit: validate one part at a time, including Arrow
    # schema, checksum, ordering, partitions, ranges and database counters.
    return compaction.verify(root)


def _read_json(path):
    with _read(path) as f:
        data = f.read(4097)
    if len(data) > 4096 or not isinstance(result := json.loads(data), dict):
        raise ValueError('备份元数据无效')
    return result


def verify(snapshot):
    root = _directory(snapshot)
    meta = _read_json(root/MANIFEST)
    if (meta.get('format') != 1 or meta.get('database') != _copy(root/DB)
            or meta.get('ledger') != _copy(root/INDEX) or meta.get('counts') != _check_catalog(root)):
        raise ValueError('备份清单校验失败')
    _check_ledger(root)
    return meta


def _check_ledger(root, target=None):
    with _read(root/INDEX) as entries:
        while line := entries.readline(4097):
            if len(line) > 4096:
                raise ValueError('台账索引异常')
            name, expected = json.loads(line)
            if (not _is_ledger(name)
                    or _copy(archive.local_path(root, name), target/name if target else None) != expected
                    or target and _copy(target/name) != expected):
                raise ValueError('台账校验失败')


@contextmanager
def _publish(destination):
    # Stage on the destination filesystem, never inside the source volume.
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.mdh-snapshot-') as tmp:
        stage = Path(tmp)/'payload'
        stage.mkdir(mode=0o700)
        yield stage
        for directory, _, _ in os.walk(stage, topdown=False):
            archive.sync_dir(directory)
        if os.path.lexists(destination):
            raise FileExistsError('目标已存在，拒绝覆盖')
        stage.rename(destination)
        archive.sync_dir(destination.parent)


def create(root, destination, stop=None):
    root = _directory(root)
    dest = _target(root, destination)
    with _publish(dest) as stage:
        _space(stage, _file(root/DB).stat().st_size)
        stamp = _ledger_stamp(root, stage, stop)
        with _freeze_merges(root, stop):
            started = now_ms()
            _database_snapshot(root, stage, stop, stamp)
            _copy_parts(root, stage, stop)
        meta = dict(format=1, started=started, database=_copy(stage/DB, stop=stop),
                    ledger=_copy(stage/INDEX, stop=stop), counts=_check_catalog(stage))
        _check_ledger(stage)
        _stop(stop)
        write_atomic(stage/MANIFEST, encode(meta), create_only=True)
    return meta


def restore(snapshot, destination):
    root = _directory(snapshot)
    dest = _target(root, destination)
    meta = verify(root)
    _space(dest.parent, meta['database'][0]+meta['counts']['sizeBytes'])
    with _publish(dest) as stage:
        if _copy(root/DB, stage/DB) != meta['database']:
            raise ValueError('恢复过程中数据库已变化')
        _check_ledger(root, stage)
        _copy_parts(root, stage, None)
        if (_copy(stage/DB) != meta['database'] or _copy(root/INDEX) != meta['ledger']
                or _check_catalog(stage) != meta['counts']):
            raise ValueError('恢复后归档校验失败')
    return meta


def status(root):
    result = dict(state='disabled', updated=None, lastSuccess=None, parts=0, archivedRows=0, pendingRows=0, error=None)
    try:
        saved = _read_json(Path(root)/STATUS)
        result.update({key: saved[key] for key in result})
        if result['state'] in ('working', 'verified') and now_ms()-result['updated'] > 2*DAY:
            result.update(state='error', error='超过 48 小时没有新的备份状态，请检查定时任务')
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        result.update(state='error', error='备份状态不可读')
    return result


def daily(root, directory, stop=None):
    root = _directory(root)
    state = status(root)
    stamp = now_ms()
    state.update(state='working', updated=stamp, error=None)
    write_atomic(root/STATUS, encode(state))
    try:
        path = _directory(directory)/event_day(stamp)
        if path.exists():
            raise FileExistsError('当天目标已存在，拒绝覆盖')
        meta = create(root, path, stop)
        state.update(state='verified', lastSuccess=now_ms(), **meta['counts'])
    except Exception as error:
        state.update(state='error', error=f'备份失败：{type(error).__name__}，请检查任务日志')
        raise
    finally:
        state['updated'] = now_ms()
        write_atomic(root/STATUS, encode(state))
    return state


def run(stop):
    directory = os.environ.get('MDH_BACKUP_DIR')
    while directory and not stop.is_set():
        try:
            last = status(DATA)['lastSuccess']
            if not last or event_day(last) != event_day(now_ms()):
                daily(DATA, directory, stop)
        except Exception:
            logging.exception('daily market backup failed')
        stop.wait(3600)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='行情备份与恢复，不覆盖已有目录')
    commands = parser.add_subparsers(dest='action', required=True)
    for name in ('create', 'daily', 'verify', 'restore'):
        command = commands.add_parser(name)
        command.add_argument('path', type=Path)
        if name == 'restore':
            command.add_argument('destination', type=Path)
    args = parser.parse_args()
    if args.action == 'restore':
        result = restore(args.path, args.destination)
    elif args.action == 'verify':
        result = verify(args.path)
    elif args.action == 'daily':
        result = daily(DATA, args.path)
    else:
        result = create(DATA, args.path)
    print(encode(result))
