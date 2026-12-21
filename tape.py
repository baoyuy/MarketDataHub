"""Bounded read model for the terminal's order book and aggregate trade tape.

No writes, extra stream subscriptions or archive-file reads. Historical responses
use exchange event time (not a reconstruction of the collector's knowledge).
"""

import json
import re

import alerts
import research
import trade_repair
from storage import MINUTE, SYMBOL


BOOK_AGE = 20_000
PRINT_AGE = MINUTE
LARGE_AGE = 30 * MINUTE
PRINT_LIMIT = 40


def _decode(raw, symbol):
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(data, dict) or any(data.get(k, symbol) != symbol for k in ('symbol', 's')):
        return {}
    return data


def _book(db, symbol, end, history):
    # heat20:N contains only the first real book of each 15 second bucket.
    # Probe by key, never substitute a later snapshot from the same bucket.
    keys = ['depth']
    if history:
        keys.extend(f'heat20:{i % research.HEAT_SLOTS}' for i in range(
            (end-BOOK_AGE)//research.HEAT_STEP, (end-1)//research.HEAT_STEP+1))
    slots = ','.join('?' for _ in keys)
    for stamp, raw in db.execute(f'''SELECT updated,payload FROM latest
            WHERE symbol=? AND name IN ({slots}) AND updated>=? AND updated<?
            AND length(CAST(payload AS BLOB))<=65536 ORDER BY updated DESC''',
                                 (symbol, *keys, end-BOOK_AGE, end)):
        row = _decode(raw, symbol)
        if type(stamp) is not int or row.get('T', stamp) != stamp:
            continue
        levels = research._book(row)
        if levels:
            return dict(t=stamp, **levels)


def _prints(db, tables, symbol, end):
    recent, large = {}, {}

    def add(uid, stamp, side, price, qty):
        if (type(uid) is not int or not 0 <= uid <= trade_repair.MAX_ID or type(stamp) is not int
                or not end-LARGE_AGE <= stamp < end or side not in ('buy', 'sell')):
            return
        price, qty = research._number(price), research._number(qty)
        if not price or not qty:
            return
        # Aggregate IDs can exceed the precision of JS numbers.
        item = dict(id=str(uid), t=stamp, side=side, price=price, qty=qty, value=price*qty)
        if stamp >= end-PRINT_AGE:
            recent.setdefault(uid, item)
        if alerts._meets(item['value'], alerts.TRADE_MIN):
            large.setdefault(uid, item)

    if 'latest' in tables:
        latest = db.execute('''SELECT updated,payload FROM latest WHERE symbol=? AND name='aggTrade'
                AND updated>=? AND updated<? AND length(CAST(payload AS BLOB))<=4096''',
                            (symbol, end-PRINT_AGE, end)).fetchone()
        if latest:
            row = _decode(latest[1], symbol)
            if type(row.get('maker')) is bool and row.get('time') == latest[0]:
                add(row.get('id'), latest[0], 'sell' if row['maker'] else 'buy', row.get('price'), row.get('quantity'))
    if 'raw_events' in tables:
        # Bound the work by primary key *before* filtering by symbol. This is
        # deliberately a sample, including while the archiver is catching up.
        for raw, in db.execute('''SELECT payload FROM raw_events NOT INDEXED
                WHERE id>(SELECT max(id) FROM raw_events)-1024 AND source='websocket'
                AND market='futures' AND kind='aggTrade' AND symbol=?
                AND event_time>=? AND event_time<? AND length(CAST(payload AS BLOB))<=4096
                ORDER BY id DESC LIMIT 80''', (symbol, end-PRINT_AGE, end)):
            row = _decode(raw, symbol)
            if trade_repair.valid_print(row):
                add(row['a'], row['T'], 'sell' if row['m'] else 'buy', row['p'], row['q'])
    if 'alert_tape' in tables:
        # This cache outlives raw queue batches but holds only large prints.
        for uid, stamp, side, price, qty in db.execute('''SELECT identity,stamp,side,price,qty
                FROM alert_tape NOT INDEXED WHERE id>(SELECT max(id) FROM alert_tape)-5000
                AND kind='trade' AND symbol=? AND market='futures' AND stamp>=? AND stamp<?
                ORDER BY id DESC LIMIT 80''', (symbol, end-LARGE_AGE, end)):
            if isinstance(uid, str) and re.fullmatch('[0-9]{1,19}', uid):
                add(int(uid), stamp, side, price, qty)

    def newest(rows):
        return sorted(rows.values(), key=lambda x: (x['t'], int(x['id'])), reverse=True)[:PRINT_LIMIT]

    return newest(recent), newest(large)


def _summary(db, tables, symbol, end):
    # Never turn a minute aggregate into a synthetic trade or price ladder.
    t = end//MINUTE*MINUTE-MINUTE
    result = dict(t=t, depth=None, flow=None)
    if 'warehouse_depth' in tables:
        depth = db.execute('''SELECT observed,bids,asks,bid_wall,ask_wall,spread_bps FROM warehouse_depth
                              WHERE symbol=? AND t=? AND observed>=? AND observed<?''', (symbol, t, t, t+MINUTE)).fetchone()
        if depth and type(depth[0]) is int and all(research._number(x) is not None for x in depth[1:]):
            result['depth'] = dict(zip(('t','bids','asks','bidWall','askWall','spreadBps'), depth))
    if 'warehouse_minutes' in tables:
        flow = db.execute('''SELECT buys,sells,large_buys,large_sells,trades,conflicts FROM warehouse_minutes
                             WHERE market='futures' AND symbol=? AND t=?''', (symbol, t)).fetchone()
        if flow and all(research._number(x) is not None for x in flow):
            result['flow'] = dict(zip(('buys','sells','largeBuys','largeSells','trades','conflicts'), flow))
    return result


def query(db, root, args, now):
    if (not isinstance(args, dict) or set(args) not in ({'symbol'}, {'symbol','at'})
            or not isinstance(args['symbol'], str) or not SYMBOL.fullmatch(args['symbol'])):
        raise ValueError('无效的盘口合约或参数。')
    symbol = args['symbol']
    at = args.get('at')
    if 'at' in args:
        if not isinstance(at, str) or not re.fullmatch('[1-9][0-9]{12}', at) or int(at)>now:
            raise ValueError('请选择已结束的历史时点。')
        at = int(at)
    end = at if at is not None else now+1
    result = dict(symbol=symbol, at=at, now=now, minimum=alerts.TRADE_MIN,
                  source='snapshot' if db is None else 'database', depth=None, trades=[], large=[], minute=None)
    if db is None:
        # Offline books live in the already-loaded symbol detail. Never take
        # its newest (possibly future) levels for a historical hover.
        return result
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'latest' in tables:
        result['depth'] = _book(db, symbol, end, at is not None)
    if at is None or now-at < LARGE_AGE:
        result['trades'], result['large'] = _prints(db, tables, symbol, end)
    if at is not None:
        result['minute'] = _summary(db, tables, symbol, end)
    return result
