"""Read a single frozen forecast. Never use a revised candle as pre-issue evidence."""

import json
import math
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from storage import SYMBOL, WIDTH, public
from evaluation import classify
from forecast import HORIZONS, due_at
from hub_client import check_record
from indicators import closed, validate_bars
from scorecard import explanation


STEP = WIDTH['5m']
INVALID = (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, RecursionError)


def _read(path, limit=128*1024):
    with open(path, 'rb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError
        raw = file.read(limit+1)
    if len(raw) > limit:
        raise ValueError
    return json.loads(raw)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _locked(folder, symbol, issued, unit, now):
    if any(directory.is_symlink() for directory in (folder.parent, folder, folder/'predictions', folder/'reports')):
        raise ValueError
    stem = f'{issued:015d}'
    record = _read(folder/'predictions'/f'{stem}.json')
    check_record(symbol, f'predictions/{stem}.json', record)
    item = record['horizons'][unit]
    due = item['dueMs']
    if (type(record['snapshotMs']) is not int or record['snapshotMs'] != issued or type(due) is not int
            or due > now or due != due_at(issued, unit)
            or not all(_finite(v) for v in (record['price'], item['upper'], item['lower'], item['score'], item['confidence']))
            or not 0 < record['price'] <= 1e30 or not -1 <= item['score'] <= 1 or not 0 <= item['confidence'] <= 100
            or not isinstance(record['stage'], str) or len(record['stage']) > 80 or len(record['version']) > 64):
        raise ValueError
    factors, weights = item['factors'], record['weights']
    if not isinstance(factors, dict) or not isinstance(weights, dict) or not 0 < len(factors) <= 48:
        raise ValueError
    for key, value in factors.items():
        if (len(key) > 48 or value is not None and (not _finite(value) or not -1 <= value <= 1)
                or not _finite(weights[key]) or not 0 <= weights[key] <= 100):
            raise ValueError
    # Same classification and exact stored result checks as scorecard.settled,
    # without traversing all forecasts or allowing an unbounded file read.
    saved = _read(folder/'reports'/f'{stem}.{unit}.json')
    result = saved['result']
    if ((saved['symbol'], saved['snapshotMs'], saved['unit']) != (symbol, issued, unit)
            or type(saved['snapshotMs']) is not int or type(result['dueMs']) is not int
            or type(result['correct']) is not bool or result != classify(item, result['close'])):
        raise ValueError
    return record, item, result


def _context(folder, symbol, issued, price):
    # Raw snapshots are optional; the normal server sync copies only the ledger.
    # Never fall back to the nearest snapshot or the current SQLite candles.
    try:
        name = datetime.fromtimestamp(issued/1000, timezone.utc).strftime('%Y%m%dT%H%M%S%fZ.json')
        data = _read(folder/name, 4*1024**2)
        ticker = data[symbol+'_24h']
        if (data['time']['serverTime'] != issued or data['source'] != public.BASE
                or ticker['symbol'] != symbol or float(ticker['lastPrice']) != price):
            return []
        bars = closed(data[symbol+'_5m'], '5m', issued)
        return [dict(t=row[6]+1, close=float(row[4])) for row in bars[-12:]]
    except INVALID:
        return []


def _path(db, symbol, start, end):
    closes = {}
    if db is not None and end > start:
        for ts, raw in db.execute('''SELECT opened,payload FROM candles WHERE symbol=? AND frame='5m'
                AND opened>=? AND opened<? AND length(payload)<=8192 ORDER BY opened LIMIT 50''',
                                  (symbol, start, end)):
            try:
                row = json.loads(raw)
                if not ts % STEP and isinstance(row, list):
                    validate_bars([row], STEP, ts+STEP)
                    closes[ts+STEP] = float(row[4])
            except INVALID:
                continue  # Keep a visible gap, never interpolate an invalid bar.
    return [dict(t=t, close=closes.get(t)) for t in range(start+STEP, end+1, STEP)]


def query(db, root, args, now):
    """The first response contains no post-issue prices. Reveal by close boundary."""
    symbol, unit = args.get('symbol', ''), args.get('unit', '')
    raw, step = args.get('snapshotMs', ''), args.get('step', '0')
    if (set(args)-{'symbol', 'unit', 'snapshotMs', 'step'} or not all(isinstance(v, str) for v in args.values())
            or not SYMBOL.fullmatch(symbol) or unit not in HORIZONS or not re.fullmatch('[1-9][0-9]{12}', raw)
            or not re.fullmatch('0|[1-9][0-9]?', step)):
        raise ValueError('回放参数无效。')
    issued, step = int(raw), int(step)
    folder = Path(root)/'klines'/symbol
    try:
        record, item, result = _locked(folder, symbol, issued, unit, now)
    except INVALID:
        raise ValueError('预测或核验记录不完整，无法回放。') from None
    start = issued//STEP*STEP
    steps = (item['dueMs']-start)//STEP
    if step > steps:
        raise ValueError('回放超出原核验窗口。')
    payload = dict(symbol=symbol, unit=unit, snapshotMs=issued, dueMs=item['dueMs'], step=step, steps=steps,
                   points=_path(db, symbol, start, start+step*STEP))
    if step == 0:
        payload.update(price=record['price'], stage=record['stage'], version=record['version'],
                       context=_context(folder, symbol, issued, record['price']),
                       factors=[dict(key=key, value=value, weight=record['weights'][key])
                                for key, value in item['factors'].items()],
                       **{key: item[key] for key in ('direction', 'confidence', 'score', 'lower', 'upper')})
    if step == steps:
        payload['result'] = dict(result, review=None if result['correct'] else explanation(record, unit, result))
    return payload
