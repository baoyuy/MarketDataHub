"""Bounded point-in-time research panels shared by the studio and portfolio.

Signals are keyed by decision time, not by label time. An entry at e uses
observations up to e-step, with receipts strictly before e in asof mode.
Forward returns are attached separately and never enter the signal builder.
"""

import csv
import hashlib
import io
import json
import math
import re
from bisect import bisect_left
from decimal import Decimal, localcontext
from statistics import fmean

import lab
import lab_factors as aux
import lab_risk
import releases
from history import _release
from lab_inputs import load_bars
from storage import MINUTE, SYMBOL


METHOD = 'mdh-factors/2.0.0'
HORIZONS = (1,3,6,12,24)
BTC, ETH = 'BTCUSDT', 'ETHUSDT'
FIELDS = {'symbols','frame','days','at','mode','oos','horizon','factor','format','snapshot'}
# Keep the twelve core factors first for the correlation map. The stable key,
# not the translated display name, is also used by portfolio rules and CSV.
CATALOG = [dict(key=k, name=name, group=group, unit=unit, description=description)
           for k,name,group,unit,description in (
    ('momentum','6 根动量','价量','ratio','最近六个连续收盘收益的累计涨跌幅'),
    ('flow','主动净买占比','资金流','ratio','信号柱主动买卖差额 / 成交额'),
    ('oi','持仓变化率','合约','ratio','收盘前末个 5 分钟格相对上根同位置的持仓变化'),
    ('book','盘口失衡','微观结构','ratio','末桶买卖金额差 / 双侧前十档金额之和'),
    ('basis','期现基差','合约','ratio','合约收盘 / 同时点现货收盘 − 1'),
    ('large','大单净额占比','资金流','ratio','至少 10 万 USDT 的聚合成交净额 / 全部标准化成交额'),
    ('cvd','6 根 CVD','资金流','usd','近六根 K 线的累计主动买卖差额'),
    ('relative','相对 BTC 收益','市场','ratio','六根累计涨跌幅减去 BTC 同窗涨跌幅'),
    ('acceleration','持仓加速度','合约','ratio','本根与上根持仓变化率之差'),
    ('vol','实现波动率','波动','ratio','近六个收盘收益的总体标准差，不年化'),
    ('crowding','多头拥挤度','合约','number','全市场账户、大户账户及大户持仓多空比的平均对数'),
    ('efficiency','趋势效率','形态','ratio','六根净价差 / 各根绝对价差之和，保留方向'),
    ('location','收盘位置','价量','ratio','收盘价在本根高低区间的位置，从 −1 到 1'),
    ('volume','带方向量比','价量','number','本根成交额 / 前六根均额，方向由开收盘决定'),
    ('largeNet','大单净流入','资金流','usd','标准化聚合大单主动买入额减卖出额'),
    ('largeShare','大单参与度','资金流','ratio','标准化聚合大单双侧成交额占比'),
    ('flowDelta','净流变化','资金流','usd','相邻两根 K 线主动买卖净额之差'),
    ('divergence','量价背离','资金流','number','六根价格下跌、CVD 为正记 +1，反向记 −1，否则 0'),
    ('oiDivergence','价仓背离','合约','number','本根收盘相对上根下跌、持仓上升记 +1，反向记 −1，否则 0'),
    ('oiZ','持仓异动','合约','number','持仓相对前六个同位置观测的标准分数'),
    ('global','全市场账户比偏离','合约','ratio','全市场多空账户比减 1'),
    ('leaders','大户账户比偏离','合约','ratio','大户多空账户比减 1'),
    ('positions','大户持仓比偏离','合约','ratio','大户多空持仓比减 1'),
    ('funding','结算费率偏离','合约','ratio','仅结算所在柱，最后一次费率减前次费率'),
    ('fundingZ','资金费极值','合约','number','本根实际结算费率相对前六次结算的标准分数'),
    ('liquidations','强平净额','合约','usd','已观测空头强平额减多头强平额，不是全市场总量'),
    ('density','强平密度','合约','number','观察到的强平快照条数 / 周期分钟数，无快照留空'),
    ('wall','挂单墙变化','微观结构','usd','买墙减卖墙相对上个末桶的变化，各墙取前十档最大单档金额'),
    ('concentration','盘口集中度','微观结构','ratio','双侧最大挂单金额之和 / 前十档总额'),
    ('spread','买卖价差','微观结构','bps','买一卖一差价 / 中间价，以基点表示'),
    ('pressure','深度压力变化','微观结构','ratio','本根归档末桶失衡减去前一根末桶失衡'),
    ('volRank','波动历史分位','波动','ratio','六根波动率在本段前 24 个可比连续窗口的中秩分位'),
    ('rangeZ','振幅异常','波动','number','本根高低差 / 开盘价，相对前六根振幅的标准分数'),
    ('btcCorr','BTC 相关','市场','number','与 BTC 最近六个连续收盘收益的相关性，自身不计算'),
    ('ethCorr','ETH 相关','市场','number','与 ETH 最近六个连续收盘收益的相关性，自身不计算'),
    ('relativeEth','相对 ETH 收益','市场','ratio','六根累计涨跌幅减去 ETH 同窗涨跌幅'),
    ('breadth','币池宽度','市场','ratio','所选币池内收涨占比，至少两个币且全池同窗可见'),
    ('breakout','突破失败','形态','number','上破前六根高点后收回记 −1，下破低点后收回记 +1，双向不判'),
)]
KEYS = tuple(row['key'] for row in CATALOG)


def _options(args, now):
    if (not isinstance(args,dict) or set(args)-FIELDS or
            not all(isinstance(v,str) and 0 < len(v) <= (512 if k=='symbols' else 64) for k,v in args.items())):
        raise ValueError('研究参数无效。')
    symbols = args.get('symbols','').split(',')
    if not 1 <= len(symbols) <= 8 or len(set(symbols)) != len(symbols) or not all(map(SYMBOL.fullmatch,symbols)):
        raise ValueError('请选择 1–8 个不同的 USDT 合约。')
    at = args.get('at',str(now))
    if not re.fullmatch('[0-9]{13}',at) or not 1_483_228_800_000 <= int(at) <= now:
        raise ValueError('历史截止点须在 2017 年至当前时间之间。')
    factor, horizon = args.get('factor','momentum'), args.get('horizon','3')
    if (factor not in KEYS or horizon not in map(str,HORIZONS) or args.get('mode','asof') not in ('asof','aligned')
            or args.get('format','json') not in ('json','csv')):
        raise ValueError('请检查因子、前瞻周期和信号口径。')
    base = lab._options(dict(symbol=symbols[0], days=args.get('days','7'), frame=args.get('frame','15m'),
                             oos=args.get('oos','30'), mode=args.get('mode','asof')),int(at))
    if len(symbols)*base['expected'] > 24000:
        raise ValueError('总时间格超过 24,000，请缩短天数、减少币种或增大周期。')
    return dict(symbols=symbols,horizon=int(horizon),factor=factor,asOf=int(at),
                **{k:base[k] for k in ('start','end','step','frame','split','oos','mode','funding')})


def _corr(xs, ys):
    if len(xs) < 6 or min(xs)==max(xs) or min(ys)==max(ys):
        return None
    mx, my = fmean(xs), fmean(ys)
    a, b = [x-mx for x in xs], [y-my for y in ys]
    sx, sy = math.hypot(*a), math.hypot(*b)
    if not sx or not sy:
        return None
    return max(-1.,min(1.,math.fsum((x/sx)*(y/sy) for x,y in zip(a,b))))


def _z(values):
    if None in values or min(values[:-1]) == max(values[:-1]):
        return None
    mean = fmean(values[:-1])
    sigma = math.hypot(*(x-mean for x in values[:-1]))/math.sqrt(len(values)-1)
    return (values[-1]-mean)/sigma if sigma else None


def _returns(window):
    return [(b.close-a.close)/a.close for a,b in zip(window,window[1:])]


def _net(bar):
    return bar.flow*bar.quote if bar.flow is not None and bar.quote is not None else None


def _diverge(a, b):
    if a is None or b is None:
        return None
    return 1 if a < 0 < b else -1 if b < 0 < a else 0


def _spread(a, b, c, d):
    """a/b minus c/d. Recheck near ties before assigning a direction vote."""
    value = (a-b)/b-(c-d)/d
    if abs(value) > max(a/b,c/d,1.)*1e-14:
        return value
    with localcontext() as context:
        context.prec = 40
        a,b,c,d = (Decimal(str(v)) for v in (a,b,c,d))
        return float((a*d-c*b)/(b*d))


def _signal(window, entry, segment, ctx, symbol, candles, full):
    bar, prev = window[-1], window[-2]
    step = ctx.step
    end = bar.t+step
    momentum, location, flow, volume = lab._features(window)
    extra = ctx.values(window, entry, segment)
    values = dict(zip(('oi','cvd','funding','global','leaders','positions','basis','book','liquidations',
                       'btcCorr','vol'), (extra[k] for k in aux.NAMES)))
    values.update(momentum=momentum,location=location,flow=flow,volume=volume)
    high, low = max(b.high for b in window[:-1]), min(b.low for b in window[:-1])
    up, down = bar.high > high and bar.close <= high, bar.low < low and bar.close >= low
    values['breakout'] = None if up and down else int(down)-int(up)
    oi = [ctx._get(aux.OI, b.t+step-aux.FIVE, entry) for b in window]
    if values['oi'] is not None and oi[-3]:
        values['acceleration'] = _spread(oi[-1],oi[-2],oi[-2],oi[-3])
    trade = ctx.recorded(bar.t,'trade',entry)
    # A late conflict flag is a data-quality annotation, not a signal known
    # when the canonical print arrived. Keep the same first projected value.
    if trade and trade['tradeMinutes']==step//MINUTE and trade['buys']+trade['sells'] > 0:
        total = trade['buys']+trade['sells']
        difference = trade['largeBuys']-trade['largeSells']
        values['largeNet'] = 0. if abs(difference) <= (trade['largeBuys']+trade['largeSells'])*1e-15 else difference
        values['large'] = values['largeNet']/total
        values['largeShare'] = (trade['largeBuys']+trade['largeSells'])/total
    for other, key in ((BTC,'relative'),(ETH,'relativeEth')):
        if symbol == other or other not in candles:
            continue
        comparison = [candles[other].at(b.t,entry) for b in window]
        if None not in comparison:
            values[key] = _spread(bar.close,window[0].close,comparison[-1].close,comparison[0].close)
            if other == ETH:
                values['ethCorr'] = _corr(_returns(window),_returns(comparison))
    if not full:
        return values
    values['oiZ'] = _z(oi)
    values['oiDivergence'] = _diverge(bar.close-prev.close,values['oi'])
    values['divergence'] = _diverge(momentum,values['cvd'])
    values['rangeZ'] = _z([(b.high-b.low)/b.open for b in window])
    path = math.fsum(abs(b.close-a.close) for a,b in zip(window,window[1:]))
    if path:
        values['efficiency'] = (bar.close-window[0].close)/path
    if _net(bar) is not None and _net(prev) is not None:
        values['flowDelta'] = _net(bar)-_net(prev)
    ratios = [values[k] for k in ('global','leaders','positions')]
    if all(x is not None and x > -1 for x in ratios):
        values['crowding'] = fmean(math.log1p(x) for x in ratios)
    index = bisect_left(ctx.settlements,end)
    if values['funding'] is not None and index>=7 and ctx.settlements[index-7]>=segment:
        values['fundingZ'] = _z([ctx._get(aux.FUNDING,t,entry) for t in ctx.settlements[index-7:index]])
    force = ctx.recorded(bar.t,'force',entry)
    if force:
        values['density'] = force['snapshots']/(step//MINUTE)
    depth, prior = [ctx.recorded(b.t,'depth',entry) for b in (bar,prev)]
    if depth and depth['depthReceived'] >= end-ctx.bucket-5000:
        values.update(concentration=depth['concentration'],spread=depth['spreadBps'])
        if prior and prior['depthReceived'] >= end-step-ctx.bucket-5000:
            values['pressure'] = depth['imbalance']-prior['imbalance']
            values['wall'] = (depth['bidWall']-depth['askWall'])-(prior['bidWall']-prior['askWall'])
    return values


def _project(config, symbol, candles, ctx, funding):
    source, step = candles[symbol], config['step']
    signals, observations = {}, {}
    full = 'factor' in config
    # Never bridge a train/test boundary or a hole. Volatility ranks compare
    # with the actual prior signals, not a future end-of-period distribution.
    segment = config['start']
    for t in range(config['start'],config['end']-step,step):
        if t == config['split']:
            segment = t
        if t not in source.current:
            segment = t+step
            continue
        entry = t+2*step
        # The intervening bar is *latency*, not a feature. Its receipt often
        # postdates entry. A future repair of it must never enable this signal.
        if t-segment < 6*step or t < config['split'] <= entry:
            continue
        window = [source.at(x, entry) for x in range(t-6*step,t+step,step)]
        if None in window:
            continue
        raw = _signal(window,entry,segment,ctx,symbol,candles,full)
        if full:
            observations[entry] = window[-1]
            if t-segment>=30*step:
                previous = [signals.get(entry-k*step,{}).get('vol') for k in range(1,25)]
                if None not in previous:
                    raw['volRank'] = fmean((v<raw['vol'])+.5*(v==raw['vol']) for v in previous)
        signals[entry] = {key:raw.get(key) for key in KEYS} if full else raw
    return dict(bars=source.current,signals=signals,observations=observations,funding=funding,
                conflicts=sum(row['conflicts'] or 0 for row in ctx.archive.values()))


def load(db, config, digest):
    """Collect one bounded WAL snapshot. Signals are computed from memory."""
    symbols = config['symbols']
    full = 'factor' in config
    refs = (BTC,ETH) if full else (BTC,)
    candles = {s:load_bars(db,config,s,config['frame'],digest) for s in dict.fromkeys([*symbols,*refs])}
    inputs = {}
    remaining = aux.MAX_REVISIONS
    for symbol in symbols:
        args = dict(config,symbol=symbol)
        ctx = aux.load(db,args,digest,benchmark=candles[BTC],revision_budget=remaining)
        remaining = ctx.remaining
        inputs[symbol] = ctx,lab_risk.load(db,args,digest)
    if db is not None:
        _release(db)
    panel = {s:_project(config,s,candles,*inputs[s]) for s in symbols}
    if full and len(symbols)>1:
        common = set.intersection(*(set(book['signals']) for book in panel.values()))
        for t in common:
            observed = [book['observations'][t] for book in panel.values()]
            breadth = sum(b.close>b.open for b in observed)/len(observed)
            for book in panel.values():
                book['signals'][t]['breadth'] = breadth
    return panel


def _ranks(values):
    order = sorted(range(len(values)),key=values.__getitem__)
    ranks = [0.]*len(order)
    first = 0
    while first < len(order):
        last = first+1
        while last < len(order) and values[order[last]] == values[order[first]]:
            last += 1
        for i in order[first:last]:
            ranks[i] = (first+last-1)/2
        first = last
    return ranks


def _labels(book, start, end, step, horizon):
    """Overlapping gross returns. Missing bars invalidate the entire horizon."""
    bars = book['bars']
    first = start+8*step
    labels = {}
    valid = 0
    for t in range(end-step,first-step,-step):
        valid = valid+1 if t in bars else 0
        if valid >= horizon and t in book['signals']:
            op = bars[t].open
            labels[t] = (bars[t+(horizon-1)*step].close-op)/op
    return max(0,(end-first)//step-horizon+1), labels


def _metric(book, key, labels, groups=False):
    expected, outcomes = labels
    x, y = [], []
    for t,move in outcomes.items():
        value = book['signals'][t][key]
        if value is not None:
            x.append(value)
            y.append(move)
    n = len(x)
    ranks = _ranks(x)
    metric = dict(n=n,expected=expected,coveragePct=100*n/expected if expected else None,
                  ic=_corr(x,y),rankIc=_corr(ranks,_ranks(y)),meanPct=100*fmean(y) if n else None)
    if not groups:
        return metric
    buckets = [[] for _ in range(5)]
    for rank,move in zip(ranks,y):
        buckets[int((rank+.5)*5/n)].append(move)
    return metric,[dict(group=i+1,n=len(b),meanPct=100*fmean(b) if b else None) for i,b in enumerate(buckets)]


def _map(book, split, end):
    keys = KEYS[:12]
    sample = [s for t,s in book['signals'].items() if split <= t < end]
    grid = [[None]*len(keys) for _ in keys]
    counts = [[0]*len(keys) for _ in keys]
    for i,a in enumerate(keys):
        for j,b in enumerate(keys[:i+1]):
            pairs = [(s[a],s[b]) for s in sample if s[a] is not None and s[b] is not None]
            counts[i][j] = counts[j][i] = len(pairs)
            if pairs:
                grid[i][j] = grid[j][i] = _corr(*zip(*pairs))
    return dict(keys=keys,values=grid,counts=counts)


def _matrix(symbol, book, c, train, test):
    t = c['end']
    values = book['signals'].get(t,dict.fromkeys(KEYS))
    bar = book['observations'].get(t)
    change = 100*(bar.close-bar.open)/bar.open if bar else None
    net = _net(bar) if bar else None
    flags = []
    if net is not None and net>0 and (values['flowDelta'] or 0)>0:
        flags.append('净流入增强')
    if values['oiDivergence']:
        flags.append('价仓背离')
    if values['divergence']:
        flags.append('量价背离')
    if values['btcCorr'] is not None and abs(values['btcCorr']) < .2:
        flags.append('BTC 脱钩')
    if not bar:
        flags.append('缺同窗信号')
    if min(test['n'],train['n']) < 30:
        flags.append('样本不足')
    efficiency = values['efficiency']
    regime = ('未知' if efficiency is None else '上行趋势' if efficiency>=.6 else
              '下行趋势' if efficiency<=-.6 else '震荡')
    return dict(symbol=symbol,t=t-2*c['step'],values=values,changePct=change,netFlow=net,
                turnover=bar.quote if bar else None,regime=regime,flags=flags,train=train,test=test)


def _csv(panel, config, labels, snapshot):
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow(['symbol','frame','mode','sample','signal_ms','entry_ms','forward_bars','forward_pct',*KEYS,'snapshot'])
    count = 0
    for symbol,book in panel.items():
        for t,row in book['signals'].items():
            train = t < config['split']
            outcome = labels[symbol][int(not train)][1].get(t)
            writer.writerow([symbol,config['frame'],config['mode'],'train' if train else 'test',t-2*config['step'],t,
                            config['horizon'],100*outcome if outcome is not None else None,
                            *(row[k] for k in KEYS),snapshot])
            count += 1
    if not count:
        raise ValueError('暂无可以导出的研究样本。')
    name = f"{config['symbols'][0]}-factors-{snapshot[:12]}.csv"
    return name,'text/csv; charset=utf-8',buf.getvalue().encode('utf-8-sig')


def query(db, args, now):
    metadata = dict(catalog=CATALOG,horizons=list(HORIZONS),method=METHOD)
    if not args:
        return metadata
    c = _options(args,now)
    if db is None:
        raise ValueError('行情数据库尚未就绪。')
    digest = hashlib.sha256(json.dumps([METHOD,releases.current(),c],sort_keys=True).encode())
    status = aux.warehouse.status(db,now)
    try:
        panel = load(db,c,digest)
    finally:
        _release(db)
    symbols, key, horizon = c['symbols'], c['factor'], c['horizon']
    start, split, end, step = (c[k] for k in ('start','split','end','step'))
    labels = {s:(_labels(book,start,split,step,horizon),_labels(book,split,end,step,horizon))
              for s,book in panel.items()}
    fingerprint = digest.hexdigest()
    if args.get('format') == 'csv':
        if args.get('snapshot') != fingerprint:
            raise ValueError('输入已变化，请重新计算后下载。')
        return _csv(panel,c,labels,fingerprint)
    first = panel[symbols[0]]
    train, test = labels[symbols[0]]
    outcomes = {h:_labels(first,split,end,step,h) for h in HORIZONS if h != horizon}
    stats = []
    for k in KEYS:
        metric, groups = _metric(first,k,test,True)
        decay = [dict(horizon=h,**(metric if h==horizon else _metric(first,k,outcomes[h]))) for h in HORIZONS]
        stats.append(dict(key=k,train=_metric(first,k,train),test=metric,groups=groups,decay=decay))
    matrix = [_matrix(s,book,c,*(_metric(book,key,part) for part in labels[s])) for s,book in panel.items()]
    changes = [row['changePct'] for row in matrix if row['changePct'] is not None]
    breadth = dict(up=sum(x>0 for x in changes),down=sum(x<0 for x in changes),flat=changes.count(0),
                   valid=len(changes),total=len(symbols))
    warnings = []
    if not first['signals']:
        warnings.append('首币缺少完整连续信号；请检查周期、接收凭证和样本分界。')
    if c['mode']=='aligned':
        warnings.append('修订对照使用查询时的最新修订，并非当时已知。')
    if status['state'] != 'idle' or status['invalid']:
        warnings.append('归档回建未完成或有无效原文，部分盘口、强平和成交观测可能缺失。')
    if any(book['conflicts'] for book in panel.values()):
        warnings.append('区间内有成交来源冲突；按首个入仓值计算，不用事后冲突筛样。')
    if any('样本不足' in row['flags'] for row in matrix):
        warnings.append('所选因子有币种不足 30 对观测，相关性可能不稳定。')
    return dict(**metadata,**c,stats=stats,correlations=_map(first,split,end),matrix=matrix,
                breadth=breadth,warnings=warnings,fingerprint=fingerprint)
