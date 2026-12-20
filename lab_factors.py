"""Point-in-time research inputs. Read bounded SQLite samples under the caller's snapshot."""

import json
import math
from bisect import bisect_left
from collections import defaultdict

import warehouse
from lab_inputs import load_bars
from research import _number
from storage import CORE, WIDTH


OI = 'openInterestHist'
RATIOS = {'全市场账户比偏离': 'globalLongShortAccountRatio', '大户账户比偏离': 'topLongShortAccountRatio',
          '大户持仓比偏离': 'topLongShortPositionRatio'}
FUNDING = 'fundingRate'
FIVE = WIDTH['5m']
MAX_REVISIONS = 131072  # Across all five revisable inputs for one request.
MAX_CHAIN = 128
NAMES = ('持仓量变化率', '6 根 CVD', '结算费率偏离', *RATIOS,
         '期现基差率', '盘口失衡', '强平快照净额', 'BTC 收益相关', '6 根波动率')


def _decode(raw, symbol, name, stamp, bucket):
    try:
        row = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(row, dict) or row.get('symbol', symbol) != symbol:
        return None
    if name == 'depth':
        sampled = row.get('time')
        if type(sampled) is not int or not stamp <= sampled < stamp+bucket:
            return None
        bid, ask = _number(row.get('bids')), _number(row.get('asks'))
        return (bid-ask)/(bid+ask) if bid and ask else None
    actual = row.get('fundingTime' if name == FUNDING else 'timestamp', stamp)
    if type(actual) is not int or actual != stamp:
        return None
    if name == FUNDING:
        return _number(row.get('fundingRate'), signed=True)
    return _number(row.get('sumOpenInterest' if name == OI else 'longShortRatio'))


def _rows(db, config, name, bucket, versions):
    start, end, step = config['start'], config['end'], config['step']
    join, receipt, head = '', 'NULL', 'NULL'
    if config['mode'] == 'asof':
        join = 'LEFT JOIN series_receipts r USING(symbol,name,observed)'
        receipt = "CASE WHEN typeof(r.received)='integer' THEN r.received END"
        if versions and name != 'depth':
            join += ' LEFT JOIN series_heads h USING(symbol,name,observed)'
            head = 'h.revision'
    query = f'''SELECT s.observed, CASE WHEN length(CAST(s.payload AS BLOB))<=4096
                THEN CAST(s.payload AS BLOB) END, {receipt}, {head} FROM series s {join}
                WHERE s.symbol=? AND s.name=? AND '''
    pair = config['symbol'], name
    if name == FUNDING:
        # Irregular settlements (including millisecond offsets), not an assumed 8h grid.
        rows = db.execute(query+'s.observed>=? AND s.observed<? ORDER BY s.observed LIMIT 4097',
                          (*pair, start, end))
        for index, row in enumerate(rows):
            if index >= 4096:
                raise ValueError('结算费率记录过多，请检查数据或缩短回测区间。')
            yield row
        return
    # Probe the exact terminal bucket by primary key. In particular never walk a
    # full day of 5-second depth just to retain one sample per signal candle.
    stamps = range(start+step-bucket, end, step)
    for i in range(0, len(stamps), 512):
        keys = stamps[i:i+512]
        marks = ','.join('?' for _ in keys)
        yield from db.execute(query+f's.observed IN ({marks}) ORDER BY s.observed', (*pair, *keys))


def _versions(db, symbol, name, stamp, head, raw, received, value, budget):
    """Walk only linked corrections by rowid; never resurrect a detached chain."""
    chain = [(value, received)]
    while head is not None:
        if not budget or len(chain) > MAX_CHAIN:
            raise ValueError('统计序列修订过多，请缩短回测区间或核查数据。')
        budget -= 1
        if type(head) is not int or head <= 0 or raw is None or type(received) is not int:
            return (), budget
        row = db.execute('''SELECT l.prior_revision, l.prior_received,
                    CASE WHEN length(CAST(r.previous AS BLOB))<=4096 THEN CAST(r.previous AS BLOB) END
                FROM series_links l JOIN series_revisions r ON r.id=l.revision
                WHERE l.revision=? AND r.symbol=? AND r.name=? AND r.observed=? AND r.received=?
                    AND CAST(r.payload AS BLOB)=?''', (head, symbol, name, stamp, received, raw)).fetchone()
        if row is None:
            return (), budget
        prev, earlier, raw = row
        if (type(earlier) is not int or not max(1, stamp-5000) <= earlier <= received or
                prev is not None and (type(prev) is not int or prev >= head)):
            return (), budget
        # An invalid row is a barrier at its own time, not a reason to choose
        # the last parseable value before it. Equal times retain write order.
        chain.append((_decode(raw, symbol, name, stamp, FIVE), earlier))
        head, received = prev, earlier
    return tuple(chain), budget


def _liquidations(db, config, digest):
    # The small alert tape is a sample, not an archive or proof of no trades.
    # No local receipt is retained in this cache, so it cannot be used as of a cutoff.
    groups = defaultdict(list)
    rows = db.execute('''SELECT stamp,side,value FROM (
        SELECT symbol,market,stamp,side,value FROM alert_tape WHERE kind='liquidation' ORDER BY id DESC LIMIT 5000
        ) WHERE symbol=? AND market='futures' AND stamp>=? AND stamp<? ORDER BY stamp,side,value''',
                      (config['symbol'], config['start'], config['end']))
    step = config['step']
    for stamp, side, value in rows:
        value = _number(value)
        if type(stamp) is not int or side not in ('short', 'long') or not value:
            continue
        digest.update(f'liquidation:{stamp}:{side}:{value}\n'.encode())
        groups[stamp//step*step].append(value if side == 'short' else -value)
    return {stamp: math.fsum(values) for stamp, values in groups.items()}


def _centered_returns(bars):
    moves = [(b.close-a.close)/a.close for a, b in zip(bars, bars[1:])]
    mean = math.fsum(moves)/len(moves)
    return [x-mean for x in moves] if min(moves) != max(moves) else [0.0]*len(moves)


class _Context:
    def __init__(self, config):
        self.step = config['step']
        self.bucket = 5000 if config['symbol'] in CORE else 15000
        self.asof = config['mode'] == 'asof'
        self.series = {name: {} for name in (OI, *RATIOS.values(), 'depth', FUNDING)}
        self.versions = {}
        self.settlements = []
        self.forced = {}
        self.archive = {}
        self.index = None
        self.spot = self.btc = None

    def recorded(self, t, kind, cutoff):
        row = self.archive.get(t)
        received = row and row.get(kind+'Received')
        if type(received) is not int or received < max(1, t-5000) or (self.asof and received >= cutoff):
            return None
        return row

    def coverage(self, start, end):
        summary = {}
        for kind in ('depth', 'force', 'trade'):
            observed = [t for t, row in self.archive.items() if start <= t < end and row[kind+'Received'] is not None]
            summary[kind] = dict(count=len(observed), first=min(observed,default=None), last=max(observed,default=None))
        return summary

    def _get(self, name, stamp, cutoff):
        chain = self.versions.get((name, stamp))
        if chain is not None:
            return next((v for v, t in chain if t < cutoff), None)
        sample = self.series[name].get(stamp)
        if sample is None:
            return None
        value, received = sample
        # Allow the same 5 s of host clock skew as the collector, not a
        # seconds-vs-milliseconds timestamp that would prove every sample early.
        if self.asof and (type(received) is not int or not max(1, stamp-5000) <= received < cutoff):
            return None
        return value

    def values(self, window, cutoff, segment_start):
        result = dict.fromkeys(NAMES)
        if (len(window) != 7 or window[0].t < segment_start or window[-1].t+self.step > cutoff
                or any(b.t-a.t != self.step for a, b in zip(window, window[1:]))):
            return result
        bar = window[-1]
        # A delayed decision may allow a receipt to arrive, not a newer market observation.
        end = bar.t+self.step
        tick = end-FIVE
        oi = self._get(OI, tick, cutoff)
        previous = self._get(OI, tick-self.step, cutoff)
        if oi is not None and previous:
            result['持仓量变化率'] = (oi-previous)/previous
        for label, name in RATIOS.items():
            ratio = self._get(name, tick, cutoff)
            if ratio is not None:
                result[label] = ratio-1
        result['盘口失衡'] = self._get('depth', end-self.bucket, cutoff)
        # The hot depth bucket and archive are observations of the same book.
        # Never sum the rolling alert tape and archived liquidation events.
        depth = self.recorded(bar.t, 'depth', cutoff)
        if result['盘口失衡'] is None and depth is not None and depth['depthReceived'] >= end-self.bucket-5000:
            result['盘口失衡'] = depth['imbalance']
        forced = self.recorded(bar.t, 'force', cutoff)
        result['强平快照净额'] = (forced['shortUsd']-forced['longUsd'] if forced is not None else self.forced.get(bar.t))
        if all(item.flow is not None and item.quote is not None for item in window[1:]):
            net = math.fsum(item.flow*item.quote for item in window[1:])
            amount = math.fsum(item.quote for item in window[1:])
            # Decimal exchange amounts pass through subtraction, division and
            # multiplication. Cancellation dust must not become a full vote.
            result['6 根 CVD'] = 0. if abs(net) <= 1e-15*amount else net

        i = bisect_left(self.settlements, end)-1
        if i >= 1 and self.settlements[i] >= bar.t and self.settlements[i-1] >= segment_start:
            current = self._get(FUNDING, self.settlements[i], cutoff)
            prior = self._get(FUNDING, self.settlements[i-1], cutoff)
            if current is not None and prior is not None:
                result['结算费率偏离'] = current-prior
        if self.spot is not None:
            spot = self.spot.at(tick, cutoff)
            if spot is not None:
                result['期现基差率'] = (bar.close-spot.close)/spot.close
        centered = _centered_returns(window)
        norm = math.hypot(*centered)
        result['6 根波动率'] = norm/math.sqrt(len(centered))
        if self.btc is not None and norm:
            other = [self.btc.at(item.t, cutoff) for item in window]
            if None not in other:
                btc = _centered_returns(other)
                scale = math.hypot(*btc)
                if scale:
                    corr = math.fsum(x/norm*(y/scale) for x, y in zip(centered, btc))
                    result['BTC 收益相关'] = max(-1.0, min(1.0, corr))
        return result


def load(db, config, digest, *, benchmark=None, revision_budget=None):
    """Load once for both samples. Never end the caller's read transaction."""
    ctx = _Context(config)
    ctx.remaining = MAX_REVISIONS if revision_budget is None else revision_budget
    if db is None:
        return ctx
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'warehouse_state' in tables:
        ctx.index = warehouse.status(db, config['end'])['state']
        ctx.archive = warehouse.features(db, config['symbol'], config['start'], config['end'], config['step'])
        for t in sorted(ctx.archive):
            digest.update(f'archive:{t}:{ctx.archive[t]}\n'.encode())
    if 'series' in tables and (not ctx.asof or 'series_receipts' in tables):
        linked = {'series_heads','series_links','series_revisions'} <= tables
        for name, samples in ctx.series.items():
            bucket = ctx.bucket if name == 'depth' else FIVE
            for stamp, raw, received, head in _rows(db, config, name, bucket, linked):
                if type(stamp) is not int:
                    continue
                value = _decode(raw, config['symbol'], name, stamp, bucket)
                if head is not None:
                    chain, ctx.remaining = _versions(db, config['symbol'], name, stamp, head, raw, received, value, ctx.remaining)
                    ctx.versions[name, stamp] = chain
                    digest.update(f'proof:{name}:{stamp}:{chain}\n'.encode())
                # Keep even an unusable settlement as a barrier to skipping back to an older one.
                if value is None and name != FUNDING:
                    continue
                samples[stamp] = value, received
                digest.update(f'series:{name}:{stamp}:{value}:{received}\n'.encode())
        ctx.settlements = list(ctx.series[FUNDING])
    if 'alert_tape' in tables and not ctx.asof:
        ctx.forced = _liquidations(db, config, digest)
    if 'candles' in tables:
        symbol = config['symbol']
        ctx.spot = load_bars(db, config, symbol, 'spot_5m', digest)
        if symbol != 'BTCUSDT':
            ctx.btc = benchmark or load_bars(db, config, 'BTCUSDT', config['frame'], digest)
    return ctx
