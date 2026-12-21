"""Incremental, content-addressed daily mirrors; offline queries only use the published manifest."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


DEFAULT = Path.home()/'.local/share/marketdatahub/archives'
MAX_PARTS = 20_000
MAX_BYTES = 24 * 1024**2
MAX_MANIFEST = 8 * 1024**2
KIND = re.compile(r'[a-zA-Z0-9:_-]{1,64}')
MARKETS = ('futures', 'spot')
FIELDS = {'market', 'kind', 'first', 'last', 'rows', 'bytes', 'sha256'}


def _day(text):
    today = datetime.now(timezone.utc).date()
    if text == 'yesterday':
        return (today-timedelta(days=1)).isoformat()
    if not isinstance(text, str) or not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
        raise ValueError('请指定 UTC 日期 YYYY-MM-DD 或 yesterday。')
    if not date(1970, 1, 1) <= date.fromisoformat(text) <= today:
        raise ValueError('请指定已开始的 UTC 日期。')
    return text


def _folder(root, day):
    root = Path(root).expanduser().absolute()
    folder = root/day
    # DuckDB expands globs even when the list of files is parameterized.
    if root.is_symlink() or folder.is_symlink() or any(c in str(folder) for c in '*?['):
        raise ValueError('镜像路径不可使用符号链接或通配符。')
    return folder


def _validate(manifest, day):
    if (not isinstance(manifest, dict) or set(manifest) != {'day', 'version', 'asOf', 'parts'}
            or type(manifest['version']) is not int or manifest['version'] != 1 or manifest['day'] != day
            or type(manifest['asOf']) is not int or not 0 < manifest['asOf'] < 253402300800000
            or not isinstance(manifest['parts'], list) or not 0 < len(manifest['parts']) <= MAX_PARTS):
        raise ValueError('该日归档清单为空或格式异常。')
    last, hashes = {}, set()
    for p in manifest['parts']:
        if (not isinstance(p, dict) or set(p) != FIELDS or p['market'] not in MARKETS
                or not isinstance(p['kind'], str) or not KIND.fullmatch(p['kind'])
                or not isinstance(p['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', p['sha256'])
                or p['sha256'] in hashes or not all(type(p[k]) is int for k in ('first','last','bytes','rows'))
                or not 0 < p['first'] <= p['last'] < 2**63 or not 0 < p['rows'] <= p['last']-p['first']+1
                or not 0 < p['bytes'] <= MAX_BYTES):
            raise ValueError('归档分片标识或数量异常。')
        group = p['market'], p['kind']
        if p['first'] <= last.get(group, 0):
            raise ValueError('分片重复、重叠或顺序异常。')
        last[group] = p['last']
        hashes.add(p['sha256'])
    return manifest


def _file(path, limit):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('只允许普通镜像文件。')
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as source:
        data = source.read(limit+1)
    if len(data) > limit:
        raise ValueError('镜像文件长度异常。')
    return data


def _manifest(folder):
    return _validate(json.loads(_file(folder/'manifest.json', MAX_MANIFEST)), folder.name)


def _check(data, p):
    if not isinstance(data, bytes) or len(data) != p['bytes'] or hashlib.sha256(data).hexdigest() != p['sha256']:
        raise ValueError('本地分片长度或 SHA-256 校验失败，请保留现场并核对。')


def _path(folder, p):
    return folder/(p['sha256']+'.parquet')


def _write(target, data, *, replace=False):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            if replace:
                os.replace(temp.name, target)
            else:
                os.link(temp.name, target)  # Existing objects, including unknown files, are never overwritten.
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _advance(old, new):
    # A catalog can append, or replace adjacent parts with one larger range.
    # A restored / truncated server may not silently shrink an existing mirror.
    if new['asOf'] < old['asOf']:
        raise ValueError('服务器清单时间早于本地快照。')
    groups = {}
    for p in new['parts']:
        groups.setdefault((p['market'], p['kind']), []).append(p)
    positions, totals = {}, {}
    for p in old['parts']:
        key = p['market'], p['kind']
        parts = groups.get(key, [])
        i = positions.get(key, 0)
        while i < len(parts) and parts[i]['last'] < p['first']:
            i += 1
        positions[key] = i
        if i >= len(parts) or parts[i]['first'] > p['first'] or parts[i]['last'] < p['last']:
            raise ValueError('服务端清单缺少已有序号区段，已保留本地版本。')
        q = parts[i]
        h = q['sha256']
        totals[h] = totals.get(h, 0) + p['rows']
        if totals[h] > q['rows'] or (p['first'] == q['first'] and p['last'] == q['last'] and p != q):
            raise ValueError('归档范围的行数或校验值发生异常变化。')


def _sync(client, folder, fd=None):
    day = folder.name
    manifest = _validate(client.get('manifest', {'day': day}), day)
    if os.path.lexists(folder/'manifest.json'):
        _advance(_manifest(folder), manifest)
    todo = []
    for p in manifest['parts']:
        path = _path(folder, p)
        if os.path.lexists(path):
            _check(_file(path, p['bytes']), p)
        else:
            todo.append(p)
    size = sum(p['bytes'] for p in todo)
    result = dict(day=day, asOf=manifest['asOf'], parts=len(manifest['parts']),
                  rows=sum(p['rows'] for p in manifest['parts']), downloadBytes=size,
                  reused=len(manifest['parts'])-len(todo), downloads=len(todo), dryRun=fd is None)
    if fd is None:
        return result
    if shutil.disk_usage(folder).free < size+256*1024**2:
        raise OSError('本地空间不足，镜像需要保留至少 256 MiB 余量。')
    for p in todo:
        args = {k: str(p[k]) for k in ('market', 'kind', 'first', 'last', 'sha256')}
        payload = client.get('part', dict(args, day=day), binary=True)
        _check(payload, p)
        path = _path(folder, p)
        _write(path, payload)
        _check(_file(path, p['bytes']), p)
    # Commit the exact snapshot requested at the start. Later arrivals and
    # compactions belong to the next run; never combine directory generations.
    os.fsync(fd)
    _write(folder/'manifest.json', json.dumps(manifest, separators=(',', ':')).encode(), replace=True)
    os.fsync(fd)
    return result


def sync(client, root, day, dry_run=False):
    folder = _folder(root, _day(day))
    if dry_run:
        return _sync(client, folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _sync(client, folder, fd)
    finally:
        os.close(fd)


def verified_files(root, day, market, kind):
    """For additional offline studies, pass the explicit list to DuckDB, never a glob."""
    folder = _folder(root, _day(day))
    manifest = _manifest(folder)
    files = []
    for p in manifest['parts']:
        if p['market'] == market and p['kind'] == kind:
            path = _path(folder, p)
            _check(_file(path, p['bytes']), p)
            files.append(str(path))
    if not files:
        raise ValueError('清单不包含所选市场和数据类型。')
    return manifest['asOf'], files


def _trades(db, source, params, cutoff):
    # A REST repair and a WS print may refer to one exchange ID. Preserve
    # evidence of disagreeing records; don't choose a side after a conflict.
    db.execute('''CREATE TEMP TABLE prints AS
        WITH sample AS (SELECT event_key, received, symbol, try_cast(payload AS JSON) AS data''' + source + '''),
        extracted AS (SELECT event_key, received, symbol,
            json_extract_string(data, ['$.a','$.T','$.p','$.q','$.m','$.s','$.f','$.l']) AS f,
            json_type(data, ['$.a','$.T','$.p','$.q','$.m','$.s','$.f','$.l']) AS types FROM sample),
        typed AS (SELECT try_cast(f[1] AS BIGINT) AS uid, try_cast(f[2] AS BIGINT) AS ts,
            try_cast(f[3] AS DOUBLE) AS price, try_cast(f[4] AS DOUBLE) AS qty,
            try_cast(f[5] AS BOOLEAN) AS maker, * FROM extracted)
        SELECT uid, ts, price, qty, maker,
            ltrim(split_part(f[3],'.',1),'0')||'.'||rtrim(split_part(f[3],'.',2),'0') AS canonical_price,
            ltrim(split_part(f[4],'.',1),'0')||'.'||rtrim(split_part(f[4],'.',2),'0') AS canonical_qty,
            coalesce(
            types[1]='UBIGINT' AND uid>=0 AND (event_key IS NULL OR f[1]=event_key)
            AND types[2]='UBIGINT' AND ts>=1483228800000 AND ts<=received+5000 AND ts<=coalesce(?,ts)
            AND types[3]='VARCHAR' AND types[4]='VARCHAR' AND types[5]='BOOLEAN'
            AND (types[6] IS NULL OR types[6]='VARCHAR' AND f[6]=symbol)
            AND (types[7] IS NULL AND types[8] IS NULL OR types[7]='UBIGINT' AND types[8]='UBIGINT'
                AND try_cast(f[7] AS BIGINT)<=try_cast(f[8] AS BIGINT))
            AND regexp_full_match(f[3], '[0-9]{1,24}([.][0-9]{1,24})?')
            AND regexp_full_match(f[4], '[0-9]{1,24}([.][0-9]{1,24})?')
            AND price>0 AND qty>0, false) AS valid
            FROM typed''', [*params, cutoff])
    invalid = db.execute('SELECT count(*) FROM prints WHERE NOT valid').fetchall()[0][0]
    db.execute('''CREATE TEMP TABLE runs AS
        SELECT uid, lag(uid) OVER (ORDER BY uid) AS previous, min(ts) AS t, count(*) AS n,
            count(distinct (ts, canonical_price, canonical_qty, maker))>1 AS conflict,
            min(price*qty) AS value_usdt, bool_or(maker) AS sell
        FROM prints WHERE valid GROUP BY uid''')
    count, duplicates, conflicts, gaps, missing, buys, sells = db.execute('''
        SELECT count(*), coalesce(sum(n-1),0), count(*) FILTER (WHERE conflict),
            count(*) FILTER (WHERE uid>previous+1), coalesce(sum(uid-previous-1),0),
            sum(CASE WHEN NOT sell THEN value_usdt ELSE 0 END),
            sum(CASE WHEN sell THEN value_usdt ELSE 0 END) FROM runs''').fetchall()[0]
    intervals = [dict(first=str(a), last=str(b), nextMs=t) for a,b,t in db.execute('''
        SELECT previous+1, uid-1, t FROM runs WHERE uid>previous+1 ORDER BY uid LIMIT 32''').fetchall()]
    usable = bool(count and not (conflicts or gaps or invalid))
    return dict(uniqueIds=count, duplicates=duplicates, conflicts=conflicts, invalid=invalid,
                gapCount=gaps, missingIds=missing, gaps=intervals,
                flow=dict(buyUSDT=buys, sellUSDT=sells, netUSDT=buys-sells) if usable else None,
                warning='仅核查日内已观测序号之间的连续性，不代表覆盖全日。' if usable else
                        '样本空缺、跳号、非法行或冲突，未计算主动成交净额。')


def offline(root, day, symbol, market='futures', kind='aggTrade', cutoff=None):
    symbol = symbol.upper()
    if not symbol.endswith('USDT'):
        symbol += 'USDT'
    if not re.fullmatch('[A-Z0-9]{1,32}USDT', symbol) or market not in MARKETS or not KIND.fullmatch(kind):
        raise ValueError('请选择有效交易对、市场和数据类型。')
    day = _day(day)
    as_of, files = verified_files(root, day, market, kind)
    if cutoff is not None and not 0 < cutoff <= as_of:
        raise ValueError('截止毫秒必须为正数且不晚于清单快照。')
    try:
        import duckdb
    except ImportError:
        raise ValueError('离线查询需要本地 Python 环境中的 DuckDB。') from None
    try:
        with duckdb.connect(':memory:', config={'threads':'2', 'memory_limit':'512MB',
                'autoinstall_known_extensions':'false', 'autoload_known_extensions':'false'}) as db:
            db.execute('SET allowed_paths = ?', [files])
            db.execute('SET enable_external_access = false')
            # Push filters and aggregation into the scan of high-volume bookTicker files.
            source = ''' FROM read_parquet(?, hive_partitioning=false)
                       WHERE symbol=? AND day=? AND market=? AND kind=?
                       AND (? IS NULL OR (event_time<=? AND received<=?))'''
            params = [files,symbol,day,market,kind,cutoff,cutoff,cutoff]
            rows, first, last, received = db.execute('''SELECT count(*),min(event_time),max(event_time),
                                                       max(received)''' + source, params).fetchall()[0]
            result = dict(day=day, asOf=as_of, cutoff=cutoff, symbol=symbol, market=market, kind=kind,
                          parts=len(files), rows=rows, firstMs=first, lastMs=last, lastReceivedMs=received)
            if kind == 'aggTrade':
                result.update(_trades(db, source, params, cutoff))
            return result
    except duckdb.Error as error:
        raise ValueError(f'DuckDB 读取失败（{type(error).__name__}），请核对本地镜像和依赖。') from None


def add_commands(subparsers):
    sync_day = subparsers.add_parser('sync-day', help='同步一个 UTC 事件日的已登记 Parquet')
    study = subparsers.add_parser('offline', help='DuckDB 离线检查镜像和聚合成交缺口')
    for command in (sync_day, study):
        command.add_argument('day', help='UTC 日期 YYYY-MM-DD 或 yesterday')
        command.add_argument('--root', type=Path, default=DEFAULT, help='独立镜像目录')
    sync_day.add_argument('--dry-run', action='store_true', help='仅检查清单并计算待下载量')
    sync_day.add_argument('--days', type=int, default=1, help='含指定日期在内向前同步 1–31 天')
    study.add_argument('--market', choices=MARKETS, default='futures')
    study.add_argument('--kind', default='aggTrade')
    study.add_argument('--symbol', required=True)
    study.add_argument('--as-of', type=int, help='只使用事件时间和接收时间均不晚于该毫秒的数据')


def run(args, client):
    if args.command == 'sync-day':
        if not 1 <= args.days <= 31:
            raise ValueError('同步范围为 1–31 天。')
        last = date.fromisoformat(_day(args.day))
        _day((last-timedelta(days=args.days-1)).isoformat())
        days = [sync(client,args.root,(last-timedelta(days=i)).isoformat(),args.dry_run)
                for i in range(args.days)]
        return days[0] if len(days)==1 else dict(days=days, downloadBytes=sum(d['downloadBytes'] for d in days))
    if args.command == 'offline':
        return offline(args.root, args.day, args.symbol, args.market, args.kind, args.as_of)
    raise ValueError('无效的镜像命令。')
