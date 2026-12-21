"""Read only verified, original futures closes from a local daily mirror."""

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import mirror
from study import STEPS


DAY = 86_400_000
MAX_FILES = 4096
MAX_BYTES = 256 * 1024**2


def _files(root, frame, start, end, at, warnings):
    missing, older, groups = [], 0, []
    count = size = 0
    for midnight in range(start-start%DAY, end, DAY):
        day = datetime.fromtimestamp(midnight//1000, timezone.utc).date().isoformat()
        folder = mirror._folder(root, day)
        if not os.path.lexists(folder/'manifest.json'):
            missing.append(day)
            continue
        # Bound verification work before opening any large object. An absent
        # day is a gap, but a referenced file that went missing is corruption.
        manifest = mirror._manifest(folder)
        parts = [p for p in manifest['parts'] if p['market']=='futures' and p['kind']==frame]
        if not parts:
            missing.append(day)
            continue
        count += len(parts)
        size += sum(p['bytes'] for p in parts)
        if count > MAX_FILES or size > MAX_BYTES:
            raise ValueError('K 线分片超过读取预算，请缩小窗口或重新同步合并后的归档。')
        as_of, files = mirror.verified_files(root, day, 'futures', frame)
        if as_of != manifest['asOf'] or files != [str(mirror._path(folder, p)) for p in parts]:
            raise ValueError('读取时镜像清单发生变化，请重试。')
        older += as_of < at
        groups.append((day, max(start, midnight), min(end, midnight+DAY), as_of, files))
    if not groups:
        raise ValueError('研究窗口内没有对应周期的合约镜像，请先同步。')
    if missing:
        warnings.append(f'缺少 {len(missing)} 个 UTC 日期的清单或该周期分片，保留缺口。示例：'+
                        '、'.join(missing[:5])+'。')
    if older:
        warnings.append(f'{older} 个 UTC 日清单早于统一截止，仅含当时已归档内容，不含此后补写或修订。')
    return groups


def _number(value):
    if type(value) not in (float, int, str):
        raise ValueError
    x = float(value)
    if x != 0 and not 1e-50 <= x <= 1e50:
        raise ValueError
    return x


def _original(t, received, key, raw, step, as_of):
    # Never infer a usable receipt from a legacy key or from a later revision.
    # Entry could first occur one full bar after the signal bar closes.
    if (type(received) is not int or not t+step-1 <= received < t+2*step or received > as_of
            or not isinstance(raw, str)):
        return None
    prefix = f'{t}:{hashlib.sha256(raw.encode()).hexdigest()[:20]}:r0:'
    if key not in (prefix+'websocket', prefix+'rest'):
        return None
    try:
        bar = json.loads(raw)
        if (not isinstance(bar, list) or len(bar) < 11 or type(bar[0]) is not int or bar[0] != t
                or type(bar[6]) is not int or bar[6] != t+step-1):
            return None
        op, high, low, close, volume, quote, buy_qty, buy = map(_number, (bar[i] for i in (1,2,3,4,5,7,9,10)))
        if (not 0 < low <= min(op,close) <= max(op,close) <= high or buy_qty > volume or buy > quote):
            return None
    except (ValueError, OverflowError, RecursionError):
        return None
    return dict(t=t, received=received, open=op, high=high, low=low, close=close,
                quote=quote, flow=(buy-(quote-buy))/quote if quote else None)


def _read(db, groups, symbol, frame, at, bars):
    db.execute('SET allowed_paths = ?', [[path for *_, files in groups for path in files]])
    db.execute('SET enable_external_access = false')
    found = {}
    remaining = 3*bars+128
    for day, begin, end, as_of, files in groups:
        rows = db.execute('''SELECT event_time, received,
                     CASE WHEN octet_length(encode(event_key))<=128 THEN event_key END,
                     CASE WHEN octet_length(encode(payload))<=4096 THEN payload END
                 FROM read_parquet(?, hive_partitioning=false)
                 WHERE symbol=? AND day=? AND market='futures' AND kind=? AND source='candle'
                     AND event_time>=? AND event_time<? AND (received<? OR received IS NULL)
                 LIMIT ?''', [files,symbol,day,frame,begin,end,at,remaining+1]).fetchall()
        remaining -= len(rows)
        if remaining < 0:
            raise ValueError('窗口内 K 线版本过多，请核对归档或缩小研究窗口。')
        for t, received, key, raw in rows:
            if type(t) is not int or t % STEPS[frame]:
                raise ValueError('本地 K 线开盘时间未按周期对齐。')
            # A duplicate never resurrects a rejected slot, including A→B→A.
            found[t] = None if t in found else _original(t, received, key, raw, STEPS[frame], as_of)
    return found


def load(root, symbol, config, at):
    """Use one UTC cutoff across days. Missing evidence stays missing; no server fallback."""
    if (not isinstance(root, (str, Path)) or not str(root) or re.match(r'^[a-zA-Z]+:|^//', str(root))
            or not isinstance(symbol, str) or not re.fullmatch('[A-Z0-9]{1,32}USDT', symbol)
            or not isinstance(config, dict) or config.get('frame') not in tuple(STEPS)
            or type(config.get('bars')) is not int or not 200 <= config['bars'] <= 1000
            or type(at) is not int or not 1_483_228_800_000 <= at <= time.time_ns()//1_000_000):
        raise ValueError('请指定本地镜像目录、完整合约、支持的周期、200–1000 格及非未来 UTC 截止毫秒。')
    frame, count = config['frame'], config['bars']
    step = STEPS[frame]
    end = at-at%step
    start = end-count*step
    warnings = ['本地镜像仅纳入有原始接收凭据的收盘，不代表完整行情；未联网补齐。']
    groups = _files(root, frame, start, end, at, warnings)
    try:
        import duckdb
    except ImportError:
        raise ValueError('本地镜像研究需要 DuckDB。') from None
    try:
        with duckdb.connect(':memory:', config={'threads':'2', 'memory_limit':'256MB',
                'max_temp_directory_size':'0B', 'autoinstall_known_extensions':'false',
                'autoload_known_extensions':'false'}) as db:
            found = _read(db, groups, symbol, frame, at, count)
    except duckdb.Error as error:
        raise ValueError(f'DuckDB 读取本地 K 线失败（{type(error).__name__}），请核对镜像及依赖。') from None
    rows = [row for _, row in sorted(found.items()) if row is not None]
    if len(found) != len(rows):
        warnings.append(f'排除 {len(found)-len(rows)} 格晚补、修订、冲突或凭据及行情异常的 K 线。')
    return dict(symbol=symbol, frame=frame, mode='asof', asOf=at, start=start, end=end, step=step,
                rows=rows, missing=count-len(rows), warnings=warnings)
