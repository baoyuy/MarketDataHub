"""Settle frozen forecasts and eligible plans using only completed public candles."""

import math
import subprocess

from indicators import MINUTE, stamp, validate_bars
from market import HOUR
from risk import evaluate
from signals import MIN_R, SIGNS, STEP


class CandleHistory:
    def __init__(self, bars, now, fetch):
        self.end = now//STEP*STEP
        self.bars = {bar[6]+1: bar for bar in bars if bar[6] < self.end}
        self.fetch = fetch
        self.remaining = 6
        self.warning = None

    def load(self, width, start, end):
        if not self.remaining:
            self.warning = self.warning or '本轮补查已达上限，下次继续验证'
            return []
        self.remaining -= 1
        try:
            rows = self.fetch('5m' if width == STEP else '1m', start, end)
            if len(rows)*width != end-start:
                raise ValueError('历史 K 线不完整')
            return validate_bars(rows, width, end)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, IndexError, KeyError) as error:
            self.warning = f'公开历史 K 线无法核实，未判胜负：{error}'
            self.remaining = 0
            return []

    def candle(self, end):
        if end > self.end:
            return None
        if end not in self.bars:
            rows = self.load(STEP, end-STEP, min(end+499*STEP, self.end))
            self.bars.update((bar[6]+1, bar) for bar in rows)
        return self.bars.get(end)


def settle(item, history):
    bar = history.candle(item['dueMs'])
    if bar is None:
        return None
    return classify(item, float(bar[4]))


def classify(item, price):
    if type(price) not in (float, int) or not 0 < price < math.inf:
        raise ValueError('验证收盘价无效')
    actual = '上涨' if price > item['upper'] else '下跌' if price < item['lower'] else '震荡'
    return dict(dueMs=item['dueMs'], close=price, actual=actual, correct=actual == item['direction'])


def freeze_trial(record, report, journal):
    main = record['mainPlan']
    if main['action'] == '观望':
        return
    side, issued = main['side'], record['snapshotMs']
    plan = journal['plans'][side]
    start = (issued//STEP+1)*STEP
    funding = report['funding']
    count = math.ceil(report['assumptions']['holdHours']*HOUR/STEP)
    record['trial'] = dict(key=f"{side}-{plan['triggerMs']}", startMs=start, endMs=start+count*STEP,
                           nextFundingMs=funding['nextMs'], intervalHours=funding['intervalHours'],
                           costs=report['decision']['plans'][side]['risk']['assumptions'])


def touch(bar, sign, target, stop):
    opening, high, low = map(float, bar[1:4])
    if sign*(opening-stop) <= 0:
        return 'STOP', opening
    if sign*(opening-target) >= 0:
        return 'TARGET', target
    gain = high >= target if sign > 0 else low <= target
    loss = low <= stop if sign > 0 else high >= stop
    if gain and loss:
        return 'UNCERTAIN', None
    if gain:
        return 'TARGET', target
    if loss:
        return 'STOP', stop
    return None, None


def settle_trial(record, history):
    trial, plan = record['trial'], record['mainPlan']
    start, end = trial['startMs'], trial['endMs']
    side = plan['side']
    sign, target, stop = SIGNS[side], plan['targets'][0], plan['stop']
    costs = trial['costs']
    first = history.candle(start+STEP)
    if first is None:
        return None
    entry = float(first[1])
    if not (plan['entryBand'][0] <= entry <= plan['entryBand'][1] and sign*(target-entry) > 0):
        return dict(state='SKIPPED', reason='下一完整5分钟开盘已偏离范围')
    risk = evaluate(side, entry, stop, [target], fee_bps=costs['feeBpsPerSide'],
                    slippage_bps=costs['entrySlipBps'], exit_bps=costs['exitSlipBps'],
                    funding_pct=costs['ratePct'], settlements=costs['settlements'])
    if risk['net'][0]['rewardRisk'] < MIN_R:
        return dict(state='SKIPPED', reason='下一完整5分钟开盘净盈亏比不足')
    for boundary in range(start+STEP, min(history.end, end)+1, STEP):
        bar = history.candle(boundary)
        if bar is None:
            return None
        state, price = touch(bar, sign, target, stop)
        if state == 'UNCERTAIN':
            minutes = history.load(MINUTE, boundary-STEP, boundary)
            if not minutes:
                return None
            if (max(float(row[2]) for row in minutes) != float(bar[2]) or
                    min(float(row[3]) for row in minutes) != float(bar[3])):
                return dict(state='UNCERTAIN', reason='1分钟与5分钟高低不一致')
            for minute in minutes:
                state, price = touch(minute, sign, target, stop)
                if state:
                    boundary = minute[6]+1
                    break
            if state == 'UNCERTAIN':
                return dict(state=state, reason='同一分钟触及目标和止损，无法排序', end=stamp(boundary))
        if not state and boundary == end:
            state, price = 'TIMEOUT', float(bar[4])
        if state:
            fee = (entry*(costs['feeBpsPerSide']+costs['entrySlipBps'])+
                   price*(costs['feeBpsPerSide']+costs['exitSlipBps']))/10000
            interval = trial['intervalHours']*HOUR
            settlements = (boundary-trial['nextFundingMs'])//interval-(start-trial['nextFundingMs'])//interval
            fee += entry*max(0, sign*costs['ratePct'])*settlements/100
            net = sign*(price-entry)-fee
            return dict(state=state, entry=entry, exit=price, end=stamp(boundary), cost=fee,
                        netR=net/risk['lossPerUnit'], netPct=100*net/entry)
    return None
