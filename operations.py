"""Collector-side integrity snapshots and lightweight, read-only operator warnings."""

import json
import logging
from contextlib import closing

import archive_metrics
import capacity as disk_capacity
import gap_jobs
import maintenance
import pressure
import scrub
import series_quality
import stream_quality
from storage import (DATA, DAY, DERIVATIVES, MINUTE, database, encode, event_day,
                     now_ms, put, watchlist)


def initialize(db):
    """Index unresolved work only. The history itself remains append-only."""
    # Daily checks can run for many symbols over years. Project one open
    # incident per target rather than replaying every historical attempt on
    # each dashboard refresh. Triggers also cover writes by a rolled-back app.
    db.executescript('''
        BEGIN IMMEDIATE;
        CREATE INDEX IF NOT EXISTS alert_failed_trade ON failed_ranges(gap);
        CREATE INDEX IF NOT EXISTS alert_failed_series ON series_gaps(symbol,name,start,end)
            WHERE state IN ('unavailable','unsupported','expired');
        CREATE TABLE IF NOT EXISTS alert_daily_faults(
            day TEXT, symbol TEXT, market TEXT, PRIMARY KEY(day,symbol,market)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS alert_daily_insert AFTER INSERT ON official_jobs
            WHEN NEW.state IN ('error','done') AND NEW.error<>'已关闭自动核对' BEGIN
            DELETE FROM alert_daily_faults WHERE day=NEW.day AND symbol=NEW.symbol AND market=NEW.market;
            INSERT OR IGNORE INTO alert_daily_faults SELECT NEW.day,NEW.symbol,NEW.market WHERE NEW.state='error';
        END;
        CREATE TRIGGER IF NOT EXISTS alert_daily_update AFTER UPDATE OF state ON official_jobs
            WHEN NEW.state IN ('error','done') AND NEW.error<>'已关闭自动核对' BEGIN
            DELETE FROM alert_daily_faults WHERE day=NEW.day AND symbol=NEW.symbol AND market=NEW.market;
            INSERT OR IGNORE INTO alert_daily_faults SELECT NEW.day,NEW.symbol,NEW.market WHERE NEW.state='error';
        END;
        COMMIT;
    ''')
    with db:
        if db.execute("INSERT OR IGNORE INTO settings VALUES('alert_daily_seeded',1)").rowcount:
            db.execute('''INSERT OR IGNORE INTO alert_daily_faults
                SELECT day,symbol,market FROM official_jobs j WHERE state='error' AND error<>'已关闭自动核对'
                AND NOT EXISTS (SELECT 1 FROM official_jobs d WHERE d.day=j.day AND d.symbol=j.symbol
                    AND d.market=j.market AND d.id>j.id AND d.state='done')''')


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


def conditions(db, data, now, archive=None, ingest=None):
    """One set of fixed, path-free incident labels for the banner and notification rules.

    Keys identify conditions, not individual polls. Severity 2 is an escalation
    from a warning (1), e.g. low free space after a capacity forecast warning.
    """
    updated, result = maintenance._latest(db, 'integrity')
    if updated is not None:
        result['updated'] = updated
    heartbeat, collector = maintenance._latest(db, 'collector')
    if archive is None:
        stamp, archive = maintenance._latest(db, 'archive')
        if stamp is not None:
            archive['ageSec'] = round(max(0, now-stamp)/1000, 1)
        _, archive['compaction'] = maintenance._latest(db, 'compaction')
    capacity = archive.get('storage') or archive_metrics.capacity(db, data, now)
    merge = archive.get('compaction') or {}
    saved = result['backup'] = maintenance.backup_summary(db, data, now)
    issues = {}
    if heartbeat is not None:
        if collector.get('failed') or collector.get('restBackoff'):
            issues['采集任务异常'] = (1, '采集任务失败或 REST 限流等待')
        ingest = ingest or collector.get('ingest')
    if ingest:
        result['ingest'] = ingest
        if ingest.get('stalled'):
            issues['行情接收超时'] = (2, '行情接收心跳已过期')
        if ingest.get('blocked'):
            issues['行情入库受阻'] = (2, '行情批次尚未提交，正在重试')
    forecast = disk_capacity.warning(db, data, now)
    previous = collector.get('diskLevel') if heartbeat and -5000 <= now-heartbeat <= 30_000 else None
    band = pressure.summary(capacity.get('totalBytes'), capacity.get('freeBytes'), previous)
    result['diskPressure'] = band
    if capacity['warning'] or forecast or band['level'] >= 2:
        text = capacity['warning'] or forecast or '磁盘空间等待恢复'
        if band['level'] >= 2:
            text += ' · '+band['guidance']
        issues['磁盘容量'] = (max(1, band['level']), text)
    if scrub.has_faults(db):
        issues['归档巡检异常'] = (2, '在线归档巡检发现异常，请在系统状态中核对分片')
    if merge.get('error') or merge.get('state') == 'blocked':
        issues['分片合并受阻'] = (2, '分片合并受阻')
    if archive.get('error') or (archive.get('ageSec') or 0) > 30:
        issues['归档异常'] = (2, '归档异常或心跳已过期')
    tables = {name for name, in db.execute("""SELECT name FROM sqlite_master WHERE type='table'
        AND name IN ('backup_jobs','trade_gaps','failed_ranges','alert_daily_faults','series_gaps','alert_health')""")}
    if saved.get('state') == 'error':
        issues['定时备份失败'] = (2, '最近一次定时备份失败或状态异常')
    elif saved.get('state') == 'working' and 'alert_health' in tables and any(
            '定时备份失败' in json.loads(row[0]) for row in db.execute(
                "SELECT state FROM alert_health WHERE source='collector'")):
        issues['定时备份失败'] = (2, '定时备份失败后正在重试，等待验证')
    if 'backup_jobs' in tables and db.execute("""SELECT state FROM backup_jobs WHERE state IN ('done','error')
            ORDER BY id DESC LIMIT 1""").fetchone() == ('error',):
        issues['手动备份任务失败'] = (2, '最近一次手动备份、校验或演练失败')
    if updated is not None and not -5000 <= now-updated <= 90_000:
        issues['完整性监测超时'] = (2, '完整性监测已过期')
    if result.get('growing') or result.get('queueAge', 0) > 300:
        issues['归档积压'] = (2 if result.get('queueAge', 0) > 300 else 1, '归档队列积压')
    if result.get('streams', {}).get('open'):
        issues['行情断连'] = (2, '存在未恢复的行情连接')
    if result.get('series', {}).get('activeMissing'):
        issues['统计缺口'] = (1, '衍生品统计有待修补缺口')
    # A retry is not a recovery: the same gap must leave the active states.
    if 'trade_gaps' in tables and (db.execute("SELECT 1 FROM trade_gaps WHERE state='unavailable' LIMIT 1").fetchone()
            or 'failed_ranges' in tables and db.execute("""SELECT 1 FROM trade_gaps g
                WHERE g.state IN ('pending','daily') AND EXISTS (
                    SELECT 1 FROM failed_ranges f WHERE f.gap=g.id) LIMIT 1""").fetchone()):
        issues['成交修补失败'] = (2, '存在修补失败的聚合成交区段，请在数据质量中核对')
    if 'alert_daily_faults' in tables and db.execute('SELECT 1 FROM alert_daily_faults LIMIT 1').fetchone():
        issues['官方日包核对失败'] = (2, '存在核对失败且尚未重新验证的官方日包')
    if gap_jobs.has_faults(db):
        issues['历史修补失败'] = (2, '历史任务仍有未补齐的时间格，请在数据质量中核对')
    # A failed series range may later be filled by a routine REST overlap.
    # Check the indexed first point before counting any large expired range.
    if 'series_gaps' in tables and db.execute("""SELECT 1 FROM series_gaps g
            WHERE g.state IN ('unavailable','unsupported','expired') AND (
              NOT EXISTS (SELECT 1 FROM series WHERE symbol=g.symbol AND name=g.name AND observed=g.start)
              OR (SELECT count(*) FROM series WHERE symbol=g.symbol AND name=g.name
                  AND observed BETWEEN g.start AND g.end AND (observed-g.start)%300000=0)<(g.end-g.start)/300000+1)
            LIMIT 1""").fetchone():
        issues['统计修补失败'] = (2, '存在修补失败且仍未补齐的衍生品统计区段')
    return result, issues


def summary(db, data, now, archive, detailed=False, ingest=None):
    if db is None:
        return dict(warnings=[])
    result, issues = conditions(db, data, now, archive, ingest)
    warnings = [text for _, text in issues.values()]
    stamp = db.execute("SELECT updated FROM latest WHERE symbol='' AND name='collector'").fetchone()
    if stamp and not -5000 <= now-stamp[0] <= 30_000:
        warnings.append('采集器心跳已过期')
    if detailed:
        result.update(reports(db, now))
        return dict(result, warnings=warnings)
    return dict(warnings=warnings)
