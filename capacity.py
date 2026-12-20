"""Collector-owned capacity snapshots; dashboard reads never walk the archive."""

import json
import shutil
from datetime import date
from pathlib import Path
from statistics import median

from archive_metrics import DAY, _day


STEP = 300_000
HOUR = DAY//24
WEEK = 7*DAY
FIELDS = ('diskBytes', 'archiveBytes', 'dbBytes', 'walBytes', 'spoolBytes', 'savedBytes')


def initialize(db):
    with db:
        db.execute('''CREATE TABLE IF NOT EXISTS capacity_samples(
            stamp INTEGER PRIMARY KEY, total INTEGER, used INTEGER, archive INTEGER,
            main INTEGER, wal INTEGER, spool INTEGER, saved INTEGER)''')
        db.execute('''CREATE TABLE IF NOT EXISTS capacity_report(
            id INTEGER PRIMARY KEY CHECK(id=1), stamp INTEGER, total INTEGER, rates TEXT, days TEXT)''')


def _has(db, name):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _days(db, now):
    if not _has(db, 'archive_intake'):
        return []
    # The range is a prefix of the intake primary key, including on older DBs.
    join, late = '', 'NULL,NULL'
    if _has(db, 'archive_intake_dates'):
        join = 'LEFT JOIN archive_intake_dates d ON d.day=i.day'
        late = 'CASE WHEN i.rows=d.classified THEN d.late_rows END, CASE WHEN i.rows=d.classified THEN d.late_bytes END'
    return [dict(day=day, rows=rows, bytes=size, lateRows=count, lateBytes=amount)
            for day, rows, size, count, amount in db.execute(f'''
                SELECT i.day,i.rows,i.bytes,{late} FROM (
                    SELECT day,sum(rows) AS rows,sum(bytes) AS bytes FROM archive_intake
                    WHERE day BETWEEN ? AND ? GROUP BY day
                ) i {join} ORDER BY i.day DESC''', (_day(now-29*DAY), _day(now)))]


def intake(db, now, args):
    """Both cuts of one UTC commit day, taken from the same SQLite read snapshot."""
    day = args.get('day')
    if (not isinstance(day, str) or not '1970-01-01' <= day <= _day(now)
            or date.fromisoformat(day).isoformat() != day):
        raise ValueError('请选择有效的 UTC 日期。')
    result = dict(day=day, rows=None, bytes=None, lateRows=None, lateBytes=None, symbols=[], kinds=[])
    if not _has(db, 'archive_intake'):
        return result
    late = ''
    if _has(db, 'archive_intake_dates'):
        late = "UNION ALL SELECT 'dates',classified,late_rows,late_bytes FROM archive_intake_dates WHERE day=?1"
    classified = late_rows = late_bytes = None
    for group, name, rows, size in db.execute(f'''
            WITH selected AS (SELECT * FROM archive_intake WHERE day=?1)
            SELECT 'symbols',symbol,sum(rows),sum(bytes) FROM selected GROUP BY symbol
            UNION ALL SELECT 'kinds',market||':'||kind,sum(rows),sum(bytes) FROM selected GROUP BY market,kind
            {late} ORDER BY 4 DESC,2''', (day,)):
        if group == 'dates':
            classified, late_rows, late_bytes = name, rows, size
        else:
            result[group].append(dict(name=name, rows=rows, bytes=size))
    if result['symbols']:
        result['rows'] = sum(item['rows'] for item in result['symbols'])
        result['bytes'] = sum(item['bytes'] for item in result['symbols'])
        if classified == result['rows']:
            result.update(lateRows=late_rows, lateBytes=late_bytes)
    return result


def _trend(samples, window):
    # Include one sample at or just before the window boundary. A short pair
    # of bursts separated by downtime is not a day/week of observations.
    start = samples[-1][0]-window
    points = [row for row in samples if row[0] >= start-2*STEP]
    while len(points) > 1 and points[1][0] <= start:
        points.pop(0)
    if (points[0][0] > start or len(points)-1 < 0.85*window/STEP
            or any(b[0]-a[0] > 6*STEP for a, b in zip(points, points[1:]))):
        return None
    # Median of five paired slopes suppresses isolated scratch files and WAL
    # peaks. Use actual elapsed time, not a fixed count of sample intervals.
    slopes = [tuple((y-x)*DAY/(b[0]-a[0]) for x, y in zip(a[1:], b[1:]))
              for a, b in zip(points[:5], points[-5:])]
    rates = {key: round(median(values)) for key, values in zip(FIELDS, zip(*slopes))}
    rates['dataBytes'] = sum(rates[key] for key in ('archiveBytes', 'dbBytes', 'walBytes', 'spoolBytes'))
    return rates


def _reading(db, root, now, disk):
    def size(name):
        try:
            return (root/name).stat().st_size
        except FileNotFoundError:
            return 0

    # The catalog already reflects any compression savings. Keep those as a
    # separate attribution rather than subtracting them from the growth again.
    archive, saved = db.execute('''SELECT bytes,coalesce((SELECT bytes FROM archive_savings WHERE id=1),0)
                                    FROM archive_totals''').fetchone()
    return (now, disk.total-disk.free, archive, size('market.sqlite3'), size('market.sqlite3-wal'),
            size('stream-spool.sqlite3')+size('stream-spool.sqlite3-wal'), saved)


def sample(db, root, now):
    """One collector, at most once per five minutes, including after restart."""
    previous = db.execute('SELECT stamp,total FROM capacity_samples ORDER BY stamp DESC LIMIT 1').fetchone()
    if previous and 0 <= now-previous[0] < STEP:
        return
    disk = shutil.disk_usage(root)
    reading = _reading(db, Path(root), now, disk)
    # A resize, a restored future snapshot or a clock rollback starts a new
    # series. Never extrapolate the jump in free space as market activity.
    reset = previous and (previous[1] != disk.total or now < previous[0])
    cutoff = now if reset else now-WEEK-2*STEP
    points = db.execute('''SELECT stamp,used,archive,main,wal,spool,saved FROM capacity_samples
                           WHERE stamp>=? AND stamp<? ORDER BY stamp''', (cutoff, now)).fetchall()
    points.append(reading)
    day, week, hour = (_trend(points, window) for window in (DAY, WEEK, HOUR))
    spike = bool(day and hour and any(hour[key] > max(3*day[key], 24*256*1024**2)
                                      for key in ('diskBytes', 'dataBytes')))
    rates = json.dumps(dict(day=day, week=week, spike=spike))
    days = json.dumps(_days(db, now))
    with db:
        db.execute('DELETE FROM capacity_samples WHERE stamp<? OR stamp>=?', (cutoff, now))
        db.execute('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?,?,?)', (now, disk.total, *reading[1:]))
        db.execute('INSERT OR REPLACE INTO capacity_report VALUES(1,?,?,?,?)', (now, disk.total, rates, days))


def _report(db, root, now, detail):
    result = dict(updated=None, freeBytes=None, totalBytes=None, reserveBytes=None, dailyBytes=None,
                  remainingDays=None, warning='', spike=False, day=None, week=None, projections=[], days=[])
    row = None
    if _has(db, 'capacity_report'):
        fields = 'stamp,total,rates,days' if detail else 'stamp,total,rates'
        row = db.execute(f'SELECT {fields} FROM capacity_report WHERE id=1').fetchone()
    if detail:
        if row:
            first, last = _day(now-29*DAY), _day(now)
            result['days'] = [item for item in json.loads(row[3]) if first <= item['day'] <= last]
        else:
            result['days'] = _days(db, now)
    try:
        disk = shutil.disk_usage(root)
    except OSError:
        result['warning'] = '无法读取归档磁盘容量'
        return result
    # Includes the compactor's 512 MiB floor plus its two 16 MiB work files.
    reserve = max(1024**3, (disk.total+9)//10)
    result.update(freeBytes=disk.free, totalBytes=disk.total, reserveBytes=reserve)
    if row:
        result['updated'] = row[0]
        if row[1] != disk.total or not 0 <= now-row[0] <= 3*STEP:
            result['warning'] = '磁盘容量变化或采样过期，等待重新采样'
        else:
            result.update(json.loads(row[2]))
    trend = result['week'] or result['day']
    if trend:
        # The project is part of the filesystem. Never add the two rates.
        rate = max(trend['diskBytes'], trend['dataBytes'])
        if rate > 0:
            result.update(dailyBytes=rate, remainingDays=round(max(0, disk.free-reserve)/rate, 1))
            if detail:
                for n in (30, 90, 180, 365):
                    # An expansion must leave the reserve on the *new* volume:
                    # projected use <= 90% of total, and >= 1 GiB stays free.
                    used = disk.total-disk.free+rate*n
                    minimum = max(used+1024**3, (used*10+8)//9)
                    result['projections'].append(dict(days=n, bytes=rate*n, shortfallBytes=max(0, minimum-disk.total)))
    if disk.free < reserve:
        result['warning'] = '磁盘可用空间低于 10% 或 1 GiB，请及时扩容'
    elif result['dailyBytes'] and disk.free-reserve < 7*result['dailyBytes']:
        result['warning'] = '扣除预留后预计磁盘空间不足 7 天，请及时扩容'
    elif result['spike']:
        result['warning'] = '近一小时磁盘或项目占用增长突增，请检查写入与补写'
    return result


def warning(db, root, now):
    return _report(db, root, now, False)['warning']


def status(db, root, now):
    return _report(db, root, now, True)
