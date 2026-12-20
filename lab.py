"""Bounded, read-only simulations. Decisions and ex-post outcomes are separate."""

import hashlib
import json
import math
import re
from collections import deque
from decimal import Decimal

import lab_factors
import lab_risk
import releases
from history import _midnight, _release
from lab_inputs import Bar, load_bars
from storage import DAY, SYMBOL, WIDTH, frame_start


MAX_DAYS = 90
MAX_POINTS = 320
LOOKBACK = 6
FACTOR_NAMES = ('6 根动量', '收盘位置', '主动净买额占比', '带方向量比')
FIELDS = {'symbol', 'frame', 'strategy', 'hold', 'fee', 'slippage', 'oos', 'days', 'start', 'end', 'mode', 'funding'}
METHOD = 'mdh-lab/1.10.0'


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
    mode, funding = args.get('mode', 'latest'), args.get('funding', 'off')
    if mode not in ('latest', 'aligned', 'asof') or funding not in ('off', 'observed'):
        raise ValueError('请选择可用的信号时点和资金费模式。')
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
                start=start, split=split, end=end, step=step, expected=expected,
                mode=mode, lag=int(mode != 'latest'), funding=funding)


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
    if name in ('BTC 收益相关', '6 根波动率'):
        signals = None
    return dict(name=name, n=n, signals=signals, ic=ic, hitPct=100*hits/signals if signals else None)


def _curve(points):
    if len(points) <= MAX_POINTS:
        return points
    # Sample after measuring drawdown on every trade. Preserve the worst trough.
    indices = {i*(len(points)-1)//(MAX_POINTS-2) for i in range(MAX_POINTS-1)}
    indices.add(max(range(len(points)), key=lambda i: points[i]['drawdownPct']))
    return [points[i] for i in sorted(indices)]


def _sample(config, bars, start, end, inputs, funding, extras=None):
    step, hold = config['step'], config['hold']
    lag = config['lag']
    unit_cost = (config['fee']+config['slippage'])/10_000
    expected = (end-start)//step
    factors = [[] for _ in FACTOR_NAMES]
    advanced = {name: [] for name in lab_factors.NAMES}
    risk = lab_risk.Risk(config['funding'])
    trades = deque(maxlen=100)
    equity = [dict(t=start, netPct=0, benchmarkPct=0, drawdownPct=0)]
    gross = net = benchmark = peak = 1.0
    segments = count = wins = candidates = skipped = 0
    drawdown = 0.0
    for group in _segments(bars, step):
        segments += 1
        # Require seven complete bars up to the signal. A gap or the train/test
        # boundary discards any incomplete holding period and resets the lookback.
        # Keep both delayed modes on the same clock grid: filling an old
        # hole later must never move all subsequent entry times. The original
        # next-open method retains its documented reset at each gap.
        first = LOOKBACK + ((start-group[0].t)//step % hold if lag else 0)
        for i in range(first, len(group)-hold-lag, hold):
            candidates += 1
            entry, exit_bar = group[i+1+lag], group[i+hold+lag]
            window = group[i-LOOKBACK:i+1]
            known = None
            if config['mode'] == 'asof':
                observed = [inputs.known(b.t, entry.t) for b in window]
                window = [bar for _, bar in observed]
                if None in window:
                    skipped += 1
                    continue
                known = max(stamp for stamp, _ in observed)
            direction = (window[-1].close > window[0].close)-(window[-1].close < window[0].close)
            if config['strategy'] == 'reversal':
                direction *= -1
            move = (exit_bar.close-entry.open)/entry.open
            if extras is not None:
                for samples, value in zip(factors, _features(window)):
                    if value is not None:
                        samples.append((value, move))
                for name, value in extras.values(window, entry.t, group[0].t).items():
                    if value is not None:
                        advanced[name].append((value, move))
            if not direction or not net:
                continue

            # One unit of initial notional per unit of equity. Costs at both
            # ends are proportional to the actual notional of the respective leg.
            gross_return = direction*move
            costs = unit_cost*(1+exit_bar.close/entry.open)
            exit_ms = exit_bar.t+step-1
            settlement = funding.cost(entry.t, exit_ms, entry.open)
            total = costs+direction*settlement['longCost']
            net_return = gross_return-total
            if math.isclose(gross_return, total, rel_tol=1e-12, abs_tol=1e-15):
                net_return = 0.0
            if extras is not None:
                detail = risk.add(window, group[i+1+lag:i+hold+lag+1], direction, net_return, net, unit_cost, settlement)
            gross *= max(0, 1+gross_return)
            net *= max(0, 1+net_return)
            benchmark *= max(0, 1+move-costs-settlement['longCost'])
            if max(gross, net, benchmark) > 1e280:
                raise ValueError('复利数值超出计算范围，请核实历史行情或缩短区间。')
            count += 1
            wins += net_return > 0
            peak = max(peak, net)
            drawdown = max(drawdown, 100*(peak-net)/peak)
            if extras is None:
                continue
            equity.append(dict(t=exit_ms, netPct=100*(net-1), benchmarkPct=100*(benchmark-1),
                               drawdownPct=100*(peak-net)/peak))
            trades.appendleft(dict(signalMs=group[i].t+step-1, entryMs=entry.t, exitMs=exit_ms,
                                   side='long' if direction > 0 else 'short', entry=entry.open, exit=exit_bar.close,
                                   grossPct=100*gross_return, netPct=100*net_return, knownMs=known, **detail))

    summary = dict(start=start, end=end, count=count, candidates=candidates, skipped=skipped,
                   netPct=100*(net-1) if count else None, drawdownPct=drawdown if count else None,
                   missing=expected-len(bars), stopped=net == 0)
    if extras is None:
        return summary
    return dict(**summary, expected=expected, bars=len(bars), segments=segments, wins=wins,
                winPct=100*wins/count if count else None, risk=risk.summary(),
                grossPct=100*(gross-1) if count else None,
                benchmarkPct=100*(benchmark-1) if count else None,
                equity=_curve(equity) if count else [], trades=list(trades),
                warehouse=extras.coverage(start, end),
                extraFactors=[_factor(name, values) for name, values in advanced.items()],
                factors=[_factor(name, values) for name, values in zip(FACTOR_NAMES, factors)])


def _walk(config, bars, inputs, funding):
    # The fixed rule has no fitted coefficients. Expand only into past folds;
    # start each new forward interval flat, with an independent warm-up.
    start, split, step = config['start'], config['split'], config['step']
    held_out = (config['end']-split)//step
    folds = []
    for i in range(min(3, held_out)):
        a, b = (split+(k*held_out//min(3, held_out))*step for k in (i, i+1))
        folds.append(dict(train=_sample(config, [x for x in bars if x.t < a], start, a, inputs, funding),
                          test=_sample(config, [x for x in bars if a <= x.t < b], a, b, inputs, funding)))
    return folds


def query(db, args, now):
    """Return separate, non-overlapping in- and out-of-sample diagnostics."""
    config = _options(args, now)
    build = releases.current()
    digest = hashlib.sha256(json.dumps([METHOD, build, config], sort_keys=True).encode())
    try:
        inputs = load_bars(db, config, config['symbol'], config['frame'], digest)
        funding = lab_risk.load(db, config, digest)
        extras = lab_factors.load(db, config, digest)
    finally:
        if db is not None:
            _release(db)
    bars = inputs.bars
    split = config['split']
    train = _sample(config, [bar for bar in bars if bar.t < split], config['start'], split, inputs, funding, extras)
    test = _sample(config, [bar for bar in bars if bar.t >= split], split, config['end'], inputs, funding, extras)
    walk = _walk(config, bars, inputs, funding)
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
                needed = LOOKBACK+1+config['hold']+config['lag']
                warnings.append(f'{label}暂无可完成的交易：需连续 {needed} 根且动量非零。')
            elif result['count'] < 30:
                warnings.append(f'{label}只有 {result["count"]} 笔交易，样本较少。')
            if result['skipped']:
                warnings.append(f'{label}跳过 {result["skipped"]}/{result["candidates"]} 个窗口：入场前没有完整的接收凭据。')
            if result['stopped']:
                warnings.append(f'{label}策略权益归零，停止模拟入场，因子仍按全窗统计。')
        if any(part['test']['count'] < 30 for part in walk):
            warnings.append('部分滚动验证段不足 30 笔，请谨慎比较。')
        if any(sample['count'] and sample['risk']['funding']['state'] in ('partial','unknown') for sample in (train,test)):
            warnings.append('资金费记录不足或无结算证据，仅计已核实的费用，未知不代表零费率。')
    # Protect the save/replay contract even when an input parser changes its
    # missing-value policy. The moving wall clock is NOT a research input.
    digest.update(json.dumps([train, test, walk, warnings], sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode())
    # The collector's global queue can change every second, independently of
    # any observation used here. Do not put it in the reproducibility key.
    return dict(**config, warehouseState=extras.index, bars=len(bars), missing=missing, train=train, test=test, warnings=warnings,
                walkForward=walk, fingerprint=digest.hexdigest(), method=METHOD, build=build, asOf=now, args=dict(args))
