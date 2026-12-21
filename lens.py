"""Bounded, read-only market context for one terminal cursor.

The cursor is a close boundary, not a simulated order timestamp. We use the
latest *revision* of observations up to that boundary; this is not the lab's
point-in-time receipt model. In particular, never substitute today's ticker,
current depth, or an unsettled funding estimate for historical evidence.
"""

import json
import math
import re
from bisect import bisect_right
from pathlib import Path
from statistics import median, pstdev

from history import _release
from research import _number, _trade_flow
from storage import DAY, MINUTE, SYMBOL, WIDTH, frame_start

import indicators
import market
from analogs import pattern


FRAMES = ('5m', '15m', '1h', '4h', '1d')
HOUR, STEP = WIDTH['1h'], WIDTH['5m']
BTC = 'BTCUSDT'
MAX_SNAPSHOT = 2 * 1024 * 1024


def _decode(raw):
    try:
        # Extremely long integer literals may not convert safely to chart floats.
        return json.loads(raw, parse_int=_integer)
    except (TypeError, ValueError, RecursionError):
        return None


def _integer(value):
    if len(value)>64:
        raise ValueError('oversized integer')
    return int(value)


def _snapshot(root, symbol, now):
    folder = Path(root)/'klines'/symbol
    try:
        if folder.is_symlink() or folder.parent.is_symlink():
            return {}, None
        path = max(folder.glob('*Z.json'), default=None)
        if not path or path.is_symlink() or not path.is_file():
            return {}, None
        with path.open('rb') as source:
            raw = source.read(MAX_SNAPSHOT + 1)
        data = _decode(raw) if len(raw) <= MAX_SNAPSHOT else None
        if isinstance(data, dict) and isinstance(data.get('time'), dict):
            stamp = data['time'].get('serverTime')
            if type(stamp) is int and 0 < stamp <= now:
                return data, stamp
    except OSError:
        pass
    return {}, None


def _rows(db, snapshot, symbol, name, start, end, limit, *, candle=False):
    if db is not None:
        # These are local constants, never client-provided SQL identifiers.
        table, key, stamp = ('candles','frame','opened') if candle else ('series','name','observed')
        rows = db.execute(f'''SELECT {stamp}, CASE WHEN length(CAST(payload AS BLOB))<=4096
            THEN CAST(payload AS BLOB) END FROM {table} WHERE symbol=? AND {key}=?
            AND {stamp} BETWEEN ? AND ? ORDER BY {stamp} DESC LIMIT ?''', (symbol,name,start,end,limit))
        for t, raw in rows:
            if type(t) is int:
                yield t, _decode(raw)
        return
    if candle and name == 'spot_5m':
        # Unlike futures candles the legacy spot array has no symbol in its key.
        info = snapshot.get('spotInfo')
        if 'spotInfo' in snapshot and (not isinstance(info,dict) or info.get('symbol')!=symbol):
            return
        key = 'spot5m'
    else:
        key = symbol+'_'+name if candle else name
    rows = snapshot.get(key)
    if not isinstance(rows, list):
        return
    field = 'fundingTime' if name == 'fundingRate' else 'timestamp'
    for row in rows[-1000:]:
        if candle:
            t = row[0] if isinstance(row, list) and row else None
        else:
            t = row.get(field) if isinstance(row, dict) else None
        if type(t) is int and start <= t <= end:
            yield t, row


def _window(db, snapshot, symbol, frame, at, limit):
    """Map validated closed rows by *open* time. Holes and duplicates are not filled."""
    step = WIDTH[frame.removeprefix('spot_')]
    end = frame_start(frame, at)
    start = max(0, end-limit*step)
    rows, seen = {}, set()
    for t, row in _rows(db, snapshot, symbol, frame, start, end-step, limit, candle=True):
        if (end-t)%step:
            continue
        if t in seen:
            rows[t] = None  # No precedence rule for a duplicate timestamp in an offline file.
            continue
        seen.add(t)
        if (not isinstance(row, list) or len(row)<7 or type(row[0]) is not int or row[0]!=t
                or type(row[6]) is not int or row[6]!=t+step-1):
            continue
        op, high, low, close, qty = map(_number, row[1:6])
        if not all((op,high,low,close)) or not low<=min(op,close)<=max(op,close)<=high:
            continue
        extras = [_number(row[i]) if len(row)>i else None for i in (7,8,9,10)]
        rows[t] = [t,op,high,low,close,qty,row[6],*extras]
    return rows


def _bars(db, snapshot, symbol, frame, at, limit=400):
    rows = _window(db, snapshot, symbol, frame, at, limit)
    step = WIDTH[frame.removeprefix('spot_')]
    end = frame_start(frame, at)
    start = max(0, end-limit*step)
    # A gap resets every rolling statistic. Never silently jump to an older close.
    result = []
    for t in range(end-step,start-1,-step):
        if not rows.get(t):
            break
        result.append(rows[t])
    return result[::-1]


def _change(last, first):
    return 100*(last/first-1) if last is not None and first else None


def _rank(values):
    last = values[-1]
    return 100*sum((v<last)+.5*(v==last) for v in values)/len(values)


def _frame(name, rows):
    n = len(rows)
    prices = [row[4] for row in rows]
    result = dict(frame=name, n=n, trend=prices[-24:], end=None, close=None, changePct=None, bias=None,
                  strength=None, ema9=None, ema21=None, rsi14=None, macd=None, atr14=None, atrPct=None,
                  bollUpper=None, bollMiddle=None, bollLower=None, vwap=None, volumeRatio=None,
                  support=None, resistance=None, volRank=None)
    if not rows:
        return result
    last = rows[-1]
    result.update(end=last[6]+1, close=last[4], changePct=_change(last[4],last[1]))
    if n>=7:
        path = math.fsum(abs(a-b) for a,b in zip(prices[-7:], prices[-6:]))
        result['strength'] = 100*abs(prices[-1]-prices[-7])/path if path else 0.
    if n>=15:
        tech = indicators.technicals(rows)
        result.update({k:tech[k] for k in ('ema9','rsi14','atr14','atrPct')})
        if n>=21:
            result.update(ema21=tech['ema21'], bias=market.bias(tech))
        if n>=34:
            result['macd'] = tech['macdHist'][-1]
    elif n>=9:
        result['ema9'] = indicators.ema(prices,9)[-1]
    if n>=20:
        mid, width = math.fsum(prices[-20:])/20, 2*pstdev(prices[-20:])
        result.update(bollUpper=mid+width, bollMiddle=mid, bollLower=mid-width)
        if all(r[5] is not None and r[7] is not None and (r[5]==0)==(r[7]==0) for r in rows[-20:]):
            volume = math.fsum(r[5] for r in rows[-20:])
            if volume:
                result['vwap'] = math.fsum(r[7] for r in rows[-20:])/volume
    if n>=21:
        previous = rows[-21:-1]
        result.update(support=min(r[3] for r in previous), resistance=max(r[2] for r in previous))
        if all(r[7] is not None for r in rows[-21:]):
            typical = median(r[7] for r in previous)
            if typical:
                result['volumeRatio'] = last[7]/typical
    if n>=24:
        result['volRank'] = _rank([_change(r[2],r[3]) for r in rows[-100:]])
    return result


def _day(frames, at):
    # Fallback is allowed only if all 24h align to the same requested 5m boundary.
    end = frame_start('5m',at)
    for frame, rows in frames.items():
        n = DAY//WIDTH[frame]
        if len(rows)<n or rows[-1][6]+1!=end:
            continue
        rows = rows[-n:]
        op, close = rows[0][1], rows[-1][4]
        low, high = min(r[3] for r in rows), max(r[2] for r in rows)
        def total(i):
            return math.fsum(r[i] for r in rows) if all(r[i] is not None for r in rows) else None
        return dict(frame=frame, end=end, open=op, high=high, low=low, close=close, volume=total(5),
                    turnover=total(7), changePct=_change(close,op), amplitudePct=100*(high-low)/op)
    return dict.fromkeys(('frame','end','open','high','low','close','volume','turnover','changePct','amplitudePct'))


def _relative(bars, benchmark, is_btc):
    out = dict(end=None,hours=0,correlation=None,beta=None,excess1h=None,excess4h=None,excess24h=None,
               btc1h=None,btc24h=None)
    if benchmark:
        out['end'] = benchmark[-1][6]+1
        for n in (1,24):
            if len(benchmark)>n:
                out[f'btc{n}h'] = _change(benchmark[-1][4],benchmark[-n-1][4])
    if not is_btc:
        comparison = market.relative(bars,benchmark)
        if comparison:
            out.update({k:comparison[k] for k in ('hours','correlation','beta')})
            out.update({'excess'+k:v for k,v in comparison['excessPctPoints'].items()})
    return out


def _analog(bars):
    out = dict(end=None,pattern=[],count=0,medianPct=None,worstPct=None,bestPct=None,upPct=None,distribution=[])
    # Use the skill's 21-bar pattern and non-overlapping 4-bar forward windows.
    # No return may reach the current pattern; no simulated fee or trading claim.
    if len(bars)<21 or any(r[7] is None for r in bars[-21:]):
        return out
    target = pattern(bars[-21:])
    out.update(end=bars[-1][6]+1,pattern=list(target))
    moves, next_signal = [], 20
    for i in range(20,len(bars)-21-4):
        if i<next_signal:
            continue
        window = bars[i-20:i+1]
        if any(r[7] is None for r in window) or pattern(window)!=target:
            continue
        moves.append(_change(bars[i+4][4],bars[i+1][1]))
        next_signal = i+4
    out['count'] = len(moves)
    if len(moves)>=5:
        bins = [0]*5
        for move in moves:
            bins[bisect_right((-2,-.5,.5,2),move)] += 1
        out.update(medianPct=median(moves),worstPct=min(moves),bestPct=max(moves),
                   upPct=100*sum(m>0 for m in moves)/len(moves),distribution=bins)
    return out


def _spot(perp, cash):
    def net(rows):
        flow = [_trade_flow(r) for r in rows[-12:]]
        return math.fsum(f['net'] for f in flow) if len(flow)==12 and all(flow) else None
    spot_net, perp_net = net(cash), net(perp)
    return dict(end=(cash or perp)[-1][6]+1 if cash or perp else None, close=cash[-1][4] if cash else None,
                basisPct=_change(perp[-1][4],cash[-1][4]) if cash and perp else None,
                net1h=spot_net, perpNet1h=perp_net,
                opposed=spot_net*perp_net<0 if None not in (spot_net,perp_net) else None)


def _observations(db, snapshot, symbol, at, name):
    funding = name=='fundingRate'
    stamp = 'fundingTime' if funding else 'timestamp'
    start, limit = (at-31*DAY,768) if funding else (at-DAY-15*MINUTE,300)
    result, seen = {}, set()
    for t,row in _rows(db,snapshot,symbol,name,start,at,limit):
        if t in seen:
            result.pop(t,None)
            continue
        seen.add(t)
        if (not isinstance(row,dict) or row.get('symbol',symbol)!=symbol or
                type(row.get(stamp,t)) is not int or row.get(stamp,t)!=t or t<=0):
            continue
        if funding:
            rate = _number(row.get('fundingRate'),signed=True)
            if rate is not None:
                result[t] = rate*100
        else:
            oi = _number(row.get('sumOpenInterest'))
            if oi is not None and not t%STEP:
                result[t] = oi,_number(row.get('sumOpenInterestValue'))
    return result


def _oi(points, bars, at):
    out = dict(end=None,value=None,notional=None,change1h=None,price1h=None,change24h=None)
    t = max(points,default=None)
    if t is None or at-t>15*MINUTE:
        return out
    oi, amount = points[t]
    out.update(end=t,value=oi,notional=amount)
    for n in (1,24):
        before = t-n*HOUR
        if before in points:
            out[f'change{n}h'] = _change(oi,points[before][0])
    prices = {r[6]+1:r[4] for r in bars}
    out['price1h'] = _change(prices.get(t),prices.get(t-HOUR))
    return out


def _funding(points, at):
    out = dict(end=None,paidPct=None,rank7d=None,rank30d=None,n7d=0,n30d=0)
    times = sorted(points)
    if not times:
        return out
    last = times[-1]
    out.update(end=last,paidPct=points[last])
    # Derive cadence from settlements themselves, not today's instrument settings.
    interval = round((last-times[-2])/HOUR) if len(times)>=2 else 0
    for days in (7,30):
        start = at-days*DAY
        i = bisect_right(times,start)
        out[f'n{days}d'] = len(times)-i
        if (0<i<len(times) and 1<=interval<=24 and at-last<interval*HOUR
                and all(abs(b-a-interval*HOUR)<=36_000 for a,b in zip(times[i-1:],times[i:]))):
            out[f'rank{days}d'] = _rank([points[t] for t in times[i:]])
    return out


def _context(frames, oi, spot, funding):
    bull, bear, risks = [], [], []
    trends = {row['frame']:row['bias'] for row in frames}
    fast, slow = trends['15m'],trends['1h']
    if not fast or not slow:
        stage = '趋势样本不足'
    elif fast==slow:
        stage = {'多':'上升趋势','空':'下降趋势','中性':'震荡整理'}[slow]
    else:
        stage = '多周期分歧'
    for label,bias in (('多',bull),('空',bear)):
        matched = [frame for frame,d in trends.items() if d==label]
        if matched:
            bias.append(' · '.join(matched)+' 均线偏'+label)
    bar = frames[1]
    if bar['volumeRatio'] is not None and bar['volumeRatio']>=2:
        risks.append(f"15m 成交额放大至 {bar['volumeRatio']:.1f} 倍")
    if bar['volRank'] is not None and bar['volRank']>=95:
        risks.append('15m 振幅处于近段前 5%')
    if bar['changePct'] is not None and bar['atrPct'] and abs(bar['changePct'])>=2*bar['atrPct']:
        risks.append('15m 涨跌幅超过 2 倍 ATR%')
    if bar['support'] is not None:
        if bar['close']>bar['resistance']:
            bull.append('15m 收盘突破前 20 根高点')
        if bar['close']<bar['support']:
            bear.append('15m 收盘跌破前 20 根低点')
    if spot['perpNet1h']:
        (bull if spot['perpNet1h']>0 else bear).append('近 1h 合约主动净'+('买入' if spot['perpNet1h']>0 else '卖出'))
    if spot['opposed']:
        risks.append('近 1h 期现主动流向相反')
    if oi['change1h'] is not None and abs(oi['change1h'])>=3:
        risks.append('1h 快速'+('增仓' if oi['change1h']>0 else '减仓'))
    rank = funding['rank7d']
    if rank is not None and (rank>=95 or rank<=5):
        risks.append('结算费率处于近 7 天'+('高位' if rank>=95 else '低位'))
    return dict(stage=stage,bull=bull,bear=bear,risks=risks)


def query(db, root, args, now, *, timeline=None):
    if (not isinstance(args,dict) or set(args)-{'symbol','at'} or not isinstance(args.get('symbol'),str)
            or not SYMBOL.fullmatch(args['symbol'])):
        raise ValueError('无效的分析合约')
    symbol, historical = args['symbol'], 'at' in args
    if historical and (not isinstance(args['at'],str) or not re.fullmatch(r'[1-9][0-9]{12}',args['at'])
                       or int(args['at'])>now):
        raise ValueError('无效的行情截止时刻')
    snapshot, captured = _snapshot(root,symbol,now) if db is None else ({},None)
    at = int(args['at']) if historical else captured or now
    warnings = []
    if db is None:
        warnings.append('仅使用离线快照中的已收盘行情和历史统计。' if captured else '尚无可用的本地行情快照。')
    if historical:
        warnings.append('按观测时间回看，采用最新修订，不代表当时已收到。')
    if captured and at>captured:
        # No extrapolation beyond the end of an offline recording.
        snapshot = {}
        warnings.append('所选时刻晚于本地快照。')
    frames = {name:_bars(db,snapshot,symbol,name,at) for name in FRAMES}
    benchmark = frames['1h'] if symbol==BTC else _bars(db,snapshot,BTC,'1h',at,73)
    cash = _bars(db,snapshot,symbol,'spot_5m',at,12)
    ownership = _observations(db,snapshot,symbol,at,'openInterestHist')
    paid = _observations(db,snapshot,symbol,at,'fundingRate')
    charts = timeline(db,snapshot,symbol,at,paid) if timeline else None
    if db is not None:
        _release(db)
    missing = [name for name,bars in frames.items() if not bars]
    if missing:
        warnings.append('、'.join(missing)+' 未取得对应收盘，未用旧值填充。')
    readings = [_frame(name,rows) for name,rows in frames.items()]
    oi = _oi(ownership,frames['5m'],at)
    funding = _funding(paid,at)
    spot = _spot(frames['5m'],cash)
    return dict(symbol=symbol,at=at,source='database' if db is not None else 'snapshot',snapshotAt=captured,
                historical=historical,warnings=warnings,frames=readings,day=_day(frames,at),timeline=charts,
                relative=_relative(frames['1h'],benchmark,symbol==BTC),analog=_analog(frames['15m']),
                spot=spot,oi=oi,funding=funding,**_context(readings,oi,spot,funding))
