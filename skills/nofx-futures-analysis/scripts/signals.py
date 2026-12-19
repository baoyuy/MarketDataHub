"""Frozen breakout levels, closed-bar review, and independent risk gates."""

import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from indicators import MINUTE, stamp
from market import HOUR
from risk import evaluate, walk

STEP = 5*MINUTE
SIGNS = {'long': 1, 'short': -1}
ACTIVE = ('FORMING', 'WAITING', 'TRIGGERED')
MIN_R = 1.5


def on_tick(price, tick, sign):
    unit = Decimal(str(tick))
    rounding = ROUND_CEILING if sign > 0 else ROUND_FLOOR
    return float((Decimal(str(price))/unit).to_integral_value(rounding=rounding)*unit)


def propose(side, levels, atr, tick, now):
    sign = SIGNS[side]
    zones = levels['resistance' if sign > 0 else 'support']
    if not zones or not atr or not 0 < tick < math.inf:
        return None
    edge, other = ('high', 'low') if sign > 0 else ('low', 'high')
    level = on_tick(zones[0][edge], tick, sign)
    far = on_tick(zones[0][other]-sign*max(0.12*atr, tick), tick, -sign)
    stop = on_tick(far-sign*0.6*atr, tick, -sign)
    limit = on_tick(level+sign*0.25*atr, tick, -sign)
    targets = [on_tick(zone[other], tick, -sign) for zone in zones[1:3]]
    if min(stop, far, level, limit) <= 0 or limit == level:
        return None
    return dict(side=side, state='FORMING', createdMs=now, expiresMs=now+2*HOUR,
                zone=sorted([level, far]), level=level, entryBand=sorted([level, limit]),
                stop=stop, targets=targets, atr=atr, sources=zones[0]['sources'])


def review(original, five, fifteen, now, last):
    """Replay from inception. Never infer the intra-bar order of two events."""
    plan = dict(original)
    start, expiry = plan['createdMs'], plan['expiresMs']
    if plan['state'] not in ACTIVE:
        return plan
    if start > now or not five or not fifteen or max(five[0][0], fifteen[0][0]) > start:
        return dict(plan, state='STALE', reason='复查历史不足')
    sign = SIGNS[plan['side']]
    level, stop = plan['level'], plan['stop']
    far = plan['zone'][0 if sign > 0 else 1]
    boundaries = {bar[6]+1: float(bar[4]) for bar in fifteen}
    broken, triggered = None, None
    expected = (start//STEP+1)*STEP
    for bar in five:
        end = bar[6]+1
        if end <= start or end > now:
            continue
        if end >= expiry:
            break
        if end != expected:
            return dict(plan, state='STALE', reason='复查时间不连续')
        expected += STEP
        high, low, price = map(float, bar[2:5])
        extreme = low if sign > 0 else high
        if end % (3*STEP) == 0 and boundaries.get(end) != price:
            return dict(plan, state='STALE', reason='跨周期收盘不一致')
        if not broken:
            if end in boundaries and sign*(price-level) > 0:
                broken = end
                plan.update(breakMs=end, state='WAITING')
                if plan['targets'] and sign*(price-plan['targets'][0]) >= 0:
                    return dict(plan, state='STALE', reason='突破时已越过第一目标', resolvedMs=end)
            continue
        if sign*(extreme-stop) <= 0 or sign*(price-far) <= 0:
            return dict(plan, state='INVALIDATED', reason='回穿区间或触及止损边界', resolvedMs=end)
        favorable = high if sign > 0 else low
        if plan['targets'] and sign*(favorable-plan['targets'][0]) >= 0:
            return dict(plan, state='STALE', reason='已触及第一目标，勿追价', resolvedMs=end)
        if not triggered and sign*(extreme-level) <= 0 and sign*(price-level) > 0:
            triggered = end
            plan.update(state='TRIGGERED', triggerMs=end, triggerClose=price)
            if not plan['entryBand'][0] <= price <= plan['entryBand'][1]:
                return dict(plan, state='STALE', reason='确认收盘已超出入场范围')
        if triggered and end >= triggered+STEP:
            return dict(plan, state='STALE', reason='触发已过一根5分钟K线')
    if now >= expiry:
        return dict(plan, state='EXPIRED', reason='已超过原计划时限')
    if expected <= now:
        return dict(plan, state='STALE', reason='复查缺少最新收盘')
    if triggered and not plan['entryBand'][0] <= last <= plan['entryBand'][1]:
        return dict(plan, state='STALE', reason='当前价格偏离触发区')
    return plan


def filters(contract):
    rules = {row['filterType']: row for row in contract.get('filters', [])}
    lot = rules.get('MARKET_LOT_SIZE') or rules.get('LOT_SIZE', {})
    return dict(tick=float(rules.get('PRICE_FILTER', {}).get('tickSize', 0)),
                step=float(lot.get('stepSize', 0)), minimum=float(lot.get('minQty', 0)),
                maximum=float(lot.get('maxQty', 0)),
                minUSDT=float(rules.get('MIN_NOTIONAL', {}).get('notional', 0)))


def scenario(plan, report, data, settings, rules):
    veto = []
    if not plan['targets']:
        return dict(veto=['缺少下一个结构目标'])
    side, sign = plan['side'], SIGNS[plan['side']]
    now = data['time']['serverTime']
    quote = report[report['symbol']]
    entry = quote['last'] if plan['state'] == 'TRIGGERED' else plan['level']
    stop = plan['stop']
    distance = sign*(entry-stop)
    if distance <= 0 or sign*(plan['targets'][0]-entry) <= 0:
        return dict(veto=['价格已越过止损或第一目标'])
    if distance < 0.5*quote['15m']['atr14']:
        veto.append('止损小于当前半个15分钟ATR')
    if abs(entry-plan['targets'][0]) > 4*quote['15m']['atr14']:
        veto.append('首个结构目标超过4倍15分钟ATR，缺少近端参照')
    if 'book' not in report or 'funding' not in report:
        return dict(veto=veto+['无法估算深度或结算成本'])
    budget, fee = settings['budget'], settings['feeBps']
    qty = budget/distance if budget is not None else report['book']['impact']['quantity']
    depth = walk(data['depth'], qty)
    if None in (depth['buyBps'], depth['sellBps']):
        return dict(veto=veto+['当前盘口不足以覆盖双向压力测试'], depth=depth)
    if max(depth['buyBps'], depth['sellBps'])*entry/10000 > distance*0.2:
        veto.append('单边盘口冲击超过止损距离的20%')
    if plan['state'] == 'TRIGGERED':
        if min(data['ticker/bookTicker']['time'], data['depth']['T'],
               data[report['symbol']+'_24h']['closeTime']) < plan['triggerMs']:
            veto.append('报价或深度早于触发收盘，需要刷新')
        side_price = report['book']['ask' if sign > 0 else 'bid']
        if not plan['entryBand'][0] <= side_price <= plan['entryBand'][1]:
            veto.append('当前最优报价已偏离入场区')
        if abs(depth['mid']-entry) > distance*0.2:
            veto.append('现价与盘口中间价偏差过大')
    funding = report['funding']
    end = now+settings['holdHours']*HOUR
    settlements = max(0, 1+math.floor((end-funding['nextMs'])/(funding['intervalHours']*HOUR)))
    costs = evaluate(side, entry, stop, plan['targets'], budget, fee_bps=fee,
                     slippage_bps=depth['buyBps' if sign > 0 else 'sellBps'],
                     exit_bps=depth['sellBps' if sign > 0 else 'buyBps'],
                     funding_pct=quote['fundingPct'], settlements=settlements, step=rules['step'] or None)
    if costs['net'][0]['rewardRisk'] < MIN_R:
        veto.append('第一目标净盈亏比低于1.5')
    if budget is not None and (not rules['step'] or not rules['minimum'] <= costs['quantityAfterCosts'] <= rules['maximum']
                               or costs['netNotionalUSDT'] < rules['minUSDT'] or not costs['quantityAfterCosts']):
        veto.append('数量或名义金额未通过交易规则检查')
    return dict(veto=veto, depth=depth, risk=costs)


def gates(report, side, event_risk):
    market = report['market']
    quote = report[report['symbol']]
    direction = '多' if side == 'long' else '空'
    opposite = '空' if side == 'long' else '多'
    blocked = []
    if report['missing']:
        blocked.append('核心数据不完整')
    if event_risk:
        blocked.append('有事件风险')
    if market.get('crowdedRisk') == direction:
        blocked.append('同向费率极端且增仓、溢价共振')
    if all(market['trends'].get(unit) == opposite for unit in ('1h', '4h')):
        blocked.append('与1小时及4小时方向相反')
    if all(SIGNS[side]*market['cvdUSDT'][unit] < 0 for unit in ('15m', '60m')):
        blocked.append('15分钟和1小时主动流向均逆向')
    benchmark = market.get('vsBTC')
    if (benchmark and (benchmark['correlation'] or 0) >= 0.6 and
            all(market['btcTrend'].get(unit) == opposite for unit in ('15m', '1h'))):
        blocked.append('与高度相关的BTC短线方向相反')
    if abs(quote['premiumPct']) >= 1:
        blocked.append('标记价偏离指数至少1%')
    return blocked


def decision(report, data, frames, previous, settings, rules):
    now = data['time']['serverTime']
    quote = report[report['symbol']]
    market = report['market']
    delivery = data['exchangeInfo'][0].get('deliveryDate')
    event = bool(settings['eventRisk'] or report['news']['risk'] or delivery and delivery <= now+24*HOUR)
    book = report.get('book', {})
    journal = dict(symbol=report['symbol'], snapshotMs=now, plans={},
                   depth={key: book[key] for key in ('bidsTop10USDT', 'asksTop10USDT') if key in book})
    result = dict(action='观望', state='NO_TRADE', prior={}, plans={},
                  eventRisk='已标记' if event else '仅筛查近期公告标题' if report['news']['available'] else '外部消息未核实',
                  next5m=stamp((now//STEP+1)*STEP), next15m=stamp((now//(3*STEP)+1)*3*STEP))
    if previous and previous.get('depth') and book:
        result['depthChangePct'] = {key: 100*(book[key]/value-1) for key, value in previous['depth'].items() if value}
        result['depthSince'] = stamp(previous['snapshotMs'])
    eligible = []
    for side in SIGNS:
        original = previous.get('plans', {}).get(side)
        plan = None
        if original:
            if '15m' not in frames:
                result['prior'][side] = dict(state='NO_TRADE', reason='缺少15分钟收盘，保留原计划')
                journal['plans'][side] = original
                continue
            checked = review(original, frames['5m'], frames['15m'], now, quote['last'])
            result['prior'][side] = describe(checked)
            if checked['state'] in ACTIVE:
                plan = checked
        if plan is None and not report['missing']:
            plan = propose(side, market['levels'], quote['15m']['atr14'], rules['tick'], now)
        if not plan:
            result['plans'][side] = dict(state='NO_TRADE', veto=['缺少结构价位、交易规则或完整行情'])
            continue
        costs = scenario(plan, report, data, settings, rules)
        costs['veto'].extend(gates(report, side, event))
        if not rules['tick']:
            costs['veto'].append('缺少交易价格精度')
        if plan['state'] == 'TRIGGERED' and not costs['veto']:
            eligible.append(side)
        journal['plans'][side] = plan
        result['plans'][side] = dict(describe(plan), **costs)
    if len(eligible) == 1:
        result.update(state='TRIGGERED', action='做多' if eligible[0] == 'long' else '做空')
    elif not eligible:
        states = [plan['state'] for plan in result['plans'].values() if not plan['veto']]
        if states:
            result['state'] = 'WAITING' if 'WAITING' in states else 'FORMING'
    else:
        result['conflict'] = '双向触发冲突'
    return result, journal


def describe(plan):
    result = dict(plan)
    for field in ('created', 'expires', 'break', 'trigger', 'resolved'):
        if field+'Ms' in result:
            result[field] = stamp(result.pop(field+'Ms'))
    return result
