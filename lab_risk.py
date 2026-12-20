"""Observed futures settlements and per-sample risk diagnostics. No live inputs."""

import json
import math
from bisect import bisect_right
from collections import Counter

from research import _number


MAX_SETTLEMENTS = 4096  # More than 90 days at hourly settlement frequency.
REGIMES = ('上行趋势', '下行趋势', '震荡')


def _settlement(symbol, ts, raw):
    try:
        row = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return 'invalid', None, None
    if (type(ts) is not int or not isinstance(row, dict) or row.get('symbol', symbol) != symbol or
            type(row.get('fundingTime', ts)) is not int or row.get('fundingTime', ts) != ts):
        return 'invalid', None, None
    rate = _number(row.get('fundingRate'), signed=True)
    if rate is None:
        return 'invalid', None, None
    if row.get('markPrice') in (None, ''):
        return 'missingMark', rate, None
    mark = _number(row['markPrice'])
    if not mark:
        return 'invalid', None, None
    return 'applied', rate, mark


def _state(enabled, applied, incomplete):
    if not enabled:
        return 'off'
    if not applied:
        return 'unknown'
    return 'partial' if incomplete else 'observed'


class _Funding:
    def __init__(self, enabled, rows):
        self.enabled = enabled
        self.rows = rows
        self.times = [row[0] for row in rows]

    def cost(self, entry_ms, exit_ms, entry_price):
        # An opening fill exactly on a settlement does not qualify. A closing
        # fill at the same timestamp as a settlement does. Never impute a rate.
        first = bisect_right(self.times, entry_ms)
        last = bisect_right(self.times, exit_ms)
        payments = []
        missing = invalid = 0
        for ts, kind, rate, mark in self.rows[first:last]:
            if kind == 'applied':
                payments.append((ts, rate*mark/entry_price))
            elif kind == 'missingMark':
                missing += 1
            else:
                invalid += 1
        return dict(longCost=math.fsum(value for _, value in payments), observed=last-first,
                    applied=len(payments), missingMark=missing, invalid=invalid,
                    state=_state(self.enabled, len(payments), missing or invalid), _payments=payments)


def load(db, config, digest):
    """Load within the caller's read snapshot. Do not commit or release it here."""
    enabled = config['funding'] == 'observed'
    digest.update(b'funding:observed\n' if enabled else b'funding:off\n')
    if not enabled or db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='series'").fetchone():
        return _Funding(enabled, [])
    symbol = config['symbol']
    rows = []
    for ts, raw in db.execute('''SELECT observed, CASE WHEN length(CAST(payload AS BLOB))<=4096
            THEN CAST(payload AS BLOB) END
            FROM series WHERE symbol=? AND name='fundingRate' AND observed>=? AND observed<?
            ORDER BY observed LIMIT ?''', (symbol, config['start'], config['end'], MAX_SETTLEMENTS+1)):
        if len(rows) == MAX_SETTLEMENTS:
            raise ValueError('资金费记录超出区间上限，请核查数据或缩短回测时间。')
        record = (ts, *_settlement(symbol, ts, raw))
        rows.append(record)
        digest.update((json.dumps(record, separators=(',', ':'), allow_nan=False)+'\n').encode())
    return _Funding(True, rows)


def _regime(window):
    # Directional efficiency uses completed signal bars only, independent of
    # side and of everything that happens in the following holding window.
    move = window[-1].close-window[0].close
    path = math.fsum(abs(b.close-a.close) for a, b in zip(window, window[1:]))
    if not path or abs(move)/path < 0.6:
        return '震荡'
    return '上行趋势' if move > 0 else '下行趋势'


def _ratio(numerator, denominator):
    if denominator:
        value = numerator/denominator
        if math.isfinite(value):
            return value
    return None


class Risk:
    """One accumulator per independent sample; never based on the chart subsample."""

    def __init__(self, funding='observed'):
        self.enabled = funding == 'observed'
        self.peak = 1.0
        self.mae = self.mfe = self.drawdown = 0.0
        self.streak = self.max_streak = 0
        self.returns = []
        self.pnl = []
        self.groups = {name: [] for name in REGIMES}
        self.fees = []
        self.funding = Counter()

    def add(self, window, held, direction, net_return, net_before, unit_cost, funding_detail):
        entry = held[0].open
        high, low = max(bar.high for bar in held), min(bar.low for bar in held)
        down, up = (entry-low)/entry, (high-entry)/entry
        mae, mfe = (down, up) if direction > 0 else (up, down)
        # Only compare with previously realized peaks. The order of high and
        # low (and an in-bar settlement relative to either) is not observable.
        realized = max(-1.0, net_return)
        worst = realized
        payments = iter(funding_detail.get('_payments', ()))
        payment = next(payments, None)
        paid = 0.0
        for bar in held:
            while payment and payment[0] <= bar.t:
                paid += direction*payment[1]
                payment = next(payments, None)
            adverse = bar.low if direction > 0 else bar.high
            worst = min(worst, direction*(adverse-entry)/entry-unit_cost-paid)
        trough = net_before*max(0.0, 1+worst)
        drawdown = max(0.0, (self.peak-trough)/self.peak)
        pnl = net_before*realized
        payment_cost = direction*funding_detail['longCost']
        fee = net_before*payment_cost
        if max(abs(pnl), abs(fee)) > 1e281:
            raise ValueError('回测风险数值超出计算范围，请核实历史行情或缩短区间。')
        self.peak = max(self.peak, net_before*(1+realized))
        self.mae, self.mfe = max(self.mae, mae), max(self.mfe, mfe)
        self.drawdown = max(self.drawdown, drawdown)
        self.streak = self.streak+1 if realized < 0 else 0
        self.max_streak = max(self.max_streak, self.streak)
        self.returns.append(realized)
        self.pnl.append(pnl)
        regime = _regime(window)
        self.groups[regime].append((realized, pnl))
        self.enabled = funding_detail['state'] != 'off'
        for key in ('observed', 'applied', 'missingMark', 'invalid'):
            self.funding[key] += funding_detail[key]
        self.funding['unknownTrades'] += funding_detail['state'] == 'unknown'
        applied = funding_detail['applied']
        if applied:
            self.fees.append(fee)
        return dict(maePct=100*mae, mfePct=100*mfe, intratradeDrawdownPct=100*drawdown, regime=regime,
                    fundingPct=100*payment_cost if applied else None,
                    fundingState=funding_detail['state'], fundingApplied=applied)

    def summary(self):
        count = len(self.returns)
        sharpe = sortino = None
        if count >= 6:
            mean = math.fsum(self.returns)/count
            if min(self.returns) != max(self.returns):
                deviation = math.hypot(*(x-mean for x in self.returns))/math.sqrt(count-1)
                sharpe = _ratio(mean, deviation)
            downside = math.hypot(*(min(x, 0) for x in self.returns))/math.sqrt(count)
            sortino = _ratio(mean, downside)
        gains = math.fsum(x for x in self.pnl if x > 0)
        losses = -math.fsum(x for x in self.pnl if x < 0)
        regimes = []
        for name, group in self.groups.items():
            if group:
                wins = sum(r > 0 for r, _ in group)
                regimes.append(dict(name=name, count=len(group), wins=wins, winPct=100*wins/len(group),
                                    meanPct=100*math.fsum(r for r, _ in group)/len(group),
                                    netPct=100*math.fsum(pnl for _, pnl in group)))
        funding = {key: self.funding[key] for key in ('observed', 'applied', 'missingMark', 'invalid', 'unknownTrades')}
        incomplete = funding['observed'] != funding['applied'] or funding['unknownTrades']
        funding.update(state=_state(self.enabled, funding['applied'], incomplete),
                       costPct=100*math.fsum(self.fees) if self.fees else None)
        return dict(maxMaePct=100*self.mae if count else None, maxMfePct=100*self.mfe if count else None,
                    intratradeDrawdownPct=100*self.drawdown if count else None,
                    profitFactor=_ratio(gains, losses), sharpe=sharpe, sortino=sortino,
                    maxLossStreak=self.max_streak if count else None, regimes=regimes, funding=funding)
