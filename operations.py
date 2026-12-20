"""Collector-side integrity snapshots and lightweight, read-only operator warnings."""

import json
import logging
from contextlib import closing

import archive_metrics
import capacity as disk_capacity
import maintenance
import scrub
import series_quality
import stream_quality
from storage import (DATA, DAY, DERIVATIVES, MINUTE, database, encode, event_day,
                     now_ms, put, watchlist)


def daily(db, now):
    # Report the previous UTC day as observed at the first audit after 00:05.
    # Do not assume that the watchlist was active for all 24 hours.
    end = (now-5*MINUTE)//DAY*DAY
    day = event_day(end-DAY)
    if db.execute('SELECT 1 FROM integrity_days WHERE day=?', (day,)).fetchone():
        return
    report = []
    for symbol in watchlist(db, now):
        for key in ('1m', '5m', 'spot_1m', 'spot_5m', *DERIVATIVES):
            is_stat = key in DERIVATIVES
            width = MINUTE if key.endswith('1m') else 5*MINUTE
            table, field, timestamp = (('series', 'name', 'observed') if is_stat
                                       else ('candles', 'frame', 'opened'))
            count, first, last = db.execute(f'''SELECT count(*),min({timestamp}),max({timestamp})
                FROM {table} WHERE symbol=? AND {field}=? AND {timestamp}>=? AND {timestamp}<?''',
                (symbol, key, end-DAY, end)).fetchone()
            holes = max(0, (last-first)//width + 1-count) if count else None
            report.append(dict(symbol=symbol, name=key, count=count, holes=holes, first=first, last=last))
    with db:
        db.execute('INSERT OR IGNORE INTO integrity_days VALUES(?,?,?)', (day, now, encode(report)))


def sample(db, now, backlog):
    streams = stream_quality.status(db, now)
    series = series_quality.status(db, now)
    # Backfilled trades can carry old event timestamps. Measure queue lag by
    # receipt, using the FIFO head; never interpret the candle open as receipt.
    head = db.execute('SELECT received FROM raw_events ORDER BY id LIMIT 1').fetchone()
    age = max(0, (now-head[0])//1000) if head else 0
    backlog.append(age)
    del backlog[:-5]
    growing = len(backlog) == 5 and age >= 60 and all(a < b for a, b in zip(backlog, backlog[1:]))
    with db:
        put(db, '', 'integrity', now, dict(streams=streams, series=series, queueAge=age, growing=growing))
    daily(db, now)


def run(stop):
    backlog = []
    with closing(database()) as db:
        while not stop.is_set():
            try:
                sample(db, now_ms(), backlog)
                maintenance.sample(db, DATA, now_ms())
                disk_capacity.sample(db, DATA, now_ms())
            except Exception:
                db.rollback()
                logging.exception('integrity audit failed')
            stop.wait(15)


def reports(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='integrity_days'").fetchone():
        return dict(days=[], intake=[])
    days = [dict(day=day, generated=stamp, rows=json.loads(payload)) for day, stamp, payload in
            db.execute('SELECT day,generated,payload FROM integrity_days ORDER BY day DESC LIMIT 7')]
    # Pre-aggregate in SQL; avoid returning every (symbol x kind) combination
    # for the whole market to the browser every refresh.
    intake = []
    for key in ('symbol', 'kind'):
        group = 'symbol' if key == 'symbol' else "market || ':' || kind"
        for day, name, rows, size in db.execute(f'''SELECT day,{group},sum(rows),sum(bytes)
            FROM archive_intake WHERE day>=? GROUP BY day,{group} ORDER BY day DESC,sum(bytes) DESC''',
                                                 (event_day(now-6*DAY),)):
            intake.append(dict(day=day, by=key, name=name, rows=rows, bytes=size))
    return dict(days=days, intake=intake)


def summary(db, data, now, archive, detailed=False, ingest=None):
    if db is None:
        return dict(warnings=[])
    result = {}
    snapshot = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name='integrity'").fetchone()
    if snapshot:
        result = json.loads(snapshot[1])
        result['updated'] = snapshot[0]
    capacity = archive.get('storage') or archive_metrics.capacity(db, data, now)
    merge = archive.get('compaction') or {}
    saved = result['backup'] = maintenance.backup_summary(db, data)
    warnings = []
    if ingest:
        result['ingest'] = ingest
        if ingest.get('stalled'):
            warnings.append('行情接收心跳已过期')
        if ingest.get('blocked'):
            warnings.append('行情批次尚未提交，正在重试')
    if capacity['warning']:
        warnings.append(capacity['warning'])
    forecast = disk_capacity.warning(db, data, now)
    if forecast and forecast not in warnings:
        warnings.append(forecast)
    if scrub.has_faults(db):
        warnings.append('在线归档巡检发现异常，请在系统状态中核对分片')
    if merge.get('error') or merge.get('state') == 'blocked':
        warnings.append('分片合并受阻')
    if archive.get('error') or (archive.get('ageSec') or 0) > 30:
        warnings.append('归档异常或心跳已过期')
    if saved['state'] == 'error':
        warnings.append('最近一次备份失败')
    if snapshot and now-snapshot[0] > 90_000:
        warnings.append('完整性监测已过期')
    if result.get('growing') or result.get('queueAge', 0) > 300:
        warnings.append('归档队列积压')
    if result.get('streams', {}).get('open'):
        warnings.append('存在未恢复的行情连接')
    if result.get('series', {}).get('activeMissing'):
        warnings.append('衍生品统计有待修补缺口')
    if detailed:
        result.update(reports(db, now))
        return dict(result, warnings=warnings)
    return dict(warnings=warnings)
