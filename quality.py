"""Auditable coverage windows and bounded, asynchronous official-file reconciliation."""

import json
import logging
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation

import official
import storage
import stream_quality
import trade_repair
from storage import DAY, DERIVATIVES, MINUTE, encode, event_day, now_ms


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS coverage_windows(
            symbol TEXT, market TEXT, start INTEGER, end INTEGER,
            PRIMARY KEY(symbol,market,start)) WITHOUT ROWID;
        CREATE UNIQUE INDEX IF NOT EXISTS active_window ON coverage_windows(symbol,market) WHERE end IS NULL;
        CREATE TABLE IF NOT EXISTS coverage_days(
            day TEXT PRIMARY KEY, updated INTEGER, payload TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS coverage_requests(day TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS official_jobs(
            id INTEGER PRIMARY KEY, symbol TEXT, market TEXT, day TEXT, state TEXT,
            updated INTEGER, checked INTEGER DEFAULT 0, inserted INTEGER DEFAULT 0,
            different INTEGER DEFAULT 0, error TEXT DEFAULT '', checksum TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS official_active ON official_jobs(day,market,symbol)
            WHERE state IN ('pending','running');
        CREATE INDEX IF NOT EXISTS official_recent ON official_jobs(updated DESC,id DESC);
        CREATE TABLE IF NOT EXISTS failed_ranges(
            id INTEGER PRIMARY KEY, gap INTEGER, symbol TEXT, market TEXT,
            first_id INTEGER, last_id INTEGER, lower_ms INTEGER, upper_ms INTEGER, updated INTEGER, error TEXT);
        CREATE TRIGGER IF NOT EXISTS gap_failure_insert AFTER INSERT ON trade_gaps
            WHEN NEW.state='unavailable' BEGIN
            INSERT INTO failed_ranges VALUES(NULL,NEW.id,NEW.symbol,NEW.market,NEW.cursor,NEW.last_id,
                                             NEW.lower_ms,NEW.upper_ms,NEW.updated,NEW.error);
        END;
        CREATE TRIGGER IF NOT EXISTS gap_failure_update AFTER UPDATE OF state ON trade_gaps
            WHEN NEW.state='unavailable' AND OLD.state<>'unavailable' BEGIN
            INSERT INTO failed_ranges VALUES(NULL,NEW.id,NEW.symbol,NEW.market,NEW.cursor,NEW.last_id,
                                             NEW.lower_ms,NEW.upper_ms,NEW.updated,NEW.error);
        END;
    ''')
    with db:
        if db.execute("INSERT OR IGNORE INTO settings VALUES('failed_ranges_seeded',1)").rowcount:
            db.execute('''INSERT INTO failed_ranges SELECT NULL,id,symbol,market,cursor,last_id,
                lower_ms,upper_ms,updated,error FROM trade_gaps WHERE state='unavailable' ORDER BY updated,id''')


def windows(db, symbols, now):
    """Start only on a recorded trading status. Leave outages inside an open window."""
    active = set(db.execute('SELECT symbol,market FROM coverage_windows WHERE end IS NULL'))
    wanted = set(symbols)
    for symbol, market in active:
        if symbol not in wanted:
            _close(db, symbol, market, now)
    for symbol in symbols:
        for market, name in (('spot', 'spotInfo'), ('futures', 'exchangeInfo')):
            row = db.execute('SELECT updated,payload FROM latest WHERE symbol=? AND name=?', (symbol, name)).fetchone()
            if not row or now-row[0] > (4_000_000 if market == 'spot' else 900_000):
                continue
            info = json.loads(row[1])
            if market == 'futures':
                info = info[0] if info else {}
            if info.get('status') != 'TRADING':
                _close(db, symbol, market, now)
            elif (symbol, market) not in active:
                onboard = info.get('onboardDate', 0)
                start = max(now, onboard) if type(onboard) is int else now
                db.execute('INSERT OR IGNORE INTO coverage_windows VALUES(?,?,?,NULL)', (symbol, market, start))


def _close(db, symbol, market, stamp):
    db.execute('UPDATE coverage_windows SET end=max(start,?) WHERE symbol=? AND market=? AND end IS NULL',
               (stamp, symbol, market))


def _begin(day):
    return (date.fromisoformat(day)-date(1970, 1, 1)).days*DAY


def audit(db, day, now):
    begin = _begin(day)
    end = begin+DAY
    periods = {}
    for s, m, a, b in db.execute('''SELECT symbol,market,start,end FROM coverage_windows
            WHERE start<? AND (end IS NULL OR end>?)''', (end, begin)):
        periods.setdefault((s, m), []).append((max(a, begin), min(b if b is not None else end, end)))
    symbols = {s for s, _ in periods} | set(storage.watchlist(db, now))
    previous = db.execute('SELECT payload FROM coverage_days WHERE day=?', (day,)).fetchone()
    if previous:
        symbols.update(row['symbol'] for row in json.loads(previous[0]))
    report = []
    for symbol in sorted(symbols):
        for name in ('1m', '5m', 'spot_1m', 'spot_5m', *DERIVATIVES):
            market = 'spot' if name.startswith('spot_') else 'futures'
            width = MINUTE if name.endswith('1m') else 5*MINUTE
            expected = set()
            for a, b in periods.get((symbol, market), ()):
                # Only complete candle windows; instantaneous statistics are point samples.
                until = b if name in DERIVATIVES and name != 'takerlongshortRatio' else b-width+1
                expected.update(range((a+width-1)//width*width, until, width))
            table, field, ts = ('series','name','observed') if name in DERIVATIVES else ('candles','frame','opened')
            seen = {r[0] for r in db.execute(f'''SELECT {ts} FROM {table} WHERE symbol=? AND {field}=?
                        AND {ts}>=? AND {ts}<?''', (symbol, name, begin, end))}
            report.append(dict(symbol=symbol, name=name, count=len(seen & expected) if expected else len(seen),
                               expected=len(expected) or None, missing=len(expected-seen) if expected else None))
    with db:
        db.execute('INSERT OR REPLACE INTO coverage_days VALUES(?,?,?)', (day, now, encode(report)))
        db.execute('DELETE FROM coverage_requests WHERE day=?', (day,))
    return report


def schedule(db, now):
    requested = db.execute('SELECT day FROM coverage_requests ORDER BY day LIMIT 1').fetchone()
    if requested:
        return audit(db, requested[0], now)
    end = (now-5*MINUTE)//DAY*DAY
    # Catch up one day per iteration, including after several days offline.
    first = db.execute('SELECT min(start) FROM coverage_windows').fetchone()[0]
    earliest = min(end-DAY, first//DAY*DAY) if first is not None else end-DAY
    done = dict(db.execute('SELECT day,updated FROM coverage_days WHERE day>=?', (event_day(end-30*DAY),)))
    for t in range(end-DAY, max(earliest, end-30*DAY)-1, -DAY):
        day = event_day(t)
        ttl = 3_600_000 if t == end-DAY else 6*3_600_000
        if day not in done or done[day] < now-ttl:
            return audit(db, day, now)


def change(db, args, now):
    if not isinstance(args, dict):
        raise ValueError('核对请求无效。')
    if args.get('action') == 'retry' and set(args) == {'action','id'}:
        trade_repair.retry(db, args['id'], now)
        return {'ok': True}
    if args.get('action') == 'retry' and set(args) == {'action','ids'}:
        trade_repair.retry_many(db, args['ids'], now)
        return {'ok': True}
    day = args.get('day')
    if (not isinstance(day, str) or len(day) != 10 or not event_day(now-30*DAY) <= day < event_day(now)
            or event_day(_begin(day)) != day):
        raise ValueError('请选最近 30 个已结束的 UTC 日期。')
    if args.get('action') == 'audit' and set(args) == {'action','day'}:
        db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)', (day,))
        return {'ok': True}
    market, symbol = args.get('market'), args.get('symbol')
    if (args.get('action') != 'verify' or set(args) != {'action','day','market','symbol'}
            or market not in ('spot','futures') or symbol not in storage.watchlist(db, now)):
        raise ValueError('请选择当前关注的币种和市场。')
    if db.execute("SELECT count(*) FROM official_jobs WHERE state IN ('pending','running')").fetchone()[0] >= 32:
        raise ValueError('待核对任务过多，请等待当前任务完成。')
    if not db.execute('''INSERT OR IGNORE INTO official_jobs(symbol,market,day,state,updated)
                         VALUES(?,?,?,'pending',?)''', (symbol, market, day, now)).rowcount:
        raise ValueError('该日包已在核对队列。')
    return {'ok': True}


def _same(raw, official_row):
    try:
        local = json.loads(raw)
        return (isinstance(local, list) and len(local) >= 11
                and all(Decimal(str(local[i])) == Decimal(str(official_row[i])) for i in range(11)))
    except (InvalidOperation, ValueError, TypeError, RecursionError):
        return False


def check_one(db, root, stop):
    job = db.execute("SELECT id,symbol,market,day FROM official_jobs WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
    if not job:
        return
    key, symbol, market, day = job
    with db:
        if not db.execute("UPDATE official_jobs SET state='running',updated=? WHERE id=? AND state='pending'",
                          (now_ms(), key)).rowcount:
            return
    try:
        packet = official.load(root, market, symbol, day, '1m', stop=stop)
        if stop.is_set():
            raise InterruptedError
        stamp = now_ms()
        frame = 'spot_1m' if market == 'spot' else '1m'
        inserted = different = 0
        # A minute file is bounded to 1,440 rows. Re-read existing keys inside
        # the transaction; never replace a newer value that arrived in flight.
        with db:
            db.execute('BEGIN IMMEDIATE')
            if symbol not in storage.watchlist(db, stamp):
                raise ValueError('取消关注')
            begin = _begin(day)
            present = dict(db.execute('''SELECT opened,payload FROM candles WHERE symbol=? AND frame=?
                                         AND opened>=? AND opened<?''', (symbol, frame, begin, begin+DAY)))
            for bar in packet['rows']:
                if bar[0] in present:
                    different += not _same(present[bar[0]], bar)
                else:
                    inserted += storage.save_bars(db, symbol, frame, [bar], stamp, source='daily', received=stamp)
            db.execute('''UPDATE official_jobs SET state='done',updated=?,checked=?,inserted=?,different=?,checksum=?
                          WHERE id=?''', (stamp, packet['total'], inserted, different, packet['checksum'], key))
            db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)', (day,))
    except Exception:
        if stop.is_set():
            with db:
                db.execute("UPDATE official_jobs SET state='pending',updated=? WHERE id=?", (now_ms(), key))
            return
        logging.exception('official minute audit failed')
        with db:
            db.execute('''UPDATE official_jobs SET state='error',error=?,updated=? WHERE id=?''',
                       ('核对中断、文件不可用或校验不通过；请稍后重试', now_ms(), key))


def run(stop, request, recent=False):
    with closing(storage.database()) as db:
        while not stop.is_set():
            try:
                # A large daily file must not block recent REST repair.
                if not recent:
                    with db:
                        db.execute("UPDATE official_jobs SET state='pending' WHERE state='running'")
                    schedule(db, now_ms())
                    check_one(db, storage.DATA, stop)
                trade_repair.repair_one(db, storage.DATA, now_ms(), request, stop, recent=recent)
                if recent:
                    with db:
                        storage.put(db, '', 'recent_repair', now_ms(), {})
            except Exception:
                db.rollback()
                logging.exception('quality worker failed')
            stop.wait(10)


def query(db, now, args):
    if not args:
        return status(db, now)
    view = args.get('view')
    if view == 'trades':
        return trade_repair.page(db, now, {k:v for k,v in args.items() if k!='view'})
    if view not in ('failures', 'links') or set(args)-{'view','offset','symbol','market'}:
        raise ValueError
    symbol, market, offset = args.get('symbol'), args.get('market'), args.get('offset', '0')
    if ((symbol is not None and not storage.SYMBOL.fullmatch(symbol)) or market not in (None,'spot','futures')
            or not offset.isascii() or not offset.isdecimal() or len(offset)>12):
        raise ValueError
    links = view == 'links'
    table = 'stream_interruptions' if links else 'failed_ranges'
    offset = int(offset)
    result = dict(trades=[], total=0, offset=offset, limit=50)
    if db is None or not db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(table,)).fetchone():
        return result
    where, params = ' WHERE 1', []
    if symbol:
        where += ' AND symbol=?'
        params.append(symbol)
    if market:
        where += ' AND channel LIKE ?' if links else ' AND market=?'
        params.append(market+':%' if links else market)
    result['total'] = db.execute('SELECT count(*) FROM '+table+where, params).fetchone()[0]
    cursor = db.execute('SELECT * FROM '+table+where+' ORDER BY id DESC LIMIT 50 OFFSET ?', (*params,offset))
    result['trades'] = [dict(zip((d[0] for d in cursor.description), row)) for row in cursor]
    return result


def status(db, now):
    result = trade_repair.status(db, now)
    rows, jobs = [], []
    symbols = []
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage_days'").fetchone():
        symbols = list(storage.watchlist(db, now))
        for day, updated, payload in db.execute('''SELECT * FROM coverage_days WHERE day>=? AND day<?
                ORDER BY day DESC''', (event_day(now-30*DAY), event_day(now))):
            rows.extend(dict(r, day=day, updated=updated) for r in json.loads(payload))
        jobs = [dict(id=i, symbol=s, market=m, day=d, state=state, updated=t, checked=n, inserted=k,
                     different=diff, error=e, checksum=checksum) for i,s,m,d,state,t,n,k,diff,e,checksum in
                db.execute('SELECT * FROM official_jobs ORDER BY id DESC LIMIT 64')]
    historical = [s for s, in db.execute('SELECT DISTINCT symbol FROM trade_gaps')] if db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='trade_gaps'").fetchone() else []
    return dict(today=event_day(now), days=rows, jobs=jobs, symbols=symbols, tradeSymbols=historical, trades=result.pop('trades'),
                delays=stream_quality.delays(db, now), summary=dict(result, missing=sum(r['missing'] or 0 for r in rows)))
