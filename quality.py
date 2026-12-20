"""Auditable coverage windows and bounded, asynchronous official-file reconciliation."""

import json
import logging
from contextlib import closing
from datetime import date

import official
import diagnostics
import quality_calendar
import quality_evidence
import storage
import stream_quality
import trade_repair
from quality_calendar import audit, schedule
from storage import DAY, MINUTE, event_day, now_ms

EARLIEST = '2017-01-01'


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
        CREATE INDEX IF NOT EXISTS official_by_day ON official_jobs(day,id DESC);
        CREATE INDEX IF NOT EXISTS official_target ON official_jobs(day,symbol,market,id DESC);
        CREATE TABLE IF NOT EXISTS official_automatic(job INTEGER PRIMARY KEY);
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
    quality_calendar.initialize(db)
    quality_evidence.initialize(db)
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


def _valid_day(day, now):
    try:
        return (isinstance(day, str) and len(day) == 10 and EARLIEST <= day < event_day(now)
                and event_day(_begin(day)) == day)
    except ValueError:
        return False


def automatic(db):
    return db.execute("SELECT value FROM settings WHERE key='official_auto'").fetchone() != ('0',)


def plan_daily(db, now):
    """Queue one eligible day, leaving the manual queue and the live collector priority."""
    if not automatic(db) or db.execute("SELECT 1 FROM official_jobs WHERE state IN ('pending','running') LIMIT 1").fetchone():
        return
    symbols = storage.watchlist(db, now)
    if not symbols:
        return
    # Wait for publication. Look back three UTC days to cover late uploads and restarts.
    end = (now-6*60*MINUTE)//DAY*DAY
    for start in range(end-DAY, end-4*DAY, -DAY):
        day = event_day(start)
        candidates = db.execute(f'''SELECT DISTINCT symbol,market FROM coverage_windows
            WHERE symbol IN ({','.join('?' for _ in symbols)}) AND start<? AND (end IS NULL OR end>?)
            ORDER BY symbol,market''', (*symbols,start+DAY,start)).fetchall()
        for symbol, market in candidates:
            previous = db.execute('''SELECT count(a.job),max(CASE WHEN a.job IS NOT NULL THEN updated END),
                max(state='done') FROM official_jobs j LEFT JOIN official_automatic a
                ON a.job=j.id AND j.error<>'已关闭自动核对'
                WHERE day=? AND symbol=? AND market=?''', (day,symbol,market)).fetchone()
            attempts, last, done = previous
            if done or attempts >= 4 or (last and now-last < 6*60*MINUTE):
                continue
            with db:
                db.execute('BEGIN IMMEDIATE')
                if not automatic(db) or db.execute("SELECT 1 FROM official_jobs WHERE state IN ('pending','running') LIMIT 1").fetchone():
                    return
                job = db.execute('''INSERT INTO official_jobs(symbol,market,day,state,updated)
                                    VALUES(?,?,?,'pending',?)''', (symbol, market, day, now))
                db.execute('INSERT INTO official_automatic VALUES(?)', (job.lastrowid,))
                return job.lastrowid


def change(db, args, now):
    if not isinstance(args, dict):
        raise ValueError('核对请求无效。')
    if args.get('action') == 'auto' and set(args) == {'action','enabled'} and type(args['enabled']) is bool:
        db.execute("INSERT OR REPLACE INTO settings VALUES('official_auto',?)", (int(args['enabled']),))
        if not args['enabled']:
            db.execute("""UPDATE official_jobs SET state='error',updated=?,error='已关闭自动核对'
                WHERE state IN ('pending','running') AND id IN (SELECT job FROM official_automatic)""", (now,))
        return {'ok':True}
    if args.get('action') == 'retry' and set(args) == {'action','id'}:
        trade_repair.retry(db, args['id'], now)
        return {'ok': True}
    if args.get('action') == 'retry' and set(args) == {'action','ids'}:
        trade_repair.retry_many(db, args['ids'], now)
        return {'ok': True}
    day = args.get('day')
    if not _valid_day(day, now):
        raise ValueError('请选择 2017 年起已结束的 UTC 日期。')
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


def check_one(db, root, stop):
    job = db.execute("SELECT id,symbol,market,day FROM official_jobs WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
    if not job:
        return
    key, symbol, market, day = job
    with db:
        db.execute('BEGIN IMMEDIATE')
        auto = db.execute('SELECT 1 FROM official_automatic WHERE job=?',(key,)).fetchone()
        if auto and not automatic(db):
            db.execute("""UPDATE official_jobs SET state='error',error='已关闭自动核对',updated=?
                         WHERE id=? AND state='pending'""",(now_ms(),key))
            return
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
            if not db.execute("SELECT 1 FROM official_jobs WHERE id=? AND state='running'", (key,)).fetchone():
                return  # disabled during download, even if re-enabled immediately
            if auto and not automatic(db):
                db.execute("UPDATE official_jobs SET state='error',error='已关闭自动核对',updated=? WHERE id=?", (stamp,key))
                return
            if symbol not in storage.watchlist(db, stamp):
                raise ValueError('取消关注')
            begin = _begin(day)
            present = dict(db.execute('''SELECT opened,payload FROM candles WHERE symbol=? AND frame=?
                                         AND opened>=? AND opened<?''', (symbol, frame, begin, begin+DAY)))
            for bar in packet['rows']:
                if bar[0] in present:
                    different += quality_evidence.record(db, key, bar[0], present[bar[0]], bar)
                else:
                    inserted += storage.save_bars(db, symbol, frame, [bar], stamp, source='daily', received=stamp)
            db.execute('''UPDATE official_jobs SET state='done',updated=?,checked=?,inserted=?,different=?,checksum=?
                          WHERE id=?''', (stamp, packet['total'], inserted, different, packet['checksum'], key))
            db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)', (day,))
    except Exception:
        if stop.is_set():
            with db:
                db.execute("UPDATE official_jobs SET state='pending',updated=? WHERE id=? AND state='running'", (now_ms(), key))
            return
        logging.exception('official minute audit failed')
        with db:
            db.execute('''UPDATE official_jobs SET state='error',error=?,updated=? WHERE id=? AND state='running' ''',
                       ('核对中断、文件不可用或校验不通过；请稍后重试', now_ms(), key))


def run(stop, request, recent=False):
    with closing(storage.database()) as db:
        next_daily = 0
        while not stop.is_set():
            try:
                # A large daily file must not block recent REST repair.
                if not recent:
                    with db:
                        db.execute("UPDATE official_jobs SET state='pending' WHERE state='running'")
                    stamp = now_ms()
                    schedule(db, stamp)
                    if stamp >= next_daily:
                        next_daily = stamp + (10000 if plan_daily(db, stamp) else MINUTE)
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
    if set(args) == {'end'} and _valid_day(args['end'],now):
        return status(db, now, args['end'])
    view = args.get('view')
    if view == 'diagnostics' and set(args) == {'view','symbol','hours'} and args['hours'] in ('24','168'):
        return diagnostics.report(db, now, args['symbol'], int(args['hours']))
    if view == 'report':
        return quality_calendar.report(db,now,{k:v for k,v in args.items() if k != 'view'})
    if view in ('diff','revisions'):
        return quality_evidence.query(db,now,args)
    if view == 'jobs':
        offset = args.get('offset','0')
        if (set(args)-{'view','offset','day'} or not _valid_day(args.get('day'),now)
                or not offset.isascii() or not offset.isdecimal() or len(offset)>12):
            raise ValueError
        return _jobs(db,args['day'],int(offset))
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


def _jobs(db, day=None, offset=0):
    result = dict(rows=[],offset=offset,total=0,limit=64)
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='official_jobs'").fetchone():
        return result
    auto = ('EXISTS (SELECT 1 FROM official_automatic WHERE job=j.id)' if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='official_automatic'").fetchone() else '0')
    where, params = (' WHERE day=?',(day,)) if day else ('',())
    if day:
        result['total'] = db.execute('SELECT count(*) FROM official_jobs'+where,params).fetchone()[0]
    result['rows'] = [dict(id=i, symbol=s, market=m, day=d, state=state, updated=t, checked=n, inserted=k,
                        different=diff, error=e, checksum=checksum, frame='1m',mode='auto' if a else 'manual')
        for i,s,m,d,state,t,n,k,diff,e,checksum,a in db.execute(f'''SELECT j.*,{auto} FROM official_jobs j
            {where} ORDER BY id DESC LIMIT 64 OFFSET ?''',(*params,offset))]
    return result


def status(db, now, end=None):
    result = trade_repair.status(db, now)
    rows, jobs = [], []
    symbols = []
    end = end or event_day(now-DAY)
    enabled = False
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage_days'").fetchone():
        enabled = automatic(db)
        symbols = list(storage.watchlist(db, now))
        for day, updated, payload in db.execute('''SELECT * FROM coverage_days WHERE day>=? AND day<=?
                ORDER BY day DESC''', (event_day(_begin(end)-29*DAY), end)):
            daily = json.loads(payload)
            rows.extend(dict(r, day=day, updated=updated) for r in daily)
            # A pre-upgrade report can have 100% of its old, smaller source
            # set. Do not imply coverage of newly introduced intervals.
            names = set(quality_calendar.FUTURES + quality_calendar.SPOT)
            if not quality_calendar._week(_begin(day),now):
                names.remove('1w')
            seen = {}
            for r in daily:
                seen.setdefault(r['symbol'],set()).add(r['name'])
            for symbol, recorded in seen.items():
                rows.extend(dict(day=day, updated=None, symbol=symbol,name=name,expected=None,count=None,missing=None)
                            for name in sorted(names-recorded))
        jobs = _jobs(db)['rows']
    historical = [s for s, in db.execute('SELECT DISTINCT symbol FROM trade_gaps')] if db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='trade_gaps'").fetchone() else []
    return dict(today=event_day(now), end=end, earliest=EARLIEST, auto=enabled, days=rows, jobs=jobs,
                symbols=symbols, tradeSymbols=historical, trades=result.pop('trades'),
                delays=stream_quality.delays(db, now), summary=dict(result, missing=sum(r['missing'] or 0 for r in rows)))
