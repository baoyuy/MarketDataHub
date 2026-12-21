"""Intraday panels sharing the terminal cursor's bounded read transaction."""

import alerts
import lens
import warehouse
from research import _number, _trade_flow
from storage import DAY, WIDTH

STEP = WIDTH['5m']
RATIOS = {'global': 'globalLongShortAccountRatio', 'account': 'topLongShortAccountRatio',
          'position': 'topLongShortPositionRatio'}


def _recent(db, symbol, start, end, at):
    """A limited, deduplicated fallback; never add the same print to warehouse sums."""
    if not alerts._ready(db):
        return {}, []
    groups = {}
    for t, kind, side, value in db.execute('''SELECT stamp,kind,side,value FROM alert_tape NOT INDEXED
            WHERE id>(SELECT max(id) FROM alert_tape)-5000 AND symbol=? AND market='futures'
            AND stamp>=? AND stamp<?''', (symbol, start, end)):
        value = _number(value)
        if type(t) is not int or not value:
            continue
        row = groups.setdefault(t//STEP*STEP, {})
        if kind == 'liquidation' and side in ('long', 'short'):
            row.setdefault('longUsd', 0.)
            row.setdefault('shortUsd', 0.)
            row[side+'Usd'] += value
            row['snapshots'] = row.get('snapshots', 0)+1
        elif kind == 'trade' and side in ('buy', 'sell') and alerts._meets(value, warehouse.LARGE):
            row.setdefault('largeBuys', 0.)
            row.setdefault('largeSells', 0.)
            row['largeBuys' if side == 'buy' else 'largeSells'] += value
    events = [dict(t=t, detail=text[:180], market=market) for t, text, market in db.execute('''
        SELECT t,detail,market FROM alert_events WHERE id>(SELECT max(id) FROM alert_events)-2000
        AND symbol=? AND t>=? AND t<=? AND observed<=? ORDER BY t DESC,id DESC LIMIT 6''',
        (symbol, at-DAY, at, at)) if isinstance(text, str)]
    return groups, events


def build(db, snapshot, symbol, at, paid):
    """Grid keys are close boundaries. Sparse fields mean missing, never zero."""
    end = at//STEP*STEP
    start = end-DAY
    grid = {t: {'t': t} for t in range(start+STEP, end+1, STEP)}
    perp, spot = (lens._window(db, snapshot, symbol, frame, at, DAY//STEP) for frame in ('5m', 'spot_5m'))
    interest = lens._observations(db, snapshot, symbol, at, 'openInterestHist')
    indexed = warehouse.features(db, symbol, start, end, STEP)
    recent, events = _recent(db, symbol, start, end, at)
    for t, point in grid.items():
        opened = t-STEP
        bar, cash = perp.get(opened), spot.get(opened)
        if bar:
            point['close'] = bar[4]
            flow = _trade_flow(bar)
            if flow:
                point.update(buy=flow['buy'], sell=flow['sell'], net=flow['net'], buyPct=flow['buyPct'])
        if cash:
            point['spot'] = cash[4]
            flow = _trade_flow(cash)
            if flow:
                point['spotNet'] = flow['net']
            if bar:
                point['basis'] = lens._change(bar[4], cash[4])
        if t in interest:
            point['oi'], point['notional'] = interest[t]
        stored, sample = indexed.get(opened, {}), recent.get(opened, {})
        for key in ('bids', 'asks', 'bidWall', 'askWall', 'spreadBps', 'tradeMinutes', 'conflicts'):
            if stored.get(key) is not None:
                point[key] = stored[key]
        if stored.get('imbalance') is not None:
            point['imbalance'] = stored['imbalance']*100
        for src, fields in (('largeSource', ('largeBuys', 'largeSells')),
                            ('forceSource', ('longUsd', 'shortUsd', 'snapshots'))):
            if src == 'largeSource' and stored.get('conflicts'):
                continue
            source = stored if stored.get(fields[0]) is not None else sample
            if source.get(fields[0]) is not None:
                point[src] = 'warehouse' if source is stored else 'sample'
                point.update({key: source[key] for key in fields})
    for key, name in RATIOS.items():
        seen = set()
        for t, row in lens._rows(db, snapshot, symbol, name, start+1, end, DAY//STEP):
            if (t in grid and isinstance(row, dict) and row.get('symbol', symbol) == symbol
                    and type(row.get('timestamp', t)) is int and row.get('timestamp', t) == t):
                if t in seen:
                    grid[t].pop(key, None)
                else:
                    seen.add(t)
                    grid[t][key] = _number(row.get('longShortRatio'))
    return dict(points=list(grid.values()), events=events,
                rates=[dict(t=t, rate=paid[t]) for t in sorted(paid) if at-30*DAY < t <= at])
