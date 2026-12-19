"""Local, chronological 15m analogs. Outcome is the next hour, not a strategy win rate."""

from statistics import median

from indicators import change, stamp


def pattern(window):
    previous = window[:-1]
    latest = float(window[-1][4])
    high = max(float(bar[2]) for bar in previous)
    low = min(float(bar[3]) for bar in previous)
    position = '上破' if latest > high else '下破' if latest < low else '区间内'
    volume = median(float(bar[7]) for bar in previous)
    move = change(latest, window[-5][4])
    ranges = [change(bar[2], bar[3]) for bar in previous]
    scale = median(ranges)
    direction = '涨' if move > scale else '跌' if move < -scale else '横'
    return (position, direction, '放量' if float(window[-1][7]) > 1.5*volume else '常量',
            '高波动' if scale >= 2 else '中波动' if scale >= 0.5 else '低波动')


def analogs(bars, fee_bps, slip_bps):
    horizon, split = 4, int(len(bars)*0.7)
    current = pattern(bars[-21:])
    outcomes = {'earlier': [], 'recent': []}
    available = 20
    for index in range(20, len(bars)-21-horizon):
        if index < available or index < split <= index+horizon or pattern(bars[index-20:index+1]) != current:
            continue
        entry, end = float(bars[index+1][1]), float(bars[index+horizon][4])
        move = change(end, entry)
        costs = (fee_bps+slip_bps)*(1+end/entry)/100 if slip_bps is not None else None
        outcomes['earlier' if index < split else 'recent'].append((move, costs))
        available = index+horizon
    result = dict(pattern=current, horizon='下根开盘至1小时后收盘', splitAt=stamp(bars[split][0]),
                  feeBpsPerSide=fee_bps, slipBpsPerSide=slip_bps, fundingIncluded=False)
    for segment, samples in outcomes.items():
        stats = dict(count=len(samples))
        if len(samples) >= 5:
            stats.update(medianPct=median(move for move, _ in samples),
                         worstPct=min(move for move, _ in samples), bestPct=max(move for move, _ in samples))
            if slip_bps is not None:
                stats.update(longAfterCostPct=median(move-cost for move, cost in samples),
                             shortAfterCostPct=median(-move-cost for move, cost in samples))
        result[segment] = stats
    return result
