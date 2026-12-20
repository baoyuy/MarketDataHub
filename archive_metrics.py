"""Transactional storage counters for the active Parquet catalog, not the directory."""

import json
import shutil
from datetime import datetime, timezone
from typing import NamedTuple


DAY = 86_400_000


def _ready(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_totals'").fetchone()


def initialize(db):
    """Seed v1.0.0 catalogs once, under the same write lock that installs the triggers."""
    with db:
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        if _ready(db):
            return
        db.execute('''CREATE TABLE archive_counts(
            day TEXT, market TEXT, kind TEXT, parts INTEGER, rows INTEGER, bytes INTEGER,
            PRIMARY KEY(day,market,kind)) WITHOUT ROWID''')
        db.execute('''INSERT INTO archive_counts SELECT day,market,kind,count(*),sum(rows),sum(bytes)
                      FROM archive_parts GROUP BY day,market,kind''')
        db.execute('''CREATE TABLE archive_totals(
            parts INTEGER, rows INTEGER, bytes INTEGER, first_ms INTEGER, newest_ms INTEGER,
            profiled INTEGER, keyed INTEGER, duplicates INTEGER)''')
        db.execute('''INSERT INTO archive_totals SELECT count(*),coalesce(sum(rows),0),coalesce(sum(bytes),0),
                      min(created_ms),max(created_ms),0,0,0 FROM archive_parts''')
        db.execute('''CREATE TABLE archive_profiles(
            path TEXT PRIMARY KEY, rows INTEGER, keyed INTEGER, duplicates INTEGER, symbols TEXT
        ) WITHOUT ROWID''')
        db.execute('''CREATE TABLE archive_symbols(
            symbol TEXT PRIMARY KEY, rows INTEGER, bytes INTEGER) WITHOUT ROWID''')

        # Older collectors still INSERT into archive_parts after a rollback. They need no
        # Python hooks: the missing profiles will be picked up on the next upgrade.
        db.execute('''CREATE TRIGGER archive_added AFTER INSERT ON archive_parts BEGIN
            INSERT INTO archive_counts VALUES(NEW.day,NEW.market,NEW.kind,1,NEW.rows,NEW.bytes)
                ON CONFLICT(day,market,kind) DO UPDATE SET parts=parts+1,rows=rows+NEW.rows,bytes=bytes+NEW.bytes;
            UPDATE archive_totals SET parts=parts+1,rows=rows+NEW.rows,bytes=bytes+NEW.bytes,
                first_ms=min(coalesce(first_ms,NEW.created_ms),NEW.created_ms),
                newest_ms=max(coalesce(newest_ms,0),NEW.created_ms);
        END''')
        # Compactions inherit the maximum source creation time. Preserve the beginning
        # of the observation window even when all original files have been replaced.
        db.execute('''CREATE TRIGGER archive_removed AFTER DELETE ON archive_parts BEGIN
            UPDATE archive_counts SET parts=parts-1,rows=rows-OLD.rows,bytes=bytes-OLD.bytes
                WHERE day=OLD.day AND market=OLD.market AND kind=OLD.kind;
            DELETE FROM archive_counts WHERE day=OLD.day AND market=OLD.market AND kind=OLD.kind AND parts=0;
            UPDATE archive_totals SET parts=parts-1,rows=rows-OLD.rows,bytes=bytes-OLD.bytes,
                newest_ms=CASE WHEN parts=1 THEN NULL ELSE newest_ms END;
            DELETE FROM archive_profiles WHERE path=OLD.path;
        END''')
        # Store one small allocation map per file instead of duplicating its long path
        # for every symbol. Retiring a file reverses precisely its integer allocations.
        for action, row, sign in [('INSERT', 'NEW', '+'), ('DELETE', 'OLD', '-')]:
            db.execute(f'''CREATE TRIGGER archive_profile_{action} AFTER {action} ON archive_profiles BEGIN
                UPDATE archive_totals SET profiled=profiled{sign}{row}.rows,
                    keyed=keyed{sign}{row}.keyed,duplicates=duplicates{sign}{row}.duplicates;
                INSERT INTO archive_symbols
                    SELECT key,{sign}json_extract(value,'$[0]'),{sign}json_extract(value,'$[1]')
                    FROM json_each({row}.symbols) WHERE true
                    ON CONFLICT(symbol) DO UPDATE SET rows=rows+excluded.rows,bytes=bytes+excluded.bytes;
            END''')


def totals(db):
    if _ready(db):
        return db.execute('SELECT parts,rows,bytes,newest_ms FROM archive_totals').fetchone()
    # During a rolling upgrade the read-only dashboard can precede the new collector.
    return db.execute('''SELECT count(*),coalesce(sum(rows),0),coalesce(sum(bytes),0),max(created_ms)
                         FROM archive_parts''').fetchone()


def unprofiled(db, limit, after=''):
    """Page through the existing primary key, without a second queue of all old paths."""
    return [path for (path,) in db.execute('''SELECT path FROM archive_parts AS p WHERE path>?
            AND NOT EXISTS(SELECT 1 FROM archive_profiles WHERE path=p.path)
            ORDER BY path LIMIT ?''', (after, limit))]


def profile(table):
    """Exact within-file duplicate key counts, ignoring null keys, never filtering rows."""
    import pyarrow.compute as pc
    counts = {entry['values']: entry['counts'] for entry in pc.value_counts(table['symbol']).to_pylist()}
    keyed = table.num_rows-table['event_key'].null_count
    if keyed < 2:
        return counts, keyed, 0
    groups = table.group_by(['source', 'market', 'symbol', 'kind'], use_threads=False)
    distinct = groups.aggregate([('event_key', 'count_distinct')])['event_key_count_distinct']
    return counts, keyed, keyed-pc.sum(distinct).as_py()


def record(db, path, profile):
    """Attach a profile in the caller's catalog transaction; repeat calls are harmless."""
    if profile is None:
        return False
    part = db.execute('SELECT rows,bytes FROM archive_parts WHERE path=?', (path,)).fetchone()
    if part is None:
        return False
    rows, size = part
    counts, keyed, duplicates = profile
    if sum(counts.values()) != rows or not 0 <= duplicates <= keyed <= rows:
        raise ValueError('归档统计与分片行数不符')
    symbols, offset = {}, 0
    for symbol, count in sorted(counts.items()):
        symbols[symbol] = (count, (offset+count)*size//rows-offset*size//rows)
        offset += count
    return db.execute('''INSERT INTO archive_profiles VALUES(?,?,?,?,?) ON CONFLICT(path) DO NOTHING''',
                      (path, rows, keyed, duplicates, json.dumps(symbols, separators=(',', ':')))).rowcount > 0


def _day(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).strftime('%Y-%m-%d')


class Tier(NamedTuple):
    name: str
    span: str
    level: int
    source_bytes: int


HOT = Tier('热层', '最近 7 天', 6, 8 * 1024**2)
WARM = Tier('温层', '7–89 天前', 9, 12 * 1024**2)
COLD = Tier('冷层', '90 天前及更早', 12, 16 * 1024**2)


def tier_for(day, now):
    # Compare canonical UTC event days, never file age or backfill receipt time.
    if day >= _day(now-6*DAY):
        return HOT
    return WARM if day >= _day(now-89*DAY) else COLD


def tiers(db, now_ms):
    """Current partition policy, not a claim that old singletons were re-encoded."""
    result = {tier: dict(name=tier.name, range=tier.span, level=tier.level, parts=0, rows=0, bytes=0)
              for tier in (HOT, WARM, COLD)}
    if db is not None and _ready(db):
        for day, parts, rows, size in db.execute('''SELECT day,sum(parts),sum(rows),sum(bytes)
                FROM archive_counts GROUP BY day'''):
            item = result[tier_for(day, now_ms)]
            item['parts'] += parts
            item['rows'] += rows
            item['bytes'] += size
    return list(result.values())


def initialize_intake(db):
    # Account only for newly committed writer batches. Compaction never touches
    # this independent log, even when a late batch belongs to an older event day.
    with db:
        db.execute('''CREATE TABLE IF NOT EXISTS archive_intake(
            day TEXT,market TEXT,kind TEXT,symbol TEXT,rows INTEGER,bytes INTEGER,
            PRIMARY KEY(day,market,kind,symbol)) WITHOUT ROWID''')
        # Keep the original intake schema writable by older collectors. A day
        # spanning an upgrade or rollback may have only partial classification.
        db.execute('''CREATE TABLE IF NOT EXISTS archive_intake_dates(
            day TEXT PRIMARY KEY, classified INTEGER, late_rows INTEGER, late_bytes INTEGER
        ) WITHOUT ROWID''')
        db.execute('''CREATE TABLE IF NOT EXISTS integrity_days(
            day TEXT PRIMARY KEY, generated INTEGER NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID''')


def intake(db, created, market, kind, rows, size, profile, event_day=None):
    if profile is None:
        return
    day = _day(created)
    batch, offset = [], 0
    for symbol, count in sorted(profile[0].items()):
        batch.append((day, market, kind, symbol, count, (offset+count)*size//rows-offset*size//rows))
        offset += count
    db.executemany('''INSERT INTO archive_intake VALUES (?,?,?,?,?,?)
        ON CONFLICT(day,market,kind,symbol) DO UPDATE SET rows=rows+excluded.rows,bytes=bytes+excluded.bytes''', batch)
    if event_day is not None:
        late = event_day < day
        db.execute('''INSERT INTO archive_intake_dates VALUES(?,?,?,?)
            ON CONFLICT(day) DO UPDATE SET classified=classified+excluded.classified,
                late_rows=late_rows+excluded.late_rows,late_bytes=late_bytes+excluded.late_bytes''',
                   (day, rows, rows if late else 0, size if late else 0))


def capacity(db, data, now):
    result = dict(dailyBytes=None, remainingDays=None, freeBytes=None, totalBytes=None, warning=None)
    if db is not None and _ready(db):
        first = db.execute('SELECT first_ms FROM archive_totals').fetchone()[0]
        if first is not None and now-first >= DAY//24:
            start = max(first, now//DAY*DAY-6*DAY)
            used = db.execute('SELECT sum(bytes) FROM archive_counts WHERE day BETWEEN ? AND ?',
                              (_day(start), _day(now))).fetchone()[0]
            if used:
                result['dailyBytes'] = max(1, round(used*DAY/(now-start)))
    try:
        disk = shutil.disk_usage(data)
    except OSError:
        result['warning'] = '无法读取归档磁盘容量'
        return result
    result.update(freeBytes=disk.free, totalBytes=disk.total)
    if result['dailyBytes']:
        result['remainingDays'] = round(disk.free/result['dailyBytes'], 1)
    if disk.free < max(1024**3, disk.total//10):
        result['warning'] = '磁盘可用空间低于 10% 或 1 GiB，请及时扩容'
    elif result['remainingDays'] is not None and result['remainingDays'] < 7:
        result['warning'] = '预计归档空间不足 7 天，请及时扩容'
    return result


def details(db, data, now):
    """Read aggregate tables only. Capacity is an estimate based on active event days."""
    result = dict(days=[], kinds=[], symbols=[], profiledRows=0, keyedRows=0, duplicateRows=0,
                  dailyBytes=None, remainingDays=None, freeBytes=None, totalBytes=None, warning=None)
    if db is not None and _ready(db):
        profiled, keyed, duplicates = db.execute(
            'SELECT profiled,keyed,duplicates FROM archive_totals').fetchone()
        result.update(profiledRows=profiled, keyedRows=keyed, duplicateRows=duplicates)
        result['days'] = [dict(day=day, rows=rows, bytes=size, parts=parts)
                          for day, rows, size, parts in db.execute('''SELECT day,sum(rows),sum(bytes),sum(parts)
                            FROM archive_counts GROUP BY day ORDER BY day DESC LIMIT 7''')]
        result['kinds'] = [dict(market=market, kind=kind, rows=rows, bytes=size)
                           for market, kind, rows, size in db.execute('''SELECT market,kind,sum(rows),sum(bytes)
                            FROM archive_counts GROUP BY market,kind ORDER BY sum(bytes) DESC,market,kind''')]
        result['symbols'] = [dict(symbol=symbol, rows=rows, bytes=size)
                             for symbol, rows, size in db.execute('''SELECT symbol,rows,bytes FROM archive_symbols
                                WHERE rows>0 ORDER BY bytes DESC,symbol''')]
    result.update(capacity(db, data, now))
    return result
