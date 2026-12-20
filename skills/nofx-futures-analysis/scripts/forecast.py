"""Versioned directional estimates, independent of entry permission."""

import math
from decimal import Decimal

from indicators import MINUTE, stamp
from signals import STEP


VERSION = 'v1'
PRIMARY = '1h'
HORIZONS = {'15m': (15, 0.25), '1h': (60, 0.5), '4h': (240, 1.0)}
WEIGHTS = {'trend': 20, 'structure': 15, 'flow': 15, 'spot': 10, 'oi': 10,
           'momentum': 10, 'levels': 10, 'crowding': 5, 'analogs': 5}
SIDES = {'上涨': 'long', '下跌': 'short', '震荡': None}


def clip(value):
    return max(-1, min(1, value))


def direction(label):
    return {'多': 1, '空': -1}.get(label, 0)


def factors(report, unit):
    quote = report[report['symbol']]
    market = report['market']
    frame, slower, window = {'15m': ('5m', '15m', '15m'), '1h': ('15m', '1h', '60m'),
                             '4h': ('1h', '4h', '240m')}[unit]
    price, atr = quote['last'], quote['15m']['atr14']
    indicator = quote[frame]
    hist = indicator['macdHist']
    momentum = clip((indicator['rsi14']-50)/20) if indicator['rsi14'] is not None else 0
    momentum += clip((hist[-1]-hist[-3])/max(indicator['atr14']*0.1, atr*0.01))
    flow = report['flow'][window]
    pressure = clip(5*flow['netUSDT']/flow['usdt']) if flow['usdt'] else 0
    spot = report['spot']
    cash = None
    if spot['available']:
        pair = spot['15m' if unit == '15m' else '60m']
        cash = clip(5*pair['spotNetUSDT']/pair['spotUSDT']) if pair['spotUSDT'] else None
    aligned = report['aligned']['changes'][window]
    oi = clip(aligned['pricePct']*price/(100*atr))*clip(max(0, aligned['oiPct'])/0.3)
    levels = market['levels']
    support = [zone['high'] for zone in levels['support'] if zone['high'] < price]
    resistance = [zone['low'] for zone in levels['resistance'] if zone['low'] > price]
    space = None
    if support and resistance:
        space = clip((min(atr, resistance[0]-price)-min(atr, price-support[0]))/atr)
    position = report['ratios']['topLongShortPositionRatio']['value']
    rank = report['funding']['7d']['currentPercentile']
    crowded = None
    if rank is not None:
        crowded = -direction(market['crowdedRisk'])
        if not crowded and (rank-50)*(position-1) > 0:
            crowded = -clip((rank-50)/50)*min(1, abs(position-1))
    stats = report['analogs']
    medians = [stats[part].get('medianPct') for part in ('earlier', 'recent')]
    analog = None
    if unit == PRIMARY and None not in medians and medians[0]*medians[1] > 0:
        analog = clip(sum(medians)*price/(200*atr))
    trends = market['trends']
    trend = (2*direction(trends[slower])+direction(trends['4h'])+direction(trends['1d']))/4
    structure = sum(direction(market['structure'][key]['trend']) for key in (frame, slower))/2
    return dict(trend=trend, structure=structure, flow=pressure, spot=cash, oi=oi,
                momentum=momentum/2, levels=space, crowding=crowded, analogs=analog)


def estimate(scores):
    signed = sum(WEIGHTS[key]*(value or 0) for key, value in scores.items())/100
    flat = 46-34*abs(signed)
    raw = {'震荡': flat, '上涨': (100-flat+70*signed)/2, '下跌': (100-flat-70*signed)/2}
    parts = {key: math.floor(value) for key, value in raw.items()}
    for key in sorted(raw, key=lambda key: raw[key]-parts[key], reverse=True)[:100-sum(parts.values())]:
        parts[key] += 1
    winner = max(raw, key=raw.get)
    return dict(direction=winner, confidence=parts[winner], estimates=parts, score=round(signed, 5),
                factors={key: round(value, 4) if value is not None else None for key, value in scores.items()})


def main_plan(report, direction):
    decision = report['decision']
    side = SIDES[direction]
    if not side:
        return dict(side=None, action='观望', state='NO_TRADE', veto=['主预测为震荡，等待区间突破后重评'])
    plan = decision['plans'][side]
    keys = ('state', 'level', 'zone', 'entryBand', 'stop', 'targets', 'expires', 'veto')
    main = {key: plan[key] for key in keys if key in plan}
    main.update(side=side, action='观望')
    if 'risk' in plan:
        main['firstNetR'] = plan['risk']['net'][0]['rewardRisk']
    if decision['state'] == 'TRIGGERED' and plan['state'] == 'TRIGGERED' and not plan['veto']:
        main['action'] = decision['action']
    return main


def due_at(timestamp, unit):
    boundary = ((timestamp+STEP-1)//STEP)*STEP
    return boundary+HORIZONS[unit][0]*MINUTE


def forecast(report, timestamp):
    quote = report[report['symbol']]
    if report['status'] != 'complete' or not quote['15m']['atr14']:
        return None
    price, atr = quote['last'], quote['15m']['atr14']
    forecasts = {}
    for unit, (_, multiple) in HORIZONS.items():
        width = Decimal(str(atr))*Decimal(str(multiple))
        base = Decimal(str(price))
        due = due_at(timestamp, unit)
        forecasts[unit] = dict(estimate(factors(report, unit)), dueMs=due, due=stamp(due),
                               lower=float(base-width), upper=float(base+width), atrMultiple=multiple)
    main = main_plan(report, forecasts[PRIMARY]['direction'])
    return dict(symbol=report['symbol'], snapshotMs=timestamp, issued=stamp(timestamp), version=VERSION,
                primary=PRIMARY, price=price, atr15m=atr, weights=WEIGHTS, horizons=forecasts,
                stage=report['market']['stage'], mainPlan=main, calibrated=False)
