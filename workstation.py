"""A bounded, read-only desk on a shared lattice of confirmed five-minute closes."""

import math

import research
from research import STEP, _closed, _number, _series, _trade_flow
from storage import DAY, SYMBOL


BTC = 'BTCUSDT'
MAX_PAIRS = 6


def _bars(db, symbol, start, end, frame='5m'):
    for t, raw in _closed(db, symbol, frame, start, end):
        op, high, low, close = map(_number, raw[1:5])
        if not all((op, high, low, close)) or not low <= min(op, close) <= max(op, close) <= high:
            continue
        flow = _trade_flow(raw)
        yield t, dict(open=op, high=high, low=low, close=close,
                      volume=_number(raw[7]) if len(raw) > 7 else None, net=flow['net'] if flow else None)


def _measure(db, symbol, key, field, start, end):
    return {t: n for t, r in _series(db, symbol, key, start, end)
            if not t % STEP and (n := _number(r.get(field))) is not None}


def _settlements(db, symbol, start, end):
    for t, r in _series(db, symbol, 'fundingRate', start, end):
        n = _number(r.get('fundingRate'), signed=True)
        if n is not None:
            yield t, n * 100


def _change(x, base):
    return 100 * (x / base - 1) if x is not None and base else None


def _chart(db, root, symbol, slots, warnings):
    start, end = slots[0] - STEP, slots[-1]
    bars = dict(_bars(db, symbol, start, end))
    if len(bars) < len(slots):
        warnings.append(f'合约收盘覆盖 {len(bars)}/{len(slots)}。缺失时段留空，CVD 遇缺口重新起算。')
    points = {t: dict(t=t, **bars.get(t, {})) for t in slots}
    cvd = 0
    for t, point in points.items():
        if point.get('net') is None:
            cvd = 0
        else:
            cvd += point['net']
            point['cvd'] = cvd
    for t, spot in _bars(db, symbol, start, end, 'spot_5m'):
        if t in bars:
            points[t]['basis'] = _change(bars[t]['close'], spot['close'])
    for name, key, field in [('oi', 'openInterestHist', 'sumOpenInterest'),
                             ('ratio', 'topLongShortPositionRatio', 'longShortRatio')]:
        for t, v in _measure(db, symbol, key, field, start+1, end).items():
            points[t][name] = v
    # Settlements are instants, not a continuous mark. Use the first boundary >= t.
    for t, rate in _settlements(db, symbol, start+1, end):
        points[(t-1)//STEP*STEP+STEP].update(funding=rate, fundingTime=t)

    # Downsample only the actual books. Never backfill the 30m ring with a current book.
    depth = research._depth(db, symbol, start, end-1, [])
    for p in depth['points']:
        points[p['t']//STEP*STEP+STEP].update(bid=p['bid'], ask=p['ask'], depthTime=p['sampledAt'])
    for p in depth['heat']:
        points[p['t']//STEP*STEP+STEP]['book'] = p
    # The force-order reader closes the SQLite read snapshot before reading immutable
    # files. Keep this last, and never scan additional days to populate empty slots.
    force = research._liquidations(db, root, symbol, start, end-1, warnings)
    for p in force['points']:
        points[p['t']+STEP].update(long=p['long'], short=p['short'])
    return dict(symbol=symbol, points=list(points.values()))


def _correlation(left, right):
    common = sorted(left.keys() & right.keys())
    n = len(common)
    if n < 6:
        return None, n
    xs, ys = ([returns[t] for t in common] for returns in [left, right])
    if min(xs) == max(xs) or min(ys) == max(ys):
        return None, n
    mx, my = math.fsum(xs)/n, math.fsum(ys)/n
    # Avoid overflow when a malformed market value implies an enormous percentage move.
    sx = math.hypot(*(x-mx for x in xs))
    sy = math.hypot(*(y-my for y in ys))
    r = math.fsum((x-mx)/sx * ((y-my)/sy) for x, y in zip(xs, ys))
    return max(-1, min(1, r)), n


def _compare(db, symbols, slots, warnings):
    start, end = slots[0] - STEP, slots[-1]
    returns, results = {}, {}
    for symbol in dict.fromkeys([BTC, *symbols]):
        bars = dict(_bars(db, symbol, start, end))
        # Common window OPEN, not the first available close of each coin. A missing
        # first candle invalidates that coin's base, but not the others' time series.
        base = bars.get(slots[0], {}).get('open')
        changes = [_change(bars[t]['close'], base) if t in bars else None for t in slots]
        returns[symbol] = {t: _change(bar['close'], bars[t-STEP]['close'])
                           for t, bar in bars.items() if t-STEP in bars}
        results[symbol] = dict(symbol=symbol, change=changes[-1], curve=changes, coverage=len(bars))
        if symbol not in symbols:
            continue
        oi = _measure(db, symbol, 'openInterestHist', 'sumOpenInterest', start, end)
        oi_delta = _change(oi.get(end), oi.get(start))
        net = [r['net'] for r in bars.values() if r['net'] is not None]
        funding = list(_settlements(db, symbol, end-DAY, end))
        # Latest closed turnover / mean of the previous 12 completed bars, excluding
        # itself. The shortest selectable window needs one additional historical bar.
        if len(slots) == 12:
            bars.update(_bars(db, symbol, start-STEP, start))
        volumes = [bars.get(end-i*STEP, {}).get('volume') for i in range(13)]
        multiple = None
        if None not in volumes and (total := sum(volumes[1:])):
            multiple = volumes[0] * 12 / total
        results[symbol].update(oiChange=oi_delta, volumeRatio=multiple,
                               net=math.fsum(net) if len(net) == len(slots) else None,
                               funding=funding[-1][1] if funding else None,
                               fundingTime=funding[-1][0] if funding else None)
    for symbol in symbols:
        pair = results[symbol]
        pair['correlation'], pair['sampleSize'] = _correlation(returns[symbol], returns[BTC])
        baseline = results[BTC]['change']
        pair['relative'] = pair['change'] - baseline if None not in (pair['change'], baseline) else None
    if any(results[s]['coverage'] < len(slots) for s in symbols):
        warnings.append('部分币种缺少收盘数据。首柱缺失不计算累计收益，全段净流仅使用完整窗口。')
    if results[BTC]['change'] is None:
        warnings.append('缺少 BTC 同期首尾价格，无法计算相对强度。')
    return dict(times=slots, pairs=[results[s] for s in symbols])


def query(db, root, args, now):
    hours = args.get('hours', '4')
    if hours not in ('1', '4', '12', '24') or set(args)-{'hours'} not in ({'symbol'}, {'symbols'}):
        raise ValueError('无效的工作台查询')
    compare = 'symbols' in args
    symbols = args['symbols'].split(',') if compare else [args['symbol']]
    if len(symbols) > MAX_PAIRS or len(set(symbols)) != len(symbols) or any(not SYMBOL.fullmatch(s) for s in symbols):
        raise ValueError('无效的工作台合约')
    end = now//STEP*STEP
    start = end-int(hours)*12*STEP
    slots = list(range(start+STEP, end+1, STEP))
    warnings = [] if db is not None else ['未挂载行情数据库。']
    data = _compare(db, symbols, slots, warnings) if compare else _chart(db, root, symbols[0], slots, warnings)
    return dict(mode='compare' if compare else 'chart', hours=int(hours), step=STEP, start=start, end=end,
                warnings=warnings, **data)
