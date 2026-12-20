"""Bounded simulations on the current revision of closed futures candles. No order or ledger writes."""

import json
import math
import re
from collections import deque
from decimal import Decimal
from typing import NamedTuple, Optional

from history import _midnight, _release
from research import _number, _trade_flow
from storage import DAY, SYMBOL, WIDTH, frame_start


MAX_DAYS = 90
MAX_POINTS = 320
LOOKBACK = 6
FACTOR_NAMES = ('6 根动量', '收盘位置', '主动净买额占比', '带方向量比')
FIELDS = {'symbol', 'frame', 'strategy', 'hold', 'fee', 'slippage', 'oos', 'days', 'start', 'end'}


def _integer(value, maximum):
    if not re.fullmatch('[1-9][0-9]?', value) or int(value) > maximum:
        raise ValueError('天数应为 1–90，持有根数应为 1–48。')
    return int(value)


def _bps(value):
    if not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,2})?', value) or float(value) > 100:
        raise ValueError('单边手续费和滑点各为 0–100 个基点，最多两位小数。')
    return float(value)


def _options(args, now):
    if (not isinstance(args, dict) or set(args)-FIELDS or
            not all(isinstance(v, str) and 0 < len(v) <= 64 for v in args.values())):
        raise ValueError('回测参数无效。')
    symbol = args.get('symbol', '')
    frame, strategy = args.get('frame', '5m'), args.get('strategy', 'trend')
    oos = args.get('oos', '30')
    if (not SYMBOL.fullmatch(symbol) or frame not in ('5m', '15m', '1h', '4h') or
            strategy not in ('trend', 'reversal') or oos not in ('20', '30', '40', '50')):
        raise ValueError('请检查合约、周期、策略和样本外比例。')
    step = WIDTH[frame]
    last = frame_start(frame, now)
    if 'start' in args or 'end' in args:
        if 'days' in args or 'start' not in args or 'end' not in args:
            raise ValueError('请选择相对天数或完整的 UTC 日期区间。')
        start, end = _midnight(args['start']), _midnight(args['end'])+DAY
        if start < 0 or not DAY <= end-start <= MAX_DAYS*DAY or end-DAY > now:
            raise ValueError('日期区间限 1–90 天，结束日期不得晚于今天（UTC）。')
        end = min(last, end)
    else:
        start, end = last-_integer(args.get('days', '7'), MAX_DAYS)*DAY, last
    expected = (end-start)//step
    # Split by the requested clock lattice, never by the number of surviving observations.
    split = start+(expected*(100-int(oos))//100)*step
    return dict(symbol=symbol, frame=frame, strategy=strategy, hold=_integer(args.get('hold', '3'), 48),
                fee=_bps(args.get('fee', '4')), slippage=_bps(args.get('slippage', '2')), oos=int(oos),
                start=start, split=split, end=end, step=step, expected=expected)


class Bar(NamedTuple):
    t: int
    open: float
    high: float
    low: float
    close: float
    quote: Optional[float]
    flow: Optional[float]


def _bars(db, config):
    if db is None:
        return []
    step = config['step']
    # Read one bounded range via (symbol,frame,opened); release the WAL snapshot
    # before CPU-bound work. An invalid row is a hole, never a synthetic fill.
    rows = db.execute('''SELECT opened, CASE WHEN length(payload)<=4096 THEN payload END FROM candles
        WHERE symbol=? AND frame=? AND opened>=? AND opened<? ORDER BY opened LIMIT ?''',
        (config['symbol'], config['frame'], config['start'], config['end'], config['expected']+1)).fetchall()
    _release(db)
    if len(rows) > config['expected']:
        raise ValueError('历史记录超出所选周期的时间格，请先核查数据。')
    bars = []
    for t, raw in rows:
        try:
            row = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            continue
        if (type(t) is not int or t % step or not isinstance(row, list) or len(row) < 7 or
                type(row[0]) is not int or row[0] != t or type(row[6]) is not int or row[6] != t+step-1):
            continue
        op, high, low, close = map(_number, row[1:5])
        if not all((op, high, low, close)) or not low <= min(op, close) <= max(op, close) <= high:
            continue
        quote = _number(row[7]) if len(row) > 7 else None
        flow = _trade_flow(row)
        bars.append(Bar(t, op, high, low, close, quote, flow['net']/quote if flow and quote else None))
    return bars


def _segments(bars, step):
    first = 0
    for i in range(1, len(bars)):
        if bars[i].t != bars[i-1].t+step:
            yield bars[first:i]
            first = i
    if bars:
        yield bars[first:]


def _features(window):
    bar = window[-1]
    momentum = (bar.close-window[0].close)/window[0].close
    position = None
    if bar.high > bar.low:
        # A close exactly at a decimal midpoint is neutral. Binary roundoff
        # must not turn it into a directional signal or a spurious hit.
        high, low, close = (Decimal(str(x)) for x in (bar.high, bar.low, bar.close))
        position = float((2*close-high-low)/(high-low))
    amounts = [item.quote for item in window[:-1]]
    relative = None
    if bar.quote is not None and None not in amounts and sum(amounts):
        relative = ((bar.close > bar.open)-(bar.close < bar.open))*LOOKBACK*bar.quote/sum(amounts)
    return momentum, position, bar.flow, relative


def _factor(name, pairs):
    n = len(pairs)
    signals = sum(x != 0 for x, _ in pairs)
    hits = sum(x*y > 0 for x, y in pairs)
    ic = None
    if n >= 6:
        xs, ys = zip(*pairs)
        if min(xs) != max(xs) and min(ys) != max(ys):
            mx, my = math.fsum(xs)/n, math.fsum(ys)/n
            dx, dy = [x-mx for x in xs], [y-my for y in ys]
            sx, sy = math.hypot(*dx), math.hypot(*dy)
            corr = math.fsum(x/sx * (y/sy) for x, y in zip(dx, dy))
            ic = max(-1, min(1, corr))
    return dict(name=name, n=n, signals=signals, ic=ic, hitPct=100*hits/signals if signals else None)


def _curve(points):
    if len(points) <= MAX_POINTS:
        return points
    # Sample after measuring drawdown on every trade. Preserve the worst trough.
    indices = {i*(len(points)-1)//(MAX_POINTS-2) for i in range(MAX_POINTS-1)}
    indices.add(max(range(len(points)), key=lambda i: points[i]['drawdownPct']))
    return [points[i] for i in sorted(indices)]


def _sample(config, bars, start, end):
    step, hold = config['step'], config['hold']
    unit_cost = (config['fee']+config['slippage'])/10_000
    expected = (end-start)//step
    factors = [[] for _ in FACTOR_NAMES]
    trades = deque(maxlen=100)
    equity = [dict(t=start, netPct=0, benchmarkPct=0, drawdownPct=0)]
    gross = net = benchmark = peak = 1.0
    segments = count = wins = 0
    for group in _segments(bars, step):
        segments += 1
        # Require seven complete bars up to the signal. A gap or the train/test
        # boundary discards any incomplete holding period and resets the lookback.
        for i in range(LOOKBACK, len(group)-hold, hold):
            features = _features(group[i-LOOKBACK:i+1])
            direction = (features[0] > 0)-(features[0] < 0)
            if config['strategy'] == 'reversal':
                direction *= -1
            entry, exit_bar = group[i+1], group[i+hold]
            move = (exit_bar.close-entry.open)/entry.open
            for samples, value in zip(factors, features):
                if value is not None:
                    samples.append((value, move))
            if not direction or not net:
                continue

            # One unit of initial notional per unit of equity. Costs at both
            # ends are proportional to the actual notional of the respective leg.
            gross_return = direction*move
            costs = unit_cost*(1+exit_bar.close/entry.open)
            net_return = gross_return-costs
            if math.isclose(gross_return, costs, rel_tol=1e-12, abs_tol=1e-15):
                net_return = 0.0
            gross *= max(0, 1+gross_return)
            net *= max(0, 1+net_return)
            benchmark *= max(0, 1+move-costs)
            if max(gross, net, benchmark) > 1e280:
                raise ValueError('复利数值超出计算范围，请核实历史行情或缩短区间。')
            count += 1
            wins += net_return > 0
            peak = max(peak, net)
            exit_ms = exit_bar.t+step-1
            equity.append(dict(t=exit_ms, netPct=100*(net-1), benchmarkPct=100*(benchmark-1),
                               drawdownPct=100*(peak-net)/peak))
            trades.appendleft(dict(signalMs=group[i].t+step-1, entryMs=entry.t, exitMs=exit_ms,
                                   side='long' if direction > 0 else 'short', entry=entry.open, exit=exit_bar.close,
                                   grossPct=100*gross_return, netPct=100*net_return))

    return dict(start=start, end=end, expected=expected, bars=len(bars), missing=expected-len(bars), stopped=net == 0,
                segments=segments, count=count, wins=wins, winPct=100*wins/count if count else None,
                grossPct=100*(gross-1) if count else None, netPct=100*(net-1) if count else None,
                benchmarkPct=100*(benchmark-1) if count else None,
                drawdownPct=max(p['drawdownPct'] for p in equity) if count else None,
                equity=_curve(equity) if count else [], trades=list(trades),
                factors=[_factor(name, values) for name, values in zip(FACTOR_NAMES, factors)])


def query(db, args, now):
    """Return separate, non-overlapping in- and out-of-sample diagnostics."""
    config = _options(args, now)
    bars = _bars(db, config)
    split = config['split']
    train = _sample(config, [bar for bar in bars if bar.t < split], config['start'], split)
    test = _sample(config, [bar for bar in bars if bar.t >= split], split, config['end'])
    missing = config['expected']-len(bars)
    warnings = []
    if db is None:
        warnings.append('未挂载行情数据库，无法回测。')
    elif not config['expected']:
        warnings.append('所选区间尚无应收盘的时间格。')
    elif not bars:
        warnings.append('所选区间没有可用的已收盘 K 线。')
    elif missing:
        warnings.append(f'缺少或无效 {missing} 根 K 线；跨缺口交易不计，缺口后重新预热，结果可能有偏差。')
    if bars:
        for label, result in (('样本内', train), ('样本外', test)):
            if not result['count']:
                warnings.append(f'{label}暂无可完成的交易：需连续 {LOOKBACK+1+config["hold"]} 根且动量非零。')
            elif result['count'] < 30:
                warnings.append(f'{label}只有 {result["count"]} 笔交易，样本较少。')
            if result['stopped']:
                warnings.append(f'{label}策略权益归零，停止模拟入场，因子仍按全窗统计。')
    return dict(**config, bars=len(bars), missing=missing, train=train, test=test, warnings=warnings)
