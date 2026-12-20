"""Clock-aligned, bounded portfolio experiments; never connects to an exchange."""

import hashlib
import json
import math
import re
import zlib
from decimal import Decimal

import lab
import releases
from history import _release
from storage import DAY, SYMBOL, encode


METHOD = 'mdh-portfolio/2.0.0'
FACTORS = ('momentum', 'flow', 'oi', 'book', 'basis', 'large', 'cvd', 'relative', 'breakout', 'acceleration')
BASE = {'frame', 'days', 'start', 'end', 'hold', 'mode', 'oos', 'funding', 'fee', 'slippage'}
FIELDS = BASE | {'symbols', 'weights', 'factors', 'threshold', 'risk', 'exposure', 'stop', 'take', 'trail'}
WARMUP = 8  # seven closed signal candles, one full candle of decision latency
LIMIT = 64
MAX_BYTES = 2*1024*1024
MAX_RAW = 16*1024*1024


def initialize(db):
    with db:
        db.execute('''CREATE TABLE IF NOT EXISTS portfolio_experiments(
            id INTEGER PRIMARY KEY, saved_ms INTEGER NOT NULL, snapshot_key TEXT NOT NULL UNIQUE,
            fingerprint TEXT NOT NULL, symbols TEXT NOT NULL, frame TEXT NOT NULL, mode TEXT NOT NULL,
            test_net REAL, result BLOB NOT NULL)''')


def _decimal(text, low=0, high=100):
    if not re.fullmatch('[0-9]{1,3}(?:[.][0-9]{1,2})?', text) or not low <= float(text) <= high:
        raise ValueError(f'百分比或权重应在 {low}–{high} 之间，最多两位小数。')
    return float(text)


def _options(args, now):
    if (not isinstance(args, dict) or set(args)-FIELDS or
            not all(isinstance(v, str) and 0 < len(v) <= 512 for v in args.values())):
        raise ValueError('组合参数无效。')
    symbols = args.get('symbols','').split(',')
    if (not 1 <= len(symbols) <= 8 or len(set(symbols)) != len(symbols) or
            not all(SYMBOL.fullmatch(s) for s in symbols)):
        raise ValueError('请选择 1–8 个不重复的 USDT 永续合约。')
    weights = [_decimal(x, .01) for x in args['weights'].split(',')] if 'weights' in args else [1.]*len(symbols)
    if len(weights) != len(symbols):
        raise ValueError('请为每个合约指定一个正权重。')
    total = math.fsum(weights)
    coefficients = {}
    for pair in args.get('factors','momentum:1').split(','):
        name, _, weight = pair.partition(':')
        if name not in FACTORS or name in coefficients or not re.fullmatch('-?[1-9][0-9]?', weight):
            raise ValueError('请选择不重复的因子，方向权重为非零整数（−99 至 99）。')
        coefficients[name] = int(weight)
    options = dict(symbol=symbols[0], frame='5m', hold='6', mode='asof')
    options.update({k:v for k,v in args.items() if k in BASE})
    cfg = lab._options(options, now)
    if cfg['mode'] not in ('asof','aligned'):
        raise ValueError('组合仅支持当时已知或同延迟的修订对照。')
    if cfg['expected']*len(symbols) > 24000:
        raise ValueError('组合最多 24,000 个时间格，请缩短区间、减少合约或加大周期。')
    del cfg['symbol'], cfg['strategy']
    cfg.update(symbols=symbols, weights=[x/total for x in weights], factors=coefficients,
               threshold=_decimal(args.get('threshold','50'), .01),
               risk=_decimal(args.get('risk','1'), .01), exposure=_decimal(args.get('exposure','100'), .01),
               stop=_decimal(args.get('stop','2'), .01, 80), take=_decimal(args.get('take','4'), 0, 99),
               trail=_decimal(args.get('trail','1'), 0, 99))
    return cfg


def _score(signal, factors):
    # Combine direction votes, not incomparable regression magnitudes or full-period ranks.
    score = 0
    for name, weight in factors.items():
        value = signal.get(name)
        if value is None or not math.isfinite(value):
            return None
        score += weight*((value > 0)-(value < 0))
    return 100*score/sum(abs(w) for w in factors.values())


def _fill(bars, step, side, stop, take, trail):
    """Protective fill, reason, upper bound on timestamp, ambiguity, intrabar flag."""
    # Compute thresholds from decimal prices. In binary floating point a
    # 10% limit on 100 becomes 110.00000000000001 and misses an exact touch.
    first = Decimal(str(bars[0].open))
    guard = float(first*(1-side*Decimal(str(stop))/100))
    target = float(first*(1+side*Decimal(str(take))/100)) if take else None
    multiplier = 1-side*Decimal(str(trail))/100 if trail else None
    reason = 'stop'
    for bar in bars:
        # A gap trades at its open for an adverse stop. A favourable limit
        # gap gives no unearned improvement over the submitted limit.
        if side*(bar.open-guard) <= 0:
            return bar.open, reason, bar.t, False, False
        if target is not None and side*(bar.open-target) >= 0:
            return target, 'take', bar.t, False, False
        adverse, best = (bar.low,bar.high) if side == 1 else (bar.high,bar.low)
        hit = target is not None and side*(best-target) >= 0
        if side*(adverse-guard) <= 0:
            return guard, reason, bar.t+step-1, hit, True
        if hit:
            return target, 'take', bar.t+step-1, False, True
        # Only a *finished* candle can ratchet the next candle's stop.
        if trail:
            next_guard = float(Decimal(str(best))*multiplier)
            if side*(next_guard-guard) > 0:
                guard, reason = next_guard, 'trail'
    return bars[-1].close, 'expiry', bars[-1].t+step-1, False, False


def _funding(funding, start, end, entry, side, step, intrabar):
    details = funding.cost(start, end, entry)
    cost = side*details['longCost']
    uncertain = False
    if intrabar:
        # The trigger could occur before or after settlement. Retain adverse
        # charges and discard favourable credits strictly inside that candle.
        for t, amount in details['_payments']:
            if t > end-step+1:
                uncertain = True
                cost -= min(0, side*amount)
    return cost, details['state'], uncertain


def _position(c, bars, funding, score, allocation, cost):
    side = 1 if score > 0 else -1
    start, entry = bars[0].t, bars[0].open
    exit_price, reason, end, both, intrabar = _fill(bars,c['step'],side,c['stop'],c['take'],c['trail'])
    financing, state, uncertain = _funding(funding,start,end,entry,side,c['step'],intrabar)
    gross = side*(exit_price-entry)/entry
    fees = cost*(1+exit_price/entry)
    net = gross-fees-financing
    return dict(entryMs=start, exitMs=end, side='long' if side == 1 else 'short', score=score,
                weightPct=100*allocation, entry=entry, exit=exit_price, reason=reason, ambiguous=both,
                intrabar=intrabar, grossPct=100*gross, feesPct=100*fees, fundingState=state,
                fundingPct=100*financing if state in ('observed','partial') else None,
                uncertainFunding=uncertain, netPct=100*net, contributionPct=100*allocation*net)


def _compound(equity, change):
    value = equity*max(0, 1+change)
    if not math.isfinite(change) or not math.isfinite(value) or value > 1e270:
        raise ValueError('模拟超出数值范围，请检查行情或缩短区间。')
    return value


def _sample(panel, c, start, end, detail=False):
    step, hold = c['step'], c['hold']
    cost = (c['fee']+c['slippage'])/10000
    exposure = min(c['exposure']/100, c['risk']/c['stop'])
    assets = list(zip(c['symbols'],c['weights']))
    total = complete = count = wins = ambiguous = unavailable = neutral = 0
    funding_gaps = baseline_gaps = uncertain = active = 0
    net = peak = benchmark = 1.
    drawdown = invested = 0.
    trades = []
    curve = [dict(t=start, netPct=0, benchmarkPct=0, drawdownPct=0)]
    # Anchored to the wall-clock lattice. Missing evidence never advances or
    # delays a decision, reallocates unused weights or cherry-picks survivors.
    for t in range(start+WARMUP*step, end-hold*step+1, hold*step):
        total += 1
        held = {s:[panel[s]['bars'].get(t+i*step) for i in range(hold)] for s,_ in assets}
        if any(None in group for group in held.values()):
            continue
        complete += 1
        exit_ms = t+hold*step-1
        change = base = used = 0.
        for symbol, weight in assets:
            book, bars, allocation = panel[symbol], held[symbol], exposure*weight
            entry, close = bars[0].open, bars[-1].close
            payment = book['funding'].cost(t,exit_ms,entry)
            baseline_gaps += payment['state'] in ('partial','unknown')
            base += allocation*((close-entry)/entry-cost*(1+close/entry)-payment['longCost'])
            if net == 0:
                continue
            score = _score(book['signals'].get(t,{}),c['factors'])
            if score is None:
                unavailable += 1
                continue
            if abs(score) < c['threshold']:
                neutral += 1
                continue
            trade = _position(c,bars,book['funding'],score,allocation,cost)
            change += trade['contributionPct']/100
            used += allocation
            count += 1
            wins += trade['netPct'] > 0
            ambiguous += trade['ambiguous']
            funding_gaps += trade['fundingState'] in ('partial','unknown')
            uncertain += trade['uncertainFunding']
            if detail:
                trades.append(dict(symbol=symbol,**trade))
        active += used > 0
        invested += used
        net = _compound(net,change)
        benchmark = _compound(benchmark,base)
        peak = max(peak,net)
        decline = 100*(peak-net)/peak
        drawdown = max(drawdown,decline)
        if detail:
            curve.append(dict(t=exit_ms, netPct=100*(net-1), benchmarkPct=100*(benchmark-1), drawdownPct=decline))
    result = dict(start=start,end=end,windows=total,complete=complete,missing=total-complete,active=active,
                  count=count,unavailable=unavailable,neutral=neutral,ambiguous=ambiguous,
                  fundingGaps=funding_gaps,benchmarkFundingGaps=baseline_gaps,uncertainFunding=uncertain,
                  stopped=net == 0,netPct=100*(net-1) if count else None,drawdownPct=drawdown if count else None,
                  winPct=100*wins/count if count else None,benchmarkPct=100*(benchmark-1) if complete else None,
                  exposurePct=100*exposure,averagePct=100*invested/complete if complete else None)
    if detail:
        result.update(equity=lab._curve(curve) if count else [], trades=trades)
    return result


def _load(db, config, digest):
    import factors
    return factors.load(db, config, digest)


def _simulate(db, args, now):
    config = _options(args,now)
    build = releases.current()
    digest = hashlib.sha256(json.dumps([METHOD,build,config],sort_keys=True).encode())
    try:
        panel = _load(db, config, digest)
    finally:
        if db is not None:
            _release(db)
    start, split, end, step = (config[k] for k in ('start','split','end','step'))
    train = _sample(panel,config,start,split,True)
    test = _sample(panel,config,split,end,True)
    # Fixed coefficients: no training, no selection of the best variant.
    # Each out-of-sample fold starts independently in cash with fresh warmup.
    folds = []
    length = (end-split)//step
    n = min(3, length//(WARMUP+config['hold']))
    for i in range(n):
        a, b = (split+(k*length//n)*step for k in (i,i+1))
        folds.append(_sample(panel,config,a,b))
    settings = [dict(fee=2*config['fee'], slippage=2*config['slippage']),
                dict(stop=config['stop']*.75),dict(stop=config['stop']*1.25)]
    sensitivity = [dict(settings=change,**_sample(panel,dict(config,**change),split,end)) for change in settings]
    conflicts = {symbol:panel[symbol].get('conflicts',0) for symbol in config['symbols']}
    result = dict(**config, train=train, test=test, walkForward=folds, sensitivity=sensitivity,
                  conflicts=conflicts, method=METHOD, build=build)
    digest.update(json.dumps(result,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    return dict(result,args=dict(args),asOf=now,fingerprint=digest.hexdigest())


def _read(db, args):
    if args and (set(args) != {'id'} or not isinstance(args['id'],str) or not re.fullmatch('[1-9][0-9]{0,9}',args['id'])):
        raise ValueError('组合实验编号无效。')
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='portfolio_experiments'").fetchone():
        if args:
            raise ValueError('未找到组合实验。')
        return dict(items=[],limit=LIMIT)
    if not args:
        rows = db.execute('''SELECT id,saved_ms,symbols,frame,mode,test_net,fingerprint FROM portfolio_experiments
                             ORDER BY id DESC LIMIT ?''',(LIMIT,))
        return dict(items=[dict(id=i,savedMs=t,symbols=s.split(','),frame=f,mode=m,netPct=v,fingerprint=h)
                           for i,t,s,f,m,v,h in rows],limit=LIMIT)
    row = db.execute('''SELECT id,saved_ms,result FROM portfolio_experiments
                        WHERE id=? AND typeof(result)='blob' AND length(result)<=?''',(int(args['id']), MAX_BYTES)).fetchone()
    if not row:
        raise ValueError('未找到组合实验。')
    try:
        stream = zlib.decompressobj()
        body = stream.decompress(row[2],MAX_RAW+1)
        if not stream.eof or stream.unused_data or len(body)>MAX_RAW:
            raise ValueError
        result = json.loads(body)
    except (zlib.error,ValueError,RecursionError) as error:
        raise ValueError('组合实验快照无法读取。') from error
    return dict(id=row[0],savedMs=row[1],result=result)


def query(db, args, now):
    if not isinstance(args,dict):
        raise ValueError('组合参数无效。')
    if not args or 'id' in args:
        return _read(db,args)
    return _simulate(db,args,now)


def verify(db, payload, now):
    if (not isinstance(payload,dict) or set(payload) != {'args','asOf','fingerprint'} or
            type(payload['asOf']) is not int or not 0 <= now-payload['asOf'] <= DAY or
            not isinstance(payload['fingerprint'],str) or not re.fullmatch('[a-f0-9]{64}',payload['fingerprint'])):
        raise ValueError('组合参数有误或已超过 24 小时，请重新模拟。')
    result = _simulate(db,payload['args'],payload['asOf'])
    if result['fingerprint'] != payload['fingerprint']:
        raise ValueError('行情或计算方法已变化，请重新模拟再保存。')
    if not (result['train']['count'] or result['test']['count']):
        raise ValueError('没有可保存的模拟交易。')
    body = encode(result).encode()
    compressed = zlib.compress(body,level=3)
    if len(body)>MAX_RAW or len(compressed)>MAX_BYTES:
        raise ValueError('组合快照过大，请缩短区间。')
    return result, compressed


def save(db, verified, now):
    result, compressed = verified
    key = hashlib.sha256(json.dumps([result['fingerprint'],result['asOf'],result['args']], sort_keys=True).encode()).hexdigest()
    prior = db.execute('SELECT id FROM portfolio_experiments WHERE snapshot_key=?',(key,)).fetchone()
    if prior:
        return dict(id=prior[0])
    if db.execute('SELECT count(*) FROM portfolio_experiments').fetchone()[0] >= LIMIT:
        raise ValueError('已达到 64 份组合快照上限，已有记录将保留。')
    row = db.execute('''INSERT INTO portfolio_experiments(saved_ms,snapshot_key,fingerprint,symbols,frame,mode,test_net,result)
                        VALUES(?,?,?,?,?,?,?,?)''',(now,key,result['fingerprint'],','.join(result['symbols']),result['frame'],
                                                     result['mode'],result['test']['netPct'],compressed))
    return dict(id=row.lastrowid)
