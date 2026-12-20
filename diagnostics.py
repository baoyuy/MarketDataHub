"""Observed quality, never an estimate of the fraction of all exchange events captured."""

import json

import stream_quality
import telemetry
from storage import DAY, DERIVATIVES, event_day, watchlist


def _coverage(db, symbol, first, last):
    candles, series = [0, 0], [0, 0]
    days = 0
    for payload, in db.execute('''SELECT payload FROM coverage_days JOIN calendar_audits USING(day,updated)
                                   WHERE day BETWEEN ? AND ?''', (first,last)):
        seen = False
        for row in json.loads(payload):
            if row['symbol'] != symbol or not row.get('expected') or row.get('missing') is None:
                continue
            totals = series if row['name'] in DERIVATIVES else candles
            totals[0] += row['expected']-row['missing']
            totals[1] += row['expected']
            seen = True
        days += seen
    return candles, series, days


def _origins(db, symbol, first, last):
    fields = ('realtime', 'backfill', 'unknown', 'revised', 'compared', 'matched')
    result = dict.fromkeys(fields, 0)
    result.update(checked=0, reports=0, untracked=0)
    has_proof = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='official_provenance'").fetchone()
    # Pick the last successful job *before* joining its evidence. If an old
    # writer executed it, do not substitute an earlier, possibly stale score.
    join = 'LEFT JOIN official_provenance p ON p.job=j.id' if has_proof else ''
    columns = ','.join('p.'+k for k in fields) if has_proof else 'NULL'
    for checked, *values in db.execute(f'''SELECT j.checked,{columns} FROM official_jobs j {join}
            WHERE j.id IN (SELECT max(id) FROM official_jobs WHERE day BETWEEN ? AND ?
                AND symbol=? AND state='done' GROUP BY day,market)''', (first,last,symbol)):
        if values[0] is None or sum(values[:3]) != checked:
            result['untracked'] += 1
            continue
        result['checked'] += checked
        result['reports'] += 1
        for key, value in zip(fields,values):
            result[key] += value
    return result


def _agreement(db, symbol, first, last):
    origins = _origins(db, symbol, first, last)
    return origins['matched'], origins['compared']


def _stability(db, symbol, now):
    beat = db.execute('SELECT since,observed FROM stream_watch WHERE symbol=?', (symbol,)).fetchone()
    if not beat or not -5000 <= now-beat[1] <= 30_000:
        return 0, 0
    end = min(now,beat[1])
    proof = dict(db.execute('SELECT channel,started FROM channel_evidence WHERE symbol=? AND since=?',
                            (symbol,beat[0])))
    # Coalesce interruptions within each transport. Trade ID jumps are a
    # separate signal. Do not let unbounded churn monopolize a Web reader.
    loss = observed = 0
    for channel in stream_quality.CHANNELS:
        start = max(now-DAY, beat[0], proof.get(channel,end))
        if start >= end:
            continue
        observed += end-start
        outages = db.execute('''SELECT started,ended FROM stream_interruptions WHERE symbol=? AND channel=?
            AND ended>? AND started<? LIMIT 4097''', (symbol,channel,start,end)).fetchall()
        if len(outages) > 4096:
            return 0, 0
        outages.extend(db.execute('''SELECT started,? FROM stream_interruptions WHERE symbol=? AND channel=?
                                      AND ended IS NULL AND started<?''', (end,symbol,channel,end)))
        cursor = start
        for a,b in sorted(outages):
            loss += max(0, min(b,end)-max(cursor,a))
            cursor = max(cursor,b)
    return observed-loss, observed


def report(db, now, symbol, hours):
    data = telemetry.status(db, now, symbol, hours)
    data.update(score=None, weight=0, measures=[], days=0)
    if not data['ready'] or db.execute('''SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN
            ('scrub_observations','channel_evidence','calendar_audits','official_jobs')''').fetchone() != (4,):
        data['ready'] = False
        return data
    if symbol not in watchlist(db, now):
        raise ValueError('请选择当前关注的币种。')
    first, last = event_day(now-7*DAY), event_day(now-DAY)
    candles, stats, data['days'] = _coverage(db, symbol, first, last)
    origins = data['origins'] = _origins(db, symbol, first, last)
    flow = telemetry.evidence(db, now, symbol)
    up = _stability(db, symbol, now)
    checks, failed = db.execute('''SELECT coalesce(sum(checks),0),coalesce(sum(failed),0)
                                  FROM scrub_observations WHERE symbol=? AND day BETWEEN ? AND ?''',
                                (symbol, now//DAY-6, now//DAY)).fetchone()
    total = 0
    for label, weight, unit, pair in (
        ('收盘覆盖',25,'格',candles),
        ('成交相邻',20,'对',(flow['tradeContinuous'], flow['tradePairs'])),
        ('连接稳定',15,'通道毫秒',up),
        ('接收 ≤ 1 秒',10,'条',(flow['timely'],flow['received'])),
        ('衍生品覆盖',10,'格',stats),
        ('官方独立一致',10,'根',(origins['matched'], origins['compared'])),
        ('分片巡检',10,'片次',(checks-failed,checks)),
    ):
        good, count = pair
        value = None
        if count and 0 <= good <= count:
            value = 100*good/count
            total += weight*value
            data['weight'] += weight
        data['measures'].append(dict(label=label, weight=weight, unit=unit, value=value, good=good, count=count))
    if data['weight']:
        data['score'] = round(total/data['weight'], 2)
    return data
