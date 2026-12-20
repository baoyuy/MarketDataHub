"""Verified market snapshots. Never restore over an existing data directory."""

import argparse
import fcntl
import hashlib
import heapq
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
from datetime import date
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
SNAPSHOT_NAME = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2})(?:-[0-9]{12,16})?')
MODES = ('full', 'incremental')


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


def _backup_dir(root, directory):
    if not directory:
        raise ValueError('未配置独立备份目录')
    directory = _directory(directory)
    if (any(root.samefile(p) for p in (directory, *directory.parents))
            or any(directory.samefile(p) for p in root.parents)):
        raise ValueError('备份目录须独立于行情目录')
    return directory


@contextmanager
def _exclusive(directory):
    # Manual and daily tasks can be in different processes. No lock file
    # inside an immutable snapshot, and no user-controlled filename.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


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
        # Conservative boundary: everything *durably committed* before this
        # check is accounted for by the accepted read view. Taking the clock
        # after the spool read could credit a batch staged in the meantime.
        cutoff = now_ms()
        pending = []
        if os.path.lexists(path):
            with closing(sqlite3.connect(_file(path).as_uri()+'?mode=ro', uri=True)) as spool:
                pending = spool.execute('SELECT token FROM inbox ORDER BY id LIMIT 2').fetchall()
        source.execute('BEGIN')
        ack = source.execute('SELECT value FROM settings WHERE key=?', (ingress.ACK,)).fetchone()
        if not pending or pending == [ack]:
            return cutoff
        source.rollback()
        time.sleep(.1)
    raise ValueError('行情缓冲仍有未确认批次，暂缓快照，请重试')


def _database_snapshot(root, stage, stop, ledger_stamp, incremental=False):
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
        cutoff = _pin_ingress(root, source, stop)
        pages = source.execute('PRAGMA page_count').fetchone()[0]
        size = source.execute('PRAGMA page_size').fetchone()[0]
        # Incremental space accounting compares two immutable catalogs *after*
        # the WAL snapshot, so its duration never scales with the archive count.
        _space(stage, pages*size + (0 if incremental else archive_metrics.totals(source)[2]))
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
    return cutoff


def _copy_parts(root, stage, stop, previous=None):
    reused = parts = 0
    with closing(sqlite3.connect((stage/DB).as_uri()+'?mode=ro', uri=True)) as db:
        if previous:
            db.execute('ATTACH DATABASE ? AS prior', (_file(previous/DB).as_uri()+'?mode=ro',))
            shared = db.execute('''SELECT coalesce(sum(a.bytes),0) FROM main.archive_parts a
                JOIN prior.archive_parts b ON b.path=a.path AND b.checksum=a.checksum AND b.bytes=a.bytes''').fetchone()[0]
            _space(stage, archive_metrics.totals(db)[2]-shared)
        for part in compaction._catalog(db, ''):
            _stop(stop)
            source, target = part.file(root), stage/part.path
            if previous and db.execute('''SELECT 1 FROM prior.archive_parts
                    WHERE path=? AND checksum=? AND bytes=?''', (part.path, part.checksum, part.size)).fetchone():
                old = _file(part.file(previous))
                # Never link to the live volume. Also detect corruption on the
                # live side instead of silently shadowing it with a good copy.
                if old.samefile(source) or _copy(source, stop=stop) != [part.size, part.checksum]:
                    raise ValueError('备份分片与原盘共用文件或原盘校验失败')
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(old, target, follow_symlinks=False)
                if _file(target).samefile(source):
                    raise ValueError('禁止复用行情卷文件')
                reused += part.size
                parts += 1
            elif _copy(source, target, stop) != [part.size, part.checksum]:
                raise ValueError('归档复制校验失败')
    return reused, parts


def _check_catalog(root, stop=None):
    _stop(stop)
    path = _file(root/DB)
    if any(os.path.lexists(root/(DB+s)) for s in ('-wal', '-shm', '-journal')):
        raise ValueError('快照不能依赖额外数据库日志')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        if stop is not None:
            db.set_progress_handler(stop.is_set, 10000)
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
    return compaction.verify(root, stop)


def _read_json(path):
    with _read(path) as f:
        data = f.read(4097)
    if len(data) > 4096 or not isinstance(result := json.loads(data), dict):
        raise ValueError('备份元数据无效')
    return result


def verify(snapshot, stop=None):
    _stop(stop)
    root = _directory(snapshot)
    meta = _read_json(root/MANIFEST)
    if (meta.get('format') != 1 or meta.get('database') != _copy(root/DB, stop=stop)
            or meta.get('ledger') != _copy(root/INDEX, stop=stop) or meta.get('counts') != _check_catalog(root, stop)):
        raise ValueError('备份清单校验失败')
    _summary(root.name, meta)
    _check_ledger(root, stop=stop)
    return meta


def _check_ledger(root, target=None, stop=None):
    with _read(root/INDEX) as entries:
        while line := entries.readline(4097):
            if len(line) > 4096:
                raise ValueError('台账索引异常')
            name, expected = json.loads(line)
            if (not _is_ledger(name)
                    or _copy(archive.local_path(root, name), target/name if target else None, stop) != expected
                    or target and _copy(target/name, stop=stop) != expected):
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


def create(root, destination, stop=None, *, incremental=False, _scheduled_run=None):
    root = _directory(root)
    dest = _target(root, destination)
    parent = _backup_dir(root, dest.parent) if incremental else dest.parent
    with _exclusive(parent):
        return _create(root, dest, stop, incremental, _scheduled_run)


def _create(root, dest, stop, incremental, scheduled_run):
    _stop(stop)
    previous = None
    if incremental:
        snapshots = list_snapshots(dest.parent)
        if snapshots:
            previous = dest.parent/snapshots[0]['name']
            verify(previous, stop)
            _stop(stop)
    with _publish(dest) as stage:
        _space(stage, _file(root/DB).stat().st_size)
        stamp = _ledger_stamp(root, stage, stop)
        with _freeze_merges(root, stop):
            started = now_ms()
            cutoff = _database_snapshot(root, stage, stop, stamp, previous is not None)
            reused = _copy_parts(root, stage, stop, previous)
        counts = _check_catalog(stage, stop)
        size, parts = reused if previous else (0, 0)
        meta = dict(format=1, started=started, cutoff=cutoff, database=_copy(stage/DB, stop=stop),
                    ledger=_copy(stage/INDEX, stop=stop), counts=counts,
                    mode='incremental' if incremental else 'full',
                    reusedBytes=size, reusedParts=parts, copiedBytes=counts['sizeBytes']-size)
        if scheduled_run:
            meta['scheduledRun'] = scheduled_run
        _summary(dest.name, meta)
        _check_ledger(stage, stop=stop)
        _stop(stop)
        write_atomic(stage/MANIFEST, encode(meta), create_only=True)
    return meta


def restore(snapshot, destination, stop=None):
    root = _directory(snapshot)
    dest = _target(root, destination)
    _stop(stop)
    meta = verify(root, stop)
    _stop(stop)
    _space(dest.parent, meta['database'][0]+meta['counts']['sizeBytes'])
    with _publish(dest) as stage:
        if _copy(root/DB, stage/DB, stop) != meta['database']:
            raise ValueError('恢复过程中数据库已变化')
        _check_ledger(root, stage, stop)
        _copy_parts(root, stage, stop)
        if (_copy(stage/DB, stop=stop) != meta['database'] or _copy(root/INDEX, stop=stop) != meta['ledger']
                or _check_catalog(stage, stop) != meta['counts']):
            raise ValueError('恢复后归档校验失败')
        _stop(stop)
    return meta


def _summary(name, meta):
    counts = meta['counts']
    mode = meta.get('mode', 'full')
    size = counts['sizeBytes']
    reused, parts = meta.get('reusedBytes', 0), meta.get('reusedParts', 0)
    copied = meta.get('copiedBytes', size)
    if (meta.get('format') != 1 or mode not in MODES
            or not all(type(value) is int and value >= 0 for value in (
                meta.get('started'), size, reused, parts, copied, counts['archivedRows'], counts['parts']))
            or meta['started'] >= 253402300800000 or reused+copied != size
            or parts > counts['parts'] or mode == 'full' and (parts or reused)):
        raise ValueError('快照统计无效')
    result = dict(name=name, started=meta['started'], rows=counts['archivedRows'], bytes=size,
                  mode=mode, reusedBytes=reused, copiedBytes=copied, reusedParts=parts)
    # Pre-incremental manifests lack the mode, and older snapshots have no
    # recovery boundary. Never infer it from the job name or start time.
    if 'mode' in meta and 'cutoff' in meta:
        cutoff = meta['cutoff']
        if type(cutoff) is not int or not meta['started'] <= cutoff < 253402300800000:
            raise ValueError('快照数据截止时间无效')
        result['cutoff'] = cutoff
    return result


def list_snapshots(directory):
    """Cheap inventory, never an integrity verdict. Accept only managed UTC names."""
    if not directory:
        return []
    parent = _directory(directory)

    def entries():
        with os.scandir(parent) as items:
            for item in items:
                match = SNAPSHOT_NAME.fullmatch(item.name)
                if not match or not item.is_dir(follow_symlinks=False):
                    continue
                try:
                    date.fromisoformat(match[1])
                    child = _directory(parent/item.name)
                    _file(child/DB)
                    _file(child/INDEX)
                    yield _summary(item.name, _read_json(child/MANIFEST))
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    continue  # A partial, damaged or foreign folder is not a selectable backup.

    return heapq.nlargest(30, entries(), key=lambda item: (item['started'], item['name']))


def execute(root, directory, operation, day=None, stop=None):
    """Jobs from the operator UI: no paths or live-restore operation accepted."""
    _stop(stop)
    root = _directory(root)
    parent = _backup_dir(root, directory)
    if operation in MODES and day is None:
        stamp = now_ms()
        name = f'{event_day(stamp)}-{stamp}'
        meta = create(root, parent/name, stop, incremental=operation == 'incremental')
        return _summary(name, meta)
    if operation not in ('verify', 'drill') or not isinstance(day, str) or not SNAPSHOT_NAME.fullmatch(day):
        raise ValueError('备份任务或快照名称无效')
    with _exclusive(parent):
        if not any(item['name'] == day for item in list_snapshots(parent)):
            raise ValueError('只能校验或演练列表中的快照')
        source = _directory(parent/day)
        if operation == 'verify':
            meta = verify(source, stop)
        else:
            # restore() validates the source, copies each file without hardlinks,
            # then rechecks the restored DB, catalog, checksums and ledger.
            with tempfile.TemporaryDirectory(dir=parent, prefix='.mdh-drill-') as tmp:
                meta = restore(source, Path(tmp)/'restored', stop)
        _stop(stop)
        return _summary(day, meta)


def status(root, now=None):
    result = dict(state='disabled', updated=None, lastSuccess=None, parts=0, archivedRows=0, pendingRows=0, error=None)
    try:
        saved = _read_json(Path(root)/STATUS)
        result.update({key: saved[key] for key in result})
        optional = ('mode', 'reusedBytes', 'reusedParts', 'copiedBytes', 'scheduledDay', 'pendingRun', 'cutoff')
        result.update({key: saved[key] for key in optional if key in saved})
        now = now_ms() if now is None else now
        if result['lastSuccess'] is not None and type(result['lastSuccess']) is not int:
            result['lastSuccess'] = None
            raise ValueError('备份完成时间无效')
        if result.get('cutoff') is not None and (type(result['cutoff']) is not int
                or not 0 < result['cutoff'] <= (result['lastSuccess'] or 0)):
            result.pop('cutoff')
            raise ValueError('备份数据截止时间无效')
        if result['state'] in ('working', 'verified') and now-result['updated'] > 2*DAY:
            result.update(state='error', error='超过 48 小时没有新的备份状态，请检查定时任务')
        elif result['state'] == 'verified' and result.get('cutoff') and now-result['cutoff'] > 2*DAY:
            result.update(state='error', error='定时快照数据截止已超过 48 小时，请创建新备份')
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        result.update(state='error', error='备份状态不可读')
    result.setdefault('scheduledDay', None)
    return result


def daily(root, directory, stop=None, *, incremental=False):
    root = _directory(root)
    # Serialize the intent and the final status too, not just snapshot creation.
    with _exclusive(root):
        return _daily(root, directory, stop, incremental)


def _daily(root, directory, stop, incremental):
    state = status(root)
    stamp = now_ms()
    day = event_day(stamp)
    try:
        _stop(stop)
        path = _backup_dir(root, directory)/day
        if os.path.lexists(path):
            # A crash can leave a published directory but no success record.
            # A date alone cannot identify this job, even for a valid snapshot.
            pending = state.get('pendingRun')
            if not isinstance(pending, str) or not re.fullmatch(day+'-[0-9a-f]{32}', pending):
                raise FileExistsError('当天目标已存在，拒绝覆盖')
            with _exclusive(path.parent):
                meta = verify(path, stop)
                if meta.get('scheduledRun') != pending or event_day(meta['started']) != day:
                    raise FileExistsError('当天目标与待确认备份不匹配，拒绝覆盖')
                _stop(stop)
        else:
            pending = f'{day}-{os.urandom(16).hex()}'
            state.update(state='working', updated=stamp, error=None, pendingRun=pending)
            write_atomic(root/STATUS, encode(state))
            meta = create(root, path, stop, incremental=incremental, _scheduled_run=pending)
        state.pop('pendingRun', None)
        state.update(state='verified', scheduledDay=day, lastSuccess=now_ms(), cutoff=meta.get('cutoff'),
                     error=None, **meta['counts'],
                     **{key: meta[key] for key in ('mode', 'reusedBytes', 'reusedParts', 'copiedBytes')})
    except Exception as error:
        state.update(state='error', error=f'备份失败：{type(error).__name__}，请检查任务日志')
        raise
    finally:
        state['updated'] = now_ms()
        write_atomic(root/STATUS, encode(state))
    return state


def run(stop, mode_provider=None):
    directory = os.environ.get('MDH_BACKUP_DIR')
    retry_after, previous, completed = 0, None, None
    while directory and not stop.is_set():
        try:
            mode = mode_provider() if mode_provider is not None else os.environ.get('MDH_BACKUP_MODE', 'full')
            if mode not in (*MODES, 'manual'):
                raise ValueError('备份模式仅支持 full、incremental 或 manual')
            if mode == 'manual' and previous != mode:
                saved = status(DATA)
                if saved['state'] != 'disabled':
                    saved.update(state='disabled', updated=now_ms(), error=None)
                    write_atomic(DATA/STATUS, encode(saved))
            # Poll the work queue promptly, but do not reopen status on each
            # idle tick. A successful job is for its start day, not its end day.
            today = event_day(now_ms())
            if mode in MODES and (mode != previous or (completed != today and time.monotonic() >= retry_after)):
                previous, completed = mode, None
                retry_after = time.monotonic()+3600
                saved = status(DATA)
                last = saved['lastSuccess']
                scheduled = saved.get('scheduledDay') or (event_day(last) if last else None)
                if scheduled != today:
                    saved = daily(DATA, directory, stop, incremental=mode == 'incremental')
                    scheduled = saved['scheduledDay']
                elif saved['state'] == 'disabled':
                    saved.update(state='verified', updated=now_ms())
                    write_atomic(DATA/STATUS, encode(saved))
                completed, retry_after = scheduled, 0
            previous = mode
        except Exception:
            logging.exception('daily market backup failed')
        stop.wait(5 if mode_provider is not None else 3600)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='行情备份与恢复，不覆盖已有目录')
    commands = parser.add_subparsers(dest='action', required=True)
    for name in ('create', 'daily', 'verify', 'restore', 'drill', 'list'):
        command = commands.add_parser(name)
        command.add_argument('path', type=Path)
        if name == 'restore':
            command.add_argument('destination', type=Path)
        if name in ('create', 'daily'):
            command.add_argument('--incremental', action='store_true', help='从同盘最近一份已校验快照复用归档')
        if name == 'drill':
            command.add_argument('name')
    args = parser.parse_args()
    if args.action == 'restore':
        result = restore(args.path, args.destination)
    elif args.action == 'verify':
        result = verify(args.path)
    elif args.action == 'list':
        result = list_snapshots(args.path)
    elif args.action == 'drill':
        result = execute(DATA, args.path, 'drill', args.name)
    elif args.action == 'daily':
        result = daily(DATA, args.path, incremental=args.incremental)
    else:
        result = create(DATA, args.path, incremental=args.incremental)
    print(encode(result))
