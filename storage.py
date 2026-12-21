"""One local WAL database for the public feed. Forecasts use a separate immutable file ledger."""

import json
import hashlib
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import archive_metrics
import series_quality
import stream_quality


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/'skills/nofx-futures-analysis/scripts'))
import futures_public as public
from indicators import MINUTE, closed, technicals, validate_bars


DATA = Path(os.environ.get('MDH_DATA_DIR', ROOT/'data'))
DAY = 1440*MINUTE
# Chart intervals are a superset of the fixed research/forecast inputs.
WIDTH = {name: minutes*MINUTE for name, minutes in {
    '1m': 1, **public.INTERVALS, '30m': 30, '2h': 120, '6h': 360, '12h': 720, '1w': 7*1440,
}.items()}
CORE = ('BTCUSDT', 'ETHUSDT', 'SOLUSDT')
WATCH = ('XRPUSDT', 'DOGEUSDT', 'BNBUSDT')
DEFAULT_WATCH = CORE+WATCH
MAX_WATCH = 32
SYMBOL = re.compile(r'[A-Z0-9]{1,32}USDT')
# Exchange-wide summaries can include non-Latin names. This pattern is only
# for read-only market data, never subscriptions, file paths or forecast IDs.
MARKET_SYMBOL = re.compile(r'[^\W_]{1,32}USDT')
DERIVATIVES = ('openInterestHist', 'takerlongshortRatio', *public.RATIOS)


def now_ms():
    return time.time_ns()//1_000_000


def frame_start(frame, timestamp):
    unit = frame.removeprefix('spot_')
    width = WIDTH[unit]
    # The Unix epoch was a Thursday; Binance weeks start on Monday 00:00 UTC.
    origin = 4*DAY if unit == '1w' else 0
    return timestamp-(timestamp-origin) % width


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def content_key(timestamp, payload):
    digest = hashlib.sha256(encode(payload).encode()).hexdigest()[:20]
    return f'{timestamp}:{digest}'


def _initialize_queue(db):
    # Install and seed under one writer lock. An old collector can still enqueue
    # or drain after a rollback: the counters are maintained by SQLite itself.
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='queue_totals'").fetchone():
            return
        db.execute('CREATE INDEX raw_event_clock ON raw_events(event_time)')
        db.execute('CREATE TABLE queue_totals(id INTEGER PRIMARY KEY CHECK(id=1), rows INTEGER NOT NULL)')
        db.execute('INSERT INTO queue_totals SELECT 1,count(*) FROM raw_events')
        for action, sign in (('INSERT', '+'), ('DELETE', '-')):
            db.execute(f'''CREATE TRIGGER queue_{action} AFTER {action} ON raw_events BEGIN
                UPDATE queue_totals SET rows=rows{sign}1 WHERE id=1;
            END''')


def database(path=None, initialize=False):
    path = path or DATA/'market.sqlite3'
    if initialize:
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path if initialize else path.as_uri()+'?mode=rw', uri=not initialize, timeout=8)
    connection.execute('pragma busy_timeout=8000')
    # An index transaction must survive a power loss before its source files can be removed.
    connection.execute('pragma synchronous=FULL')
    if initialize:
        connection.execute('pragma journal_mode=WAL')
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS candles(
                symbol TEXT, frame TEXT, opened INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(symbol,frame,opened)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS candle_revisions(
                symbol TEXT, frame TEXT, opened INTEGER, revision INTEGER,
                received INTEGER, source TEXT NOT NULL DEFAULT 'legacy', previous TEXT,
                PRIMARY KEY(symbol,frame,opened,revision)) WITHOUT ROWID;
            -- Only corrections duplicate a payload (the previous version). A
            -- v1.3.0 writer cannot supply a source or receipt time; do not invent it.
            CREATE TRIGGER IF NOT EXISTS candle_initial AFTER INSERT ON candles BEGIN
                INSERT INTO candle_revisions(symbol,frame,opened,revision)
                SELECT NEW.symbol,NEW.frame,NEW.opened,coalesce(max(revision),-1)+1
                FROM candle_revisions WHERE symbol=NEW.symbol AND frame=NEW.frame AND opened=NEW.opened;
            END;
            CREATE TRIGGER IF NOT EXISTS candle_corrected AFTER UPDATE OF payload ON candles
            WHEN NEW.payload<>OLD.payload BEGIN
                INSERT INTO candle_revisions(symbol,frame,opened,revision,previous)
                SELECT NEW.symbol,NEW.frame,NEW.opened,coalesce(max(revision),0)+1,OLD.payload
                FROM candle_revisions WHERE symbol=NEW.symbol AND frame=NEW.frame AND opened=NEW.opened;
            END;
            CREATE TABLE IF NOT EXISTS latest(
                symbol TEXT, name TEXT, updated INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(symbol,name)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS series(
                symbol TEXT, name TEXT, observed INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID;
            -- An unversioned replacement, correction or expiry invalidates
            -- the active receipt and detaches its chain (series_quality).
            CREATE TABLE IF NOT EXISTS series_receipts(
                symbol TEXT, name TEXT, observed INTEGER, received INTEGER NOT NULL,
                PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID;
            CREATE TRIGGER IF NOT EXISTS series_replaced AFTER INSERT ON series BEGIN
                DELETE FROM series_receipts WHERE symbol=NEW.symbol AND name=NEW.name AND observed=NEW.observed;
            END;
            CREATE TRIGGER IF NOT EXISTS series_corrected AFTER UPDATE ON series BEGIN
                DELETE FROM series_receipts WHERE symbol=OLD.symbol AND name=OLD.name AND observed=OLD.observed;
            END;
            CREATE TRIGGER IF NOT EXISTS series_expired AFTER DELETE ON series BEGIN
                DELETE FROM series_receipts WHERE symbol=OLD.symbol AND name=OLD.name AND observed=OLD.observed;
            END;
            CREATE TABLE IF NOT EXISTS lab_experiments(
                id INTEGER PRIMARY KEY, saved_ms INTEGER NOT NULL, fingerprint TEXT NOT NULL, snapshot_key TEXT NOT NULL UNIQUE,
                symbol TEXT NOT NULL, frame TEXT NOT NULL, mode TEXT NOT NULL, test_net REAL, result TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS series_expiry ON series(name, observed)
                WHERE name IN ('depth','openInterest','market5m');
            CREATE TABLE IF NOT EXISTS watch(symbol TEXT PRIMARY KEY, until_ms INTEGER);
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS watch_config(
                symbol TEXT PRIMARY KEY, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS raw_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL, source TEXT NOT NULL, market TEXT NOT NULL,
                symbol TEXT NOT NULL, kind TEXT NOT NULL,
                event_time INTEGER NOT NULL, received INTEGER NOT NULL,
                event_key TEXT, payload TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS raw_event_identity
                ON raw_events(source,market,symbol,kind,event_key) WHERE event_key IS NOT NULL;
            CREATE INDEX IF NOT EXISTS raw_event_archive ON raw_events(id,day);
            CREATE TABLE IF NOT EXISTS archive_parts(
                path TEXT PRIMARY KEY, day TEXT NOT NULL, market TEXT NOT NULL, kind TEXT NOT NULL,
                first_id INTEGER NOT NULL, last_id INTEGER NOT NULL, rows INTEGER NOT NULL,
                bytes INTEGER NOT NULL, checksum TEXT NOT NULL, created_ms INTEGER NOT NULL
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS archive_parts_day ON archive_parts(day,market,kind);
            CREATE TABLE IF NOT EXISTS archive_write(
                id INTEGER PRIMARY KEY CHECK(id=1), first_id INTEGER NOT NULL,
                last_id INTEGER NOT NULL, rows INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS archive_merge(
                id INTEGER PRIMARY KEY CHECK(id=1), sources TEXT NOT NULL, target TEXT);
            CREATE TABLE IF NOT EXISTS archive_savings(
                id INTEGER PRIMARY KEY CHECK(id=1), parts INTEGER NOT NULL, rows INTEGER NOT NULL,
                bytes INTEGER NOT NULL, updated INTEGER NOT NULL);
        ''')
        archive_metrics.initialize(connection)
        _initialize_queue(connection)
        series_quality.initialize(connection)
        stream_quality.initialize(connection)
        import telemetry
        import gap_jobs
        telemetry.initialize(connection)
        gap_jobs.initialize(connection)
        import quality
        import trade_repair
        trade_repair.initialize(connection)
        quality.initialize(connection)
        archive_metrics.initialize_intake(connection)
        import alerts
        alerts.initialize(connection)
        import maintenance
        maintenance.initialize(connection)
        import capacity
        import scrub
        import warehouse
        capacity.initialize(connection)
        scrub.initialize(connection)
        warehouse.initialize(connection)
        import daily
        import portfolio
        import ai_reports
        daily.initialize(connection)
        portfolio.initialize(connection)
        ai_reports.initialize(connection)
        if connection.execute("SELECT value FROM settings WHERE key='watch_seeded'").fetchone() is None:
            stamp = now_ms()
            connection.executemany('INSERT OR IGNORE INTO watch_config VALUES(?,?,?)',
                                   ((symbol, stamp+index, stamp) for index, symbol in enumerate(DEFAULT_WATCH)))
            connection.execute("INSERT INTO settings VALUES('watch_seeded','1')")
            connection.commit()
    return connection


def watchlist(db, now):
    permanent = tuple(row[0] for row in db.execute('SELECT symbol FROM watch_config ORDER BY created_ms,symbol'))
    temporary_limit = min(12, max(0, MAX_WATCH-len(permanent)))
    temporary = (row[0] for row in db.execute(
        'SELECT symbol FROM watch WHERE until_ms>? ORDER BY until_ms DESC LIMIT ?', (now, temporary_limit)))
    return tuple(dict.fromkeys((*permanent, *temporary)))[:MAX_WATCH]


def configured_watchlist(db):
    return [dict(symbol=symbol, createdMs=created, updatedMs=updated)
            for symbol, created, updated in db.execute(
                'SELECT symbol,created_ms,updated_ms FROM watch_config ORDER BY created_ms,symbol')]


def add_watch(db, symbol, now=None):
    symbol, now = symbol.strip().upper().replace('/', ''), now or now_ms()
    if not SYMBOL.fullmatch(symbol):
        raise ValueError('合约名称必须是 USDT 永续合约')
    exists = db.execute('SELECT 1 FROM watch_config WHERE symbol=?', (symbol,)).fetchone()
    if exists:
        db.execute('UPDATE watch_config SET updated_ms=? WHERE symbol=?', (now, symbol))
        return False
    if db.execute('SELECT count(*) FROM watch_config').fetchone()[0] >= MAX_WATCH:
        raise ValueError(f'永久关注最多 {MAX_WATCH} 个合约')
    db.execute('INSERT INTO watch_config VALUES(?,?,?)', (symbol, now, now))
    db.execute('DELETE FROM watch WHERE symbol=?', (symbol,))
    return True


def remove_watch(db, symbol):
    if not SYMBOL.fullmatch(symbol):
        raise ValueError('无效合约名称')
    return db.execute('DELETE FROM watch_config WHERE symbol=?', (symbol,)).rowcount > 0


def event_day(timestamp):
    return datetime.fromtimestamp(timestamp/1000, timezone.utc).strftime('%Y-%m-%d')


def queue_event(db, source, market, symbol, kind, timestamp, received, payload, event_key=None):
    timestamp = int(timestamp or received)
    cursor = db.execute('''INSERT OR IGNORE INTO raw_events
        (day,source,market,symbol,kind,event_time,received,event_key,payload)
        VALUES(?,?,?,?,?,?,?,?,?)''',
        (event_day(timestamp), source, market, symbol, kind, timestamp, int(received),
         str(event_key) if event_key is not None else None, encode(payload)))
    return cursor.rowcount


def archive_status(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='queue_totals'").fetchone():
        # Separate extrema allow two index seeks. One statement also prevents
        # a concurrent queue -> archive commit from being counted twice.
        pending, oldest, newest, parts, rows, size, newest_part = db.execute('''
            SELECT q.rows, (SELECT min(event_time) FROM raw_events), (SELECT max(event_time) FROM raw_events),
                   a.parts,a.rows,a.bytes,a.newest_ms
            FROM queue_totals q CROSS JOIN archive_totals a WHERE q.id=1''').fetchone()
    else:  # A read-only Web container may start before the schema upgrade.
        pending, oldest, newest = db.execute(
            'SELECT count(*),min(event_time),max(event_time) FROM raw_events').fetchone()
        parts, rows, size, newest_part = archive_metrics.totals(db)
    return dict(pendingRows=pending, pendingOldestMs=oldest, pendingNewestMs=newest,
                parts=parts, archivedRows=rows, sizeBytes=size, newestPartMs=newest_part)


def put(db, symbol, name, timestamp, payload):
    db.execute('''INSERT INTO latest VALUES(?,?,?,?) ON CONFLICT(symbol,name) DO UPDATE
                  SET updated=excluded.updated,payload=excluded.payload WHERE excluded.updated>=latest.updated''',
               (symbol, name, timestamp, encode(payload)))


def get(db, symbol, name, now, ttl):
    row = db.execute('SELECT updated,payload FROM latest WHERE symbol=? AND name=?', (symbol, name)).fetchone()
    if row is None or not -5000 <= now-row[0] <= ttl:
        raise ValueError(f'{symbol} {name} 缺失或过期')
    return json.loads(row[1])


def sample(db, symbol, name, timestamp, payload):
    key = symbol, name, timestamp
    encoded = encode(payload)
    inserted = db.execute('INSERT OR IGNORE INTO series VALUES(?,?,?,?)', (*key, encoded)).rowcount
    received = now_ms()
    tracked = name in DERIVATIVES or name in ('fundingRate', 'depth')
    if not inserted:
        # These are derived buckets, not corrections. The raw depth stream is
        # independently archived by stream_event even when this bucket exists.
        if name in ('depth', 'spot:depth', 'market5m'):
            return
        old = db.execute('SELECT payload FROM series WHERE symbol=? AND name=? AND observed=?', key).fetchone()[0]
        if old == encoded or json.loads(old) == payload:
            return
        # Capture the outgoing proof before the UPDATE trigger detaches it.
        # Repeated observations must not refresh either receipt or chain.
        prior = None
        if tracked:
            prior = db.execute('''SELECT r.received,h.revision FROM series_receipts r
                LEFT JOIN series_heads h USING(symbol,name,observed)
                WHERE r.symbol=? AND r.name=? AND r.observed=?''', key).fetchone()
        # Preserve the transition even for A -> B -> A within one queue batch.
        revision = db.execute('''INSERT INTO series_revisions(symbol,name,observed,received,previous,payload)
                                 VALUES(?,?,?,?,?,?)''', (*key, received, old, encoded)).lastrowid
        db.execute('UPDATE series SET payload=? WHERE symbol=? AND name=? AND observed=?', (encoded, *key))
        if prior is not None:
            db.execute('INSERT INTO series_links VALUES(?,?,?)', (revision, *prior))
            db.execute('INSERT INTO series_heads VALUES(?,?,?,?)', (*key, revision))
        event_key = f'{content_key(timestamp, payload)}:r{revision}'
    else:
        event_key = content_key(timestamp, payload)
    if tracked:
        db.execute('INSERT INTO series_receipts VALUES(?,?,?,?)', (*key, received))
    market = 'spot' if name.startswith('spot:') else 'futures'
    queue_event(db, 'series', market, symbol, name, timestamp, received, payload, event_key)


def save_bars(db, symbol, frame, bars, now, *, source='rest', received=None):
    # The cutoff may predate an HTTP request, or come from an exchange clock.
    # Record actual local receipt separately, even on historical backfill.
    if received is None:
        received = now_ms()
    width = WIDTH[frame.removeprefix('spot_')]
    cutoff = frame_start(frame, now)
    complete = [bar for bar in bars if bar[6] < cutoff]
    if not complete:
        return 0
    end = complete[-1][6]+1
    if frame_start(frame, end) != end:
        raise ValueError('非标准K线时间')
    validate_bars(complete, width, end)
    market = 'spot' if frame.startswith('spot_') else 'futures'
    for bar in complete:
        # A REST check of an already archived WS close must not re-archive it.
        changed = db.execute('''INSERT INTO candles VALUES(?,?,?,?) ON CONFLICT(symbol,frame,opened)
                                DO UPDATE SET payload=excluded.payload WHERE candles.payload<>excluded.payload''',
                             (symbol, frame, bar[0], encode(bar)))
        if changed.rowcount:
            key = symbol, frame, bar[0]
            revision = db.execute('''SELECT max(revision) FROM candle_revisions
                WHERE symbol=? AND frame=? AND opened=?''', key).fetchone()[0]
            db.execute('''UPDATE candle_revisions SET received=?,source=?
                WHERE symbol=? AND frame=? AND opened=? AND revision=?''', (received, source, *key, revision))
            # A -> B -> A can happen before the first A has left raw_events.
            # Keep the archive schema and the original candle JSON unchanged.
            event_key = f'{content_key(bar[0], bar)}:r{revision}:{source}'
            if not queue_event(db, 'candle', market, symbol, frame, bar[0], received, bar, event_key):
                raise sqlite3.IntegrityError('K 线修订版本重复，取消本次提交')
    return len(complete)


def bars_from(db, symbol, frame, start, end):
    rows = db.execute('''SELECT payload FROM candles WHERE symbol=? AND frame=? AND opened>=? AND opened<?
                         ORDER BY opened''', (symbol, frame, start, end))
    return [json.loads(row[0]) for row in rows]


def tail(db, symbol, frame, end, count):
    rows = db.execute('''SELECT payload FROM candles WHERE symbol=? AND frame=? AND opened<?
                         ORDER BY opened DESC LIMIT ?''', (symbol, frame, end, count))
    return [json.loads(row[0]) for row in rows][::-1]


def missing_start(db, symbol, frame, end, count):
    width = WIDTH[frame.removeprefix('spot_')]
    cursor = db.execute('SELECT updated FROM latest WHERE symbol=? AND name=?',
                        (symbol, 'confirmed:'+frame)).fetchone()
    start = max(0, end-count*width)
    if cursor is None:
        latest = db.execute('SELECT max(opened) FROM candles WHERE symbol=? AND frame=?', (symbol, frame)).fetchone()[0]
        return min(start, latest+width) if latest is not None else start
    first = db.execute('SELECT updated FROM latest WHERE symbol=? AND name=?',
                       (symbol, 'first:'+frame)).fetchone()
    start = max(first[0] if first else 0, min(cursor[0], start))
    rows = db.execute('SELECT opened FROM candles WHERE symbol=? AND frame=? AND opened>=? AND opened<? ORDER BY opened',
                      (symbol, frame, start, end))
    expected = start
    for (opened,) in rows:
        if opened != expected:
            break
        expected += width
    return expected


def recent_series(db, symbol, name, count):
    rows = db.execute('''SELECT payload FROM series WHERE symbol=? AND name=? ORDER BY observed DESC LIMIT ?''',
                      (symbol, name, count))
    return [json.loads(row[0]) for row in rows][::-1]


def snapshot(db, symbol, now):
    clock = get(db, '', 'clock', now, 120_000)
    if abs(clock['offset']) > 3000:
        raise ValueError('服务器时钟偏移过大')
    instant = now+clock['offset']
    data = dict(source=public.BASE, startedAt=instant, time={'serverTime': instant})
    for pair, intervals in public.markets(symbol).items():
        data[pair+'_24h'] = get(db, pair, 'ticker', instant, 15000)
        data[pair+'_mark'] = get(db, pair, 'mark', instant, 15000)
        for frame in intervals:
            cutoff = instant//WIDTH[frame]*WIDTH[frame]
            rows = tail(db, pair, frame, cutoff, 400)
            data[pair+'_'+frame] = closed(rows, frame, instant)
    for name in ('ticker/bookTicker', 'depth', 'openInterest'):
        data[name] = get(db, symbol, name, instant, 17000)
    for name in DERIVATIVES:
        data[name] = recent_series(db, symbol, name, 300)
    data['fundingRate'] = recent_series(db, symbol, 'fundingRate', 1000)
    for name in ('exchangeInfo', 'fundingInfo'):
        data[name] = get(db, symbol, name, instant, 1800000)
    try:
        data['spotInfo'] = get(db, symbol, 'spotInfo', instant, DAY)
        data['spot5m'] = closed(tail(db, symbol, 'spot_5m', instant, 60), '5m', instant)
    except ValueError:
        data['spotInfo'] = None
    try:
        data['announcements'] = get(db, '', 'announcements', instant, 900000)
    except ValueError:
        data['announcements'] = []
    return data


def cache_indicators(db, symbol, frame, now):
    cutoff = now//WIDTH[frame]*WIDTH[frame]
    rows = tail(db, symbol, frame, cutoff, 400)
    if len(rows) >= 35:
        put(db, symbol, 'indicator:'+frame, cutoff, technicals(closed(rows, frame, now)))


def atomic_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f'.{os.getpid()}.tmp')
    temporary.write_text(encode(payload), encoding='utf-8')
    os.replace(temporary, path)
