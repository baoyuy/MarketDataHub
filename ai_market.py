"""Read-only, bounded market evidence for the local research client.

The caller supplies a dedicated SQLite read transaction. In particular, this
module never invokes the skill's remote fallback, cache or prediction ledger.
"""

import hashlib
import json
import re
from statistics import median

import storage
from storage import DAY, MINUTE, WIDTH, frame_start

import analyze
import diagnostics
import factors
import forecast
import lab
import lab_inputs
import lens
import research
import tape
import warehouse
from analogs import pattern


VIEWS = {
    'market': set(), 'snapshot': {'symbol'}, 'candles': {'symbol', 'frame', 'limit', 'at'},
    'history': {'symbol', 'at'}, 'features': {'symbol', 'symbols', 'factor', 'horizon', 'frame', 'days', 'oos', 'at'},
    'backtest': lab.FIELDS-{'mode', 'funding'},
    **{name: {'symbol', 'hours'} for name in ('quality', 'orderflow', 'depth', 'derivatives')},
}
RUN_LIMIT = 32_768
FRAME_FIELDS = ('frame', 'bias', 'close', 'atr14', 'rsi14', 'ema9', 'ema21')
STEP = WIDTH['5m']


def _clock(db, now):
    try:
        offset = storage.get(db, '', 'clock', now, 120_000)['offset']
        if type(offset) is int and abs(offset) <= 3000:
            return now+offset, []
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    return now, ['交易所时钟缺失、过期或偏差过大，暂按服务器时间查看，不能发布预测。']


def _context(db, symbol, instant, *, brief=False):
    # Keep all watchlist rows and the optional snapshot in one read transaction.
    names = lens.FRAMES[:3] if brief else lens.FRAMES
    bars = {name: lens._bars(db, {}, symbol, name, instant, 100 if brief else 400) for name in names}
    frames = [lens._frame(name, rows) for name, rows in bars.items()]
    spot = lens._spot(bars['5m'], lens._bars(db, {}, symbol, 'spot_5m', instant, 12))
    oi = lens._oi(lens._observations(db, {}, symbol, instant, 'openInterestHist'), bars['5m'], instant)
    funding = lens._funding({} if brief else lens._observations(db, {}, symbol, instant, 'fundingRate'), instant)
    result = lens._context(frames, oi, spot, funding)
    warnings = result.pop('risks')
    missing = [row['frame'] for row in frames if row['bias'] is None]
    if missing:
        warnings.append('、'.join(missing)+' 连续收盘样本不足。')
    if oi['change1h'] is None:
        warnings.append('持仓量缺少新鲜的 1 小时对照。')
    if spot['perpNet1h'] is None:
        warnings.append('合约主动净额缺少连续的 1 小时观测。')
    return dict(**result, warnings=warnings, oiChange1h=oi['change1h'], net1h=spot['perpNet1h'],
                frames=[{k: row[k] for k in FRAME_FIELDS} for row in frames])


def _market(db, symbols, instant):
    rows = []
    for symbol in symbols:
        context = _context(db, symbol, instant, brief=True)
        context.pop('frames')
        ticker = research._latest(db, symbol, 'ticker', instant)
        price = research._number(ticker.get('lastPrice'))
        change = research._number(ticker.get('priceChangePercent'), signed=True)
        updated = ticker.get('closeTime')
        if (ticker.get('symbol') != symbol or type(updated) is not int or not -5000 <= instant-updated <= 20_000
                or not price or change is None):
            price = change = updated = None
            context['warnings'].append('24 小时报价缺失或已过期。')
        rows.append(dict(symbol=symbol, price=price, changePct=change, updated=updated, **context))
    return dict(asOf=instant, rows=rows)


def _continuity(db, market, symbol, start, end):
    # Runs are split at minute boundaries. Check the *materialized* ID sequence
    # independently of the repair queue, even if no gaps were registered there.
    runs = db.execute('''SELECT lo,hi,t FROM warehouse_runs INDEXED BY warehouse_by_day
        WHERE market=? AND symbol=? AND t/86400000 BETWEEN ? AND ? AND t>=? AND t<?
        ORDER BY t/86400000,lo LIMIT ?''', (market, symbol, start//DAY, (end-1)//DAY, start, end, RUN_LIMIT+1))
    hi = previous = None
    sampled = gaps = missing = 0
    examples = []
    truncated = False
    for lo, last, stamp in runs:
        if sampled >= RUN_LIMIT:
            truncated = True
            break
        if hi is not None and lo > hi+1:
            gaps += 1
            missing += lo-hi-1
            if len(examples) < 10:
                examples.append(dict(firstId=str(hi+1), lastId=str(lo-1), before=previous, after=stamp))
        hi, previous = last, stamp
        sampled += 1
    return dict(runs=sampled, truncated=truncated, gaps=gaps, missingIds=missing, examples=examples)


def _quality(db, symbol, instant, hours):
    end = frame_start('1m', instant)
    start = end-hours*WIDTH['1h']
    expected = hours*60
    state = warehouse.status(db, instant)
    warnings = []
    offline = [dict(channel=channel, since=since) for channel, since in db.execute(
        'SELECT channel,started FROM stream_interruptions WHERE symbol=? AND ended IS NULL ORDER BY channel LIMIT 8',
        (symbol,))]
    repairs = dict(db.execute('''SELECT state,count(*) FROM trade_gaps WHERE symbol=?
        AND state IN ('pending','daily','unavailable','legacy') AND lower_ms<? AND upper_ms>=? GROUP BY state''',
                              (symbol, end, start)))
    if offline:
        warnings.append('存在未恢复的实时通道。')
    if repairs:
        warnings.append('区间内有未消除的成交补采缺口。')
    if state['state'] != 'idle' or state['invalid']:
        warnings.append('研究仓未就绪、仍有归档在处理或存在无效事件。')
    trades, depth = {}, None
    if state['ready']:
        for market, label in [('futures', '合约'), ('spot', '现货')]:
            intervals = _continuity(db, market, symbol, start, end)
            minutes, conflicts, last = db.execute('''SELECT count(*),coalesce(sum(conflicts),0),max(t)
                FROM warehouse_minutes WHERE market=? AND symbol=? AND t>=? AND t<?''',
                                                    (market, symbol, start, end)).fetchone()
            trades[market] = dict(minutes=minutes, conflicts=conflicts, lastMinute=last, **intervals)
            if minutes < expected or conflicts or intervals['gaps'] or intervals['truncated']:
                warnings.append(f'{label}聚合成交观测 {minutes}/{expected} 分钟，ID 跳号 {intervals["gaps"]} 段，'
                                f'冲突 {conflicts} 条。'+('检查已截断。' if intervals['truncated'] else ''))
        bucket = 5000 if symbol in storage.CORE else 15000
        present = {t for t, in db.execute('''SELECT t FROM warehouse_depth WHERE symbol=? AND t>=? AND t<?
            AND observed>=t+? AND observed<t+? AND bids>0 AND asks>0''', (symbol, start, end, MINUTE-bucket, MINUTE))}
        missing = [t for t in range(start, end, MINUTE) if t not in present]
        depth = dict(bucketMs=bucket, missingMinutes=len(missing), examples=missing[:10])
        if missing:
            warnings.append(f'合约分钟末盘口未观测到 {len(missing)}/{expected} 个时间格。')
    return dict(symbol=symbol, asOf=instant, start=start, end=end, expectedMinutes=expected, warehouse=state,
                trades=trades, depth=depth, openRepairs=repairs, offline=offline, warnings=warnings,
                scope='已归档的内部相邻 ID 与分钟末观测，不含窗口两端以外的 ID；缺测可能是无成交或归档延迟，非全量捕获率。')


def _snapshot(db, symbol, now, instant, clock_warnings):
    quality = _quality(db, symbol, instant, 1)
    evidence = _context(db, symbol, instant)
    warnings = evidence['warnings']
    warnings.extend(clock_warnings)
    warnings.extend(quality['warnings'])
    report = prediction = None
    levels = []
    if not clock_warnings:
        try:
            data = storage.snapshot(db, symbol, now)
            candidate = analyze.summarize(data, symbol, data['time']['serverTime'])
            json.dumps(candidate, allow_nan=False)
            report = candidate
            if report['status'] == 'complete':
                candidate = forecast.forecast(report, instant)
                json.dumps(candidate, allow_nan=False)
                prediction = candidate
            else:
                warnings.extend(report['missing'])
        except (*analyze.BAD_DATA, RecursionError):
            warnings.append('实时行情过期、缺失或校验失败，请核对报价、盘口、收盘连续性和衍生品数据。')
    if report:
        evidence['stage'] = report['market']['stage']
        zones = report['market'].get('levels', {})
        for key, edge, label in [('support', 'high', '支撑'), ('resistance', 'low', '阻力')]:
            levels.extend(dict(label=f'{label}{i}', price=zone[edge]) for i, zone in enumerate(zones.get(key, [])[:3], 1))
    if prediction is None:
        warnings.append('预测所需输入不足或波动尺度无效；仅供观察，不能发布。')
    return dict(symbol=symbol, asOf=instant, analysis=report, forecast=prediction, quality=quality,
                levels=levels, evidence=evidence)


def _bars(db, symbol, frame, at, limit):
    end = frame_start(frame, at)
    step = WIDTH[frame.removeprefix('spot_')]
    start = end-step*limit
    inputs = lab_inputs.load_bars(db, dict(start=start, end=end, mode='asof'), symbol, frame, hashlib.sha256())
    return start, end, step, inputs


def _candles(db, symbol, args, at):
    frame, limit = args.get('frame', '5m'), args.get('limit', '120')
    if ((frame not in WIDTH or frame == '1w') and frame not in ('spot_1m', 'spot_5m')
            or not re.fullmatch('[1-9][0-9]{0,2}|1000', limit)):
        raise ValueError('请选择有效的 K 线周期，最多 1,000 根。')
    start, end, step, inputs = _bars(db, symbol, frame, at, int(limit))
    rows = []
    for t in range(start, end, step):
        received, item = inputs.known(t, at)
        if item is not None:
            rows.append(dict(received=received, **item._asdict()))
    missing = int(limit)-len(rows)
    return dict(symbol=symbol, asOf=at, mode='asof', frame=frame, start=start, end=end, step=step,
                rows=rows, missing=missing, warnings=['缺失或无接收凭据的时间格已留空。'] if missing else [])


def _pattern(window):
    if any(b is None or b.quote is None for b in window):
        return None
    return list(pattern([[b.t, b.open, b.high, b.low, b.close, None, None, b.quote] for b in window]))


def _distribution(examples):
    moves = [item['movePct'] for item in examples]
    result = dict(count=len(moves), medianPct=None, upPct=None, bestPct=None, worstPct=None)
    if len(moves) >= 5:
        result.update(medianPct=median(moves), upPct=100*sum(m > 0 for m in moves)/len(moves),
                      bestPct=max(moves), worstPct=min(moves))
    return result


def _history(db, symbol, at):
    # Use the same shape definition as the live skill, but like the lab wait
    # one extra bar before entry so the trigger can actually have arrived.
    limit = 30*DAY//WIDTH['15m']
    start, end, step, inputs = _bars(db, symbol, '15m', at, limit)
    split = start+(limit*7//10)*step
    target_start = end-21*step
    observed = {t: inputs.at(t, at) for t in range(start, end, step)}
    target = _pattern([observed[t] for t in range(target_start, end, step)])
    examples, warnings = [], []
    skipped = 0
    if target:
        next_entry = start
        for entry in range(start+22*step, target_start-4*step+1, step):
            exit_at = entry+4*step
            if entry < next_entry or entry < split < exit_at:
                continue
            window = [inputs.at(t, entry) for t in range(entry-22*step, entry-step, step)]
            shape = _pattern(window)
            path = [observed[t] for t in range(entry, exit_at, step)]
            if shape is None or observed[entry-step] is None or None in path:
                skipped += 1
                continue
            if shape != target:
                continue
            price = path[0].open
            examples.append(dict(signalEnd=entry-step, entry=entry, end=exit_at,
                                 movePct=lens._change(path[-1].close, price),
                                 highPct=lens._change(max(b.high for b in path), price),
                                 lowPct=lens._change(min(b.low for b in path), price)))
            next_entry = exit_at
    else:
        warnings.append('最近 21 根已收盘的 15m K 线缺少有效接收凭据，不能构建参照形态。')
    earlier = _distribution([r for r in examples if r['entry'] < split])
    recent = _distribution([r for r in examples if r['entry'] >= split])
    if min(earlier['count'], recent['count']) < 5:
        warnings.append('分段不足 5 个样本，已隐藏对应分布。')
    if skipped:
        warnings.append('部分窗口缺少连续收盘或入场前接收凭据，已排除。')
    return dict(symbol=symbol, asOf=at, mode='asof', frame='15m', horizon='1h', start=start, end=end,
                split=split, targetStart=target_start, pattern=target, earlier=earlier, recent=recent,
                skipped=skipped, examples=examples[-10:], warnings=warnings,
                method='形态收盘后再等一根入场；后续 1 小时收益互不重叠，未扣成本，不等于策略胜率。')


def _derivatives(db, root, symbol, hours, instant):
    data = research.query(db, root, symbol, 'derivatives', hours, instant)
    ratios = research.query(db, root, symbol, 'ratios', hours, instant)
    data['ratios'] = ratios['points']
    data['warnings'].extend('多空比：'+w for w in ratios['warnings'])
    end = frame_start('5m', instant)
    start = end-hours*WIDTH['1h']
    # Binance taker timestamps denote the *start*, unlike the OI observation.
    taker = []
    for t, item in research._series(db, symbol, 'takerlongshortRatio', start, end-STEP):
        ratio = research._number(item.get('buySellRatio'))
        if not t % STEP and item.get('timestamp') == t and ratio is not None:
            taker.append(dict(t=t+STEP, ratio=ratio, buy=research._number(item.get('buyVol')),
                              sell=research._number(item.get('sellVol'))))
    if len(taker) < (end-start)//STEP:
        data['warnings'].append('主动买卖比缺失或尚未发布。')
    return dict(**data, asOf=instant, taker=taker)


def _microstructure(db, root, symbol, view, hours, instant):
    quality = _quality(db, symbol, instant, hours)
    if view == 'depth':
        result = research.query(db, root, symbol, view, hours, instant)
    else:
        end = frame_start('5m', instant)
        start = end-hours*WIDTH['1h']
        flow = research.query(db, root, symbol, 'flow', hours, instant)
        basis = research.query(db, root, symbol, 'basis', hours, instant)
        result = dict(symbol=symbol, hours=hours, start=start, end=end, flow=flow['points'], basis=basis['points'],
                      tape=tape.query(db, root, {'symbol': symbol}, instant),
                      warehouse=sorted(warehouse.features(db, symbol, start, end, STEP).values(), key=lambda x: x['t']),
                      warnings=flow['warnings']+basis['warnings']+[
                          '逐笔为近期抽样；强平为已观察的快照，非全市场总额。研究仓按 5 分钟开盘标时。'])
    result['warnings'].extend(quality['warnings'])
    return dict(**result, asOf=instant, quality=quality)


def query(db, root, view, args, now):
    """Only allow the current watch pool and named, read-only JSON views."""
    if db is None:
        raise ValueError('行情数据库尚未就绪。')
    if (not isinstance(view, str) or view not in VIEWS or not isinstance(args, dict) or set(args)-VIEWS[view]
            or not all(isinstance(v, str) and 0 < len(v) <= (512 if k == 'symbols' else 64) for k, v in args.items())):
        raise ValueError('无效的研究查询或参数。')
    pool = storage.watchlist(db, now)
    symbol = args.get('symbol', '')
    symbols = args['symbols'].split(',') if 'symbols' in args else [symbol]
    if view != 'market' and (('symbol' in args and 'symbols' in args) or not all(
            storage.SYMBOL.fullmatch(s) and s in pool for s in symbols)):
        raise ValueError('请选择当前关注池中的合约。')
    instant, warnings = _clock(db, now)
    if 'at' in args and (not re.fullmatch('[1-9][0-9]{12}', args['at']) or not 1_483_228_800_000 <= int(args['at']) <= instant):
        raise ValueError('截止时间应为 2017 年至当前的 UTC 毫秒。')
    at = int(args['at']) if 'at' in args else instant
    hours = args.get('hours', '24' if view == 'quality' else '1')
    if hours not in ('1', '4', '12', '24'):
        raise ValueError('查询窗口必须为 1、4、12 或 24 小时。')
    hours = int(hours)
    if view == 'snapshot':
        if storage.public.BTC not in pool:
            warnings.append('完整分析需要 BTCUSDT 作为基准，请先在前端将它加入关注池。')
        return _snapshot(db, symbol, now, instant, warnings)
    if view == 'market':
        result = _market(db, pool, instant)
    elif view == 'quality':
        result = _quality(db, symbol, instant, hours)
        result['diagnostics'] = diagnostics.report(db, now, symbol, 24)
    elif view == 'candles':
        result = _candles(db, symbol, args, at)
    elif view == 'history':
        result = _history(db, symbol, at)
    elif view == 'features':
        options = dict(args, symbols=','.join(symbols), mode='asof')
        options.pop('symbol', None)
        result = factors.query(db, options, instant)
    elif view == 'backtest':
        result = lab.query(db, dict(args, mode='asof', funding='observed'), instant)
    elif view == 'derivatives':
        result = _derivatives(db, root, symbol, hours, instant)
    else:
        result = _microstructure(db, root, symbol, view, hours, instant)
    result.setdefault('warnings', []).extend(warnings)
    return result
