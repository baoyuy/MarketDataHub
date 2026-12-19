"""Evidence from closed bars and exchange statistics, without order or account access."""

import math
import re
from collections import defaultdict
from statistics import median

from futures_public import ANNOUNCEMENTS, BTC
from indicators import MINUTE, change, closed, flow, stamp

HOUR = 60*MINUTE


def announcements(data, symbol, now):
    items = data.get('announcements')
    result = dict(available=False, recentMatches=[], risk=False)
    if not items or not isinstance(items, list):
        return result
    name = re.escape(symbol[:-4])
    ticker = re.compile(rf'(?<![A-Z0-9]){name}(?:[ /-]?USDT)?(?![A-Z0-9])')
    seen = set()
    for item in items:
        title, code, date = item['title'], item['code'], item['releaseDate']
        if (code in seen or not re.fullmatch('[a-zA-Z0-9-]+', code) or
                not 0 <= now-date <= 7*24*HOUR or not ticker.search(title)):
            continue
        seen.add(code)
        result['recentMatches'].append(dict(title=title[:240], published=stamp(date),
                                             url=ANNOUNCEMENTS+'/en/support/announcement/'+code))
        if re.search('delist|suspend|settlement|removal|下架|暂停|交割', title, re.I):
            result['risk'] = True
    result['available'] = True
    result['titlesChecked'] = len(items)
    return result


def funding(data, symbol, now):
    rows, info = data['fundingRate'], data['fundingInfo']
    times = [row['fundingTime'] for row in rows]
    rates = [100*float(row['fundingRate']) for row in rows]
    if (not rows or any(row['symbol'] != symbol for row in rows+info) or times[-1] > now
            or not all(map(math.isfinite, rates)) or times != sorted(set(times))):
        raise ValueError('结算记录异常')
    mark = data[symbol+'_mark']
    current, upcoming = 100*float(mark['lastFundingRate']), mark['nextFundingTime']
    gap = (upcoming-times[-1])/HOUR
    hours = int(info[0]['fundingIntervalHours']) if info else round(gap)
    if not (0 < hours <= 24 and math.isfinite(current) and abs(gap-hours) < 0.01 and upcoming > now):
        raise ValueError('上次结算、下次结算与周期不一致')
    result = dict(lastPaidPct=rates[-1], paidAt=stamp(times[-1]), intervalHours=hours,
                  intervalSource='fundingInfo' if info else '相邻结算时间', nextMs=upcoming)
    for days in (7, 30):
        start = now-days*24*HOUR
        values = [rate for moment, rate in zip(times, rates) if moment > start]
        window = times[max(0, len(times)-len(values)-1):]
        gaps = [(after-before)/HOUR for before, after in zip(window, window[1:])]
        complete = bool(values and window[0] <= start and all(abs(gap-hours) < 0.01 for gap in gaps))
        rank = 100*sum((rate < current)+0.5*(rate == current) for rate in values)/len(values) if complete else None
        result[f'{days}d'] = dict(samples=len(values), coverageOK=complete, currentPercentile=rank)
    return result


def spot(data, symbol, bars, now):
    info, raw = data.get('spotInfo'), data.get('spot5m')
    if not info or not raw or 'error' in info or isinstance(raw, dict):
        return dict(available=False, reason='缺少同名现货或接口不可用')
    contract = data['exchangeInfo'][0]
    if (info['symbol'] != symbol or info['status'] != 'TRADING' or
            any(info[key] != contract[key] for key in ('baseAsset', 'quoteAsset'))):
        return dict(available=False, reason='现货交易状态或资产不匹配')
    other = closed(raw, '5m', now)
    result = dict(available=True, end=stamp(other[-1][6]+1),
                  basisPct=change(bars[-1][4], other[-1][4]))
    for count in (3, 12):
        cash, perp = flow(other[-count:]), flow(bars[-count:])
        result[f'{count*5}m'] = dict(spotUSDT=cash['usdt'], spotNetUSDT=cash['netUSDT'], perpNetUSDT=perp['netUSDT'],
                                opposed=cash['netUSDT']*perp['netUSDT'] < 0)
    return result


def relative(asset, btc):
    pairs = [{bar[6]: float(bar[4]) for bar in bars} for bars in (asset, btc)]
    times = sorted(pairs[0].keys() & pairs[1].keys())[-73:]
    if len(times) < 25 or any(after-before != HOUR for before, after in zip(times, times[1:])):
        return None

    def returns(prices):
        moves = [prices[after]/prices[before]-1 for before, after in zip(times, times[1:])]
        mean = sum(moves)/len(moves)
        return [move-mean for move in moves]

    target, benchmark = map(returns, pairs)
    covariance = sum(first*second for first, second in zip(target, benchmark))
    xx, yy = sum(move**2 for move in benchmark), sum(move**2 for move in target)
    return dict(hours=len(benchmark), end=stamp(times[-1]+1), beta=covariance/xx if xx else None,
                correlation=covariance/math.sqrt(xx*yy) if xx*yy else None,
                excessPctPoints={f'{hours}h': change(pairs[0][times[-1]], pairs[0][times[-1-hours]])-
                                 change(pairs[1][times[-1]], pairs[1][times[-1-hours]]) for hours in (1, 4, 24)})


def pivots(bars, field):
    prices = [float(bar[field]) for bar in bars]
    compare = max if field == 2 else min
    return [(index, price) for index, price in enumerate(prices) if 2 <= index < len(prices)-2 and
            price == compare(prices[index-2:index+3]) and prices[index-2:index+3].count(price) == 1]


def structure(bars):
    recent = bars[-97:]
    swings = [pivots(recent[:-1], field) for field in (2, 3)]
    labels = []
    for points, names in zip(swings, [('HH', 'LH', 'EQH'), ('HL', 'LL', 'EQL')]):
        if len(points) >= 2:
            first, last = points[-2][1], points[-1][1]
            labels.append(names[0 if last > first else 1 if last < first else 2])
    trend = '多' if labels == ['HH', 'HL'] else '空' if labels == ['LH', 'LL'] else '震荡或未定'
    opening, high, low, price = map(float, recent[-1][1:5])
    prev_open, prev_close = float(recent[-2][1]), float(recent[-2][4])
    volume = median(float(bar[7]) for bar in recent[-21:-1])
    patterns = []
    if high > low:
        if high-max(price, opening) >= (high-low)*0.55:
            patterns.append('长上影')
        if min(price, opening)-low >= (high-low)*0.55:
            patterns.append('长下影')
    if price >= prev_open > prev_close >= opening:
        patterns.append('看涨吞没')
    if price <= prev_open < prev_close <= opening:
        patterns.append('看跌吞没')
    for points, sign, label in zip(swings, [1, -1], ['多', '空']):
        if not points:
            continue
        index, level = points[-1]
        if any(sign*(float(bar[4])-level) > 0 for bar in recent[index+1:-1]):
            continue
        if sign*(price-level) > 0:
            patterns.append(label+('向突破' if trend == '震荡或未定' else '向BOS' if label == trend else '向CHoCH'))
        elif sign*((high if sign > 0 else low)-level) > 0:
            patterns.append('冲高收回' if sign > 0 else '下破收回')
    return dict(swings=labels, trend=trend, patterns=patterns,
                quoteVsMedian20=float(recent[-1][7])/volume if volume else None)


def levels(frames, atr, tick):
    """Cluster structural points. Keep separate sources for VWAP and approximate volume nodes."""
    bars = frames['15m']
    width = max(atr*0.2, tick, float(bars[-1][4])*1e-6)
    points, nodes = [], defaultdict(float)
    for count in (8, 24, 96):
        if len(bars) >= count:
            points.extend([(max(float(bar[2]) for bar in bars[-count:]), f'{count//4}h高'),
                           (min(float(bar[3]) for bar in bars[-count:]), f'{count//4}h低')])
    for unit, count in [('15m', 192), ('1h', 120), ('4h', 60)]:
        for field, desc in [(2, '摆动高'), (3, '摆动低')]:
            points.extend((price, unit+desc) for _, price in pivots(frames.get(unit, [])[-count:], field))
    for bar in bars[-96:]:
        typical = sum(map(float, bar[2:5]))/3
        nodes[round(typical/width)] += float(bar[7])
    groups = []
    for price, label in sorted(points):
        if not groups or price-groups[-1][0][0] > width:
            groups.append([])
        groups[-1].append((price, label))
    zones = [dict(low=group[0][0], high=group[-1][0], touches=sum('摆动' in label for _, label in group),
                  sources=sorted(set(label for _, label in group))) for group in groups]
    close = float(bars[-1][4])
    return dict(support=[zone for zone in reversed(zones) if zone['high'] < close][:5],
                resistance=[zone for zone in zones if zone['low'] > close][:5],
                testing=[zone for zone in zones if zone['low'] <= close <= zone['high']],
                volumeNodeApprox=width*max(nodes, key=nodes.get) if sum(nodes.values()) else None,
                vwap=flow(bars[-96:])['vwap'], windowHours=min(96, len(bars))/4)


def bias(indicator):
    if indicator['close'] > indicator['ema9'] > indicator['ema21']:
        return '多'
    if indicator['close'] < indicator['ema9'] < indicator['ema21']:
        return '空'
    return '中性'


def context(report, bars, tick):
    symbol = report['symbol']
    quote = report[symbol]
    frames = bars[symbol]
    trends = {unit: bias(quote[unit]) for unit in frames}
    result = dict(trends=trends, structure={unit: structure(series) for unit, series in frames.items()})
    if '15m' in frames:
        result['levels'] = levels(frames, quote['15m']['atr14'], tick)
    if symbol != BTC:
        result['btcTrend'] = {unit: bias(report[BTC][unit]) for unit in bars[BTC]}
        result['vsBTC'] = relative(frames.get('1h', []), bars[BTC].get('1h', []))
    changes = report.get('aligned', {}).get('changes', {})
    ratios = report.get('ratios', {})
    hour = changes.get('60m')
    if '15m' in changes and '30m' in changes:
        recent = changes['15m']['oiPct']
        if recent > -100:
            prior = 100*((100+changes['30m']['oiPct'])/(100+recent)-1)
            result['oiAcceleration15mPP'] = recent-prior
    if ratios:
        account, position = (ratios[key] for key in ('topLongShortAccountRatio', 'topLongShortPositionRatio'))
        result['topDisagreement'] = ((account['value']-1)*(position['value']-1) < 0
                                     if account['timestamp'] == position['timestamp'] else None)
    result['cvdUSDT'] = {key: value['netUSDT'] for key, value in report['flow'].items() if isinstance(value, dict)}
    if not hour or '15m' not in frames:
        return dict(result, stage='数据不足')
    price, oi = hour['pricePct'], hour['oiPct']
    result['priceOI1h'] = ('价涨' if price > 0 else '价跌' if price < 0 else '价平') + (
        '增仓' if oi > 0 else '减仓' if oi < 0 else '持平')
    rate = quote['fundingPct']
    rank = report.get('funding', {}).get('7d', {}).get('currentPercentile')
    crowded = None
    if rank is not None and oi > 0:
        if rate > 0 and rank >= 95 and quote['premiumPct'] > 0:
            crowded = '多'
        if rate < 0 and rank <= 5 and quote['premiumPct'] < 0:
            crowded = '空'
    result['crowdedRisk'] = crowded
    atr = quote['15m']['atrPct']
    vol = result['structure']['15m']['quoteVsMedian20'] or 0
    if oi <= -3:
        stage = '减仓急涨，留意逼空' if price > atr else '减仓急跌，留意踩踏' if price < -atr else '减仓整理'
    elif crowded:
        stage = crowded+'头拥挤风险'
    elif abs(price) < atr and oi >= 2:
        stage = '震荡增仓'
    elif abs(price) > atr*2 and vol >= 1.5:
        stage = '放量加速上行' if price > 0 else '放量加速下行'
    elif trends.get('1h') == trends['15m'] and trends['15m'] != '中性':
        stage = ('上升' if trends['15m'] == '多' else '下降')+'趋势'
    else:
        stage = '低波动整理' if atr < 0.3 else '震荡或多周期分歧'
    return dict(result, stage=stage)
