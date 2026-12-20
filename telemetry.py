"""Bounded per-symbol WS histograms, published with the existing batch transaction."""

import json
from bisect import bisect_left
from collections import defaultdict


HOUR = 3_600_000
SLOTS = 168
# Nearest-rank quantiles are reported as conservative upper bounds. The final
# bucket uses the observed maximum instead of an artificial infinity sentinel.
BOUNDS = (0, 1, 2, 4, 6, 8, 10, 15, 20, 30, 40, 50, 75, 100, 150, 200, 250, 350, 500,
          750, 1000, 1500, 2000, 3000, 5000, 7500, 10000, 15000, 30000, 60000,
          120000, 300000, 600000, 1800000, 3600000)
WIDTH = len(BOUNDS)+1
PHASES = ('receive', 'process', 'archive')
TOTALS = ('events', 'pairs', 'adjacent', 'reconnects', 'received', 'timely')
PEAKS = tuple('peak_'+phase for phase in PHASES)
BINS = tuple(f'{phase}_{i}' for phase in PHASES for i in range(WIDTH))
COLUMNS = TOTALS+PEAKS+BINS
# One UPSERT per symbol per batch, not per event or per histogram bucket.
# All identifiers here come from constants; old replays cannot evict a newer hour.
_updates = []
for _field in COLUMNS:
    _base = f'CASE WHEN hour=excluded.hour THEN {_field} ELSE 0 END'
    _updates.append(f'{_field}=max({_base},excluded.{_field})' if _field in PEAKS else
                    f'{_field}={_base}+excluded.{_field}')
_UPSERT = f'''INSERT INTO telemetry_hours VALUES({','.join('?' for _ in range(3+len(COLUMNS)))})
    ON CONFLICT(symbol,slot) DO UPDATE SET hour=excluded.hour,{','.join(_updates)}
    WHERE excluded.hour>=hour'''


def initialize(db):
    db.executescript(f'''
        CREATE TABLE IF NOT EXISTS telemetry_hours(
            symbol TEXT, slot INTEGER, hour INTEGER NOT NULL,
            {','.join(name+' INTEGER NOT NULL' for name in COLUMNS)},
            PRIMARY KEY(symbol, slot)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS telemetry_expiry ON telemetry_hours(hour);
    ''')


def expire(db, now):
    # Retire inactive symbols too. Limit work under the collector's writer lock.
    db.execute('''DELETE FROM telemetry_hours WHERE (symbol,slot) IN (
        SELECT symbol,slot FROM telemetry_hours WHERE hour<=? ORDER BY hour LIMIT 512)''',
               (now//HOUR-SLOTS,))


def _empty():
    return [0]*len(COLUMNS)


def _measure(row, phase, delay):
    if not 0 <= delay < 10**13:
        return False
    row[len(TOTALS)+len(PEAKS)+phase*WIDTH+bisect_left(BOUNDS, delay)] += 1
    peak = len(TOTALS)+phase
    if delay > row[peak]:
        row[peak] = delay
    return True


class Batch:
    def __init__(self):
        self.rows = defaultdict(_empty)

    def arrival(self, symbol, received, event_time, now):
        row = self.rows[symbol]
        row[0] += 1
        if event_time is not None and _measure(row, 0, received-event_time):
            row[4] += 1
            row[5] += received-event_time <= 1000
        _measure(row, 1, now-received)

    def transition(self, symbol, adjacent):
        if adjacent is not None:
            row = self.rows[symbol]
            row[1] += 1
            row[2] += int(adjacent)

    def archived(self, symbol, delay):
        _measure(self.rows[symbol], 2, delay)

    def record(self, db, now):
        if self.rows:
            hour = now//HOUR
            db.executemany(_UPSERT, ((symbol, hour % SLOTS, hour, *row) for symbol, row in self.rows.items()))


def reconnect(db, symbol, stamp):
    # Called only when a recorded interruption is actually closed by link-up.
    batch = Batch()
    batch.rows[symbol][3] = 1
    batch.record(db, stamp)


def _ready(db):
    return bool(db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_hours'").fetchone())


def _counts(row):
    events, pairs, adjacent, reconnects, received, timely = row[:len(TOTALS)]
    return dict(events=events or None, tradePairs=pairs, tradeContinuous=adjacent,
                reconnects=reconnects if events or reconnects else None, received=received, timely=timely)


def evidence(db, now, symbol):
    """Small rolling quality-score input; no histogram decoding or per-event scan."""
    totals = _empty()
    if _ready(db):
        hour = now//HOUR
        fields = ','.join(f'coalesce(sum({key}),0)' for key in TOTALS)
        totals = db.execute(f'''SELECT {fields} FROM telemetry_hours
            WHERE symbol=? AND hour BETWEEN ? AND ?''', (symbol, hour-23, hour)).fetchone()
    return _counts(totals)


def _distribution(row, phase):
    first = len(TOTALS)+len(PEAKS)+phase*WIDTH
    buckets = row[first:first+WIDTH]
    peak = row[len(TOTALS)+phase]
    count = sum(buckets)
    result = dict(count=count, p50=None, p95=None, p99=None)
    if count:
        seen = 0
        for bound, n in zip((*BOUNDS, peak), buckets):
            seen += n
            for percentage in (50, 95, 99):
                key = f'p{percentage}'
                if result[key] is None and seen*100 >= count*percentage:
                    result[key] = min(bound, peak)
            if result['p99'] is not None:
                break
    return result


def _point(row, start, end, covered):
    point = _counts(row)
    del point['received']
    seconds = (end-start)/1000
    point.update(t=start, rateSeconds=seconds, coveredHours=covered,
                 rate=point['events']/seconds if seconds and point['events'] else None)
    for phase, name in enumerate(PHASES):
        point[name] = _distribution(row, phase)
    return point


def _clock(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='latest'").fetchone():
        return None
    row = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name='clock'").fetchone()
    if row:
        try:
            offset = json.loads(row[1])['offset']
        except (TypeError, ValueError, KeyError, RecursionError):
            return None
        if type(row[0]) is int and type(offset) is int:
            return dict(at=row[0], offsetMs=offset, fresh=0 <= now-row[0] <= 120000,
                        method='交易所时间 − 本机请求中点')


def status(db, now, symbol, hours):
    from storage import SYMBOL
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol) or type(hours) is not int or hours not in (24, SLOTS):
        raise ValueError('请选择有效币种和 24 或 168 个自然小时。')
    ready = _ready(db)
    hour = now//HOUR
    first = hour-hours+1
    rows = {}
    if ready:
        for data in db.execute('''SELECT * FROM telemetry_hours WHERE symbol=? AND hour BETWEEN ? AND ?''',
                               (symbol, first, hour)):
            rows[data[2]] = data[3:]
    merged, trend, covered = _empty(), [], 0
    for h in range(first, hour+1):
        row = rows.get(h)
        if row:
            for i, value in enumerate(row):
                if len(TOTALS) <= i < len(TOTALS)+len(PEAKS):
                    merged[i] = max(merged[i], value)
                else:
                    merged[i] += value
        else:
            row = _empty()
        observed = int(row[0] > 0)
        covered += observed
        trend.append(_point(row, h*HOUR, min((h+1)*HOUR, now), observed))
    clock = _clock(db, now) if db is not None else None
    return dict(ready=ready, symbol=symbol, hours=hours, start=first*HOUR, end=now, trend=trend,
                summary=_point(merged, first*HOUR, now, covered), clock=clock,
                clockAt=clock['at'] if clock else None,
                clockOffsetMs=clock['offsetMs'] if clock and clock['fresh'] else None)
