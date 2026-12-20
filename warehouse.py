"""Incremental, read-only Parquet projection. The original manifest remains authoritative.

Only minute features, compact contiguous trade-ID runs and duplicate evidence live in
SQLite. A trade export resolves its raw IDs against the *current* archive catalog.
"""

import csv
import hashlib
import io
import json
import logging
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import closing
from decimal import Context, Decimal
from typing import NamedTuple

import archive
import backup
import compaction
import history
import trade_repair
from storage import CORE, DATA, DAY, MINUTE, SYMBOL, database, now_ms


ELIGIBLE = "(kind='aggTrade' AND market IN ('spot','futures') OR market='futures' AND kind IN ('depth20','forceOrder'))"
SOURCES = ('websocket', 'rest-repair', 'daily-repair', 'rest', 'daily')
LARGE = 100_000
SEED_BATCH = 512
WRITE_BATCH = 2048
PAGE = 200
MAX_PART = 64 * 1024**2
READ_BUDGET = 32 * 1024**2
MAX_READ_PARTS = 48
MAX_READ_ROWS = 2*compaction.MAX_ROWS
RETRY = 15 * MINUTE
MIN_STAMP = 1_483_228_800_000
MAX_STAMP = 253_402_300_800_000


def initialize(db):
    # The raw IDs of a (partition day, venue, kind) are appended monotonically.
    # Compaction coalesces complete parts without changing these IDs. A high
    # water mark therefore survives both an archive rename and a writer rollback.
    db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS warehouse_state(
            id INTEGER PRIMARY KEY CHECK(id=1), seed TEXT, updated INTEGER, paused INTEGER,
            processed INTEGER, invalid INTEGER, last_day TEXT);
        INSERT OR IGNORE INTO warehouse_state VALUES(1,'',NULL,0,0,0,NULL);
        CREATE TABLE IF NOT EXISTS warehouse_groups(
            day TEXT, market TEXT, kind TEXT, through INTEGER NOT NULL DEFAULT 0, horizon INTEGER NOT NULL,
            touched INTEGER NOT NULL DEFAULT 0, retry INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(day,market,kind)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS warehouse_schedule ON warehouse_groups(touched,day DESC)
            WHERE through<horizon;
        CREATE TRIGGER IF NOT EXISTS warehouse_notify AFTER INSERT ON archive_parts
            WHEN (NEW.kind='aggTrade' AND NEW.market IN ('spot','futures'))
              OR (NEW.market='futures' AND NEW.kind IN ('depth20','forceOrder')) BEGIN
            INSERT INTO warehouse_groups(day,market,kind,horizon) VALUES(NEW.day,NEW.market,NEW.kind,NEW.last_id)
            ON CONFLICT(day,market,kind) DO UPDATE SET horizon=excluded.horizon WHERE excluded.horizon>horizon;
        END;
        CREATE TABLE IF NOT EXISTS warehouse_depth(
            symbol TEXT, t INTEGER, received INTEGER, observed INTEGER, bids REAL, asks REAL,
            bid_wall REAL, ask_wall REAL, concentration REAL, spread_bps REAL,
            PRIMARY KEY(symbol,t)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS warehouse_force(
            symbol TEXT, t INTEGER, received INTEGER, long_usd REAL, short_usd REAL, snapshots INTEGER,
            PRIMARY KEY(symbol,t)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS warehouse_force_keys(
            symbol TEXT, stamp INTEGER, identity TEXT, PRIMARY KEY(symbol,stamp,identity)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS warehouse_minutes(
            market TEXT, symbol TEXT, t INTEGER, buys REAL, sells REAL, large_buys REAL, large_sells REAL,
            trades INTEGER, conflicts INTEGER, trade_received INTEGER,
            PRIMARY KEY(market,symbol,t)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS warehouse_runs(
            market TEXT, symbol TEXT, lo INTEGER, hi INTEGER, t INTEGER, day TEXT, first_raw INTEGER, last_raw INTEGER,
            PRIMARY KEY(market,symbol,lo)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS warehouse_by_day ON warehouse_runs(market,symbol,t/86400000,lo);
        CREATE TABLE IF NOT EXISTS warehouse_duplicates(
            market TEXT, symbol TEXT, uid INTEGER, t INTEGER, mask INTEGER, conflict INTEGER,
            PRIMARY KEY(market,symbol,uid)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS warehouse_conflict_insert AFTER INSERT ON warehouse_duplicates
            WHEN NEW.conflict=1 BEGIN
            UPDATE warehouse_minutes SET conflicts=conflicts+1
                WHERE market=NEW.market AND symbol=NEW.symbol AND t=NEW.t;
        END;
        CREATE TRIGGER IF NOT EXISTS warehouse_conflict_change AFTER UPDATE ON warehouse_duplicates
            WHEN OLD.conflict=0 AND NEW.conflict=1 BEGIN
            UPDATE warehouse_minutes SET conflicts=conflicts+1
                WHERE market=NEW.market AND symbol=NEW.symbol AND t=NEW.t;
        END;
        COMMIT;
    ''')


def _ready(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='warehouse_state'").fetchone()


def _seed(db):
    # Walk the old catalog once, not within the initialization transaction. New
    # inserts are notified by the trigger even if they sort before the cursor.
    after = db.execute('SELECT seed FROM warehouse_state WHERE id=1').fetchone()[0]
    if after is None:
        return False
    rows = db.execute(f'''SELECT path,day,market,kind,last_id,{ELIGIBLE} FROM archive_parts
                          WHERE path>? ORDER BY path LIMIT ?''', (after, SEED_BATCH)).fetchall()
    groups = {}
    for _, day, market, kind, last, eligible in rows:
        if eligible:
            key = day, market, kind
            groups[key] = max(groups.get(key,0), last)
    with db:
        db.executemany('''INSERT INTO warehouse_groups(day,market,kind,horizon) VALUES(?,?,?,?)
            ON CONFLICT(day,market,kind) DO UPDATE SET horizon=excluded.horizon WHERE excluded.horizon>horizon''',
                       [(*key, hi) for key,hi in groups.items()])
        db.execute('UPDATE warehouse_state SET seed=? WHERE id=1', (rows[-1][0] if len(rows)==SEED_BATCH else None,))
    return len(rows)==SEED_BATCH


def _part(db, group, raw_id, *, exact=False):
    # A run/cursor may have moved into a larger part since the last operation.
    start = archive.part_path(group,1,1).rsplit('-',2)[0]+'-'
    anchor = f'{start}{raw_id:020d}~'
    row = db.execute(f'''SELECT {compaction.COLUMNS} FROM archive_parts
        WHERE path BETWEEN ? AND ? ORDER BY path DESC LIMIT 1''', (start,anchor)).fetchone()
    if not exact and (not row or row[5] < raw_id):
        row = db.execute(f'''SELECT {compaction.COLUMNS} FROM archive_parts
            WHERE path BETWEEN ? AND ? ORDER BY path LIMIT 1''', (anchor,start+'~')).fetchone()
    if not row:
        raise ValueError('分片已变动，等待重试。')
    part = compaction.Part(*row)
    if (part.group != group or type(part.size) is not int or not 0 < part.size <= MAX_PART
            or type(part.rows) is not int or not 0 < part.rows <= compaction.MAX_ROWS
            or exact and not part.first <= raw_id <= part.last):
        raise ValueError('分片超过单次处理上限或索引不一致。')
    return part


def _verified(part, root):
    backup._file(part.file(root))
    pa, _ = archive._arrow()
    try:
        return part.read(root)
    except pa.ArrowException as error:
        raise ValueError('分片无法校验。') from error


def _valid_stamp(value):
    return type(value) is int and MIN_STAMP <= value < MAX_STAMP


def _decode(row):
    raw = row['payload']
    if (not isinstance(raw,str) or len(raw)>16384 or not _valid_stamp(row['received'])
            or not _valid_stamp(row['event_time']) or row['event_time'] > row['received']+5000
            or not isinstance(row['symbol'],str)
            or not SYMBOL.fullmatch(row['symbol']) or row['source'] not in SOURCES):
        raise ValueError
    data = json.loads(raw)
    if (not isinstance(data,dict) or data.get('s',row['symbol']) != row['symbol']
            or data.get('symbol',row['symbol']) != row['symbol']):
        raise ValueError
    return data


def _positive(value):
    x = float(value)
    if isinstance(value,bool) or not 1e-30 <= x <= 1e30:
        raise ValueError
    return x


def _depth(row, data):
    symbol, observed = row['symbol'], row['event_time']
    bucket = 5000 if symbol in CORE else 15000
    minute = observed//MINUTE*MINUTE
    if observed < minute+MINUTE-bucket:
        return None

    def levels(side):
        if not isinstance(side,list) or not side or any(not isinstance(x,list) or len(x)!=2 for x in side[:10]):
            raise ValueError
        first = side[:10]
        money = [_positive(p)*_positive(q) for p,q in first]
        return _positive(first[0][0]), round(math.fsum(money),2), max(money)
    bid, bids, bid_wall = levels(data.get('bids',data.get('b')))
    ask, asks, ask_wall = levels(data.get('asks',data.get('a')))
    if ask < bid or not bids or not asks:
        raise ValueError
    return (symbol, minute, row['received'], observed, bids, asks, bid_wall, ask_wall,
            min(1.0,(bid_wall+ask_wall)/(bids+asks)), 20000*(ask-bid)/(ask+bid))


def _force(row, data):
    order = data['o']
    if (not isinstance(order,dict) or order['s'] != row['symbol'] or order['S'] not in ('BUY','SELL')
            or not _valid_stamp(order['T']) or order['T'] > row['received']+5000):
        raise ValueError
    value = _positive(order['ap'])*_positive(order['z'])
    long = order['S']=='SELL'
    # The exchange supplies a snapshot, not a unique ID for every liquidation.
    identity = json.dumps([data.get('E'),*[order.get(k) for k in ('S','p','q','ap','z','X')]],
                          separators=(',',':'),allow_nan=False)
    if len(identity)>512:
        raise ValueError
    return row['symbol'], order['T'], identity, row['received'], value if long else 0., 0. if long else value


class Trade(NamedTuple):
    symbol: str
    uid: int
    raw: int
    t: int
    received: int
    source: str
    price: str
    quantity: str
    sell: bool

    @property
    def minute(self):
        return self.t//MINUTE*MINUTE

    def signature(self):
        return self.t, Decimal(self.price), Decimal(self.quantity), self.sell


def _trade(row, data):
    if not trade_repair.valid_print(data) or not _valid_stamp(data['T']) or data['T'] > row['received']+5000:
        raise ValueError
    return Trade(row['symbol'],data['a'],row['id'],data['T'],row['received'],row['source'],data['p'],data['q'],data['m'])


def _parse(row):
    try:
        data = _decode(row)
        if row['kind']=='aggTrade':
            return _trade(row,data)
        if row['kind']=='depth20':
            return _depth(row,data)
        return _force(row,data)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        return False  # keep malformed raw data, do not treat as a zero observation


class Run(NamedTuple):
    lo: int
    hi: int
    t: int
    day: str
    first_raw: int
    last_raw: int


RUN_COLS = 'lo,hi,t,day,first_raw,last_raw'


class _Originals:
    """Bound each page/batch by compressed file bytes as well as trade count."""

    def __init__(self):
        self.wanted = defaultdict(dict)
        self.size = self.rows = 0
        self.parts = {}

    def add(self, db, market, key, run):
        if run not in self.parts:
            part = _part(db, (run.day, market, 'aggTrade'), run.first_raw, exact=True)
            # A run never crosses an input part. Compaction may only join parts.
            if not run.first_raw <= run.last_raw <= part.last:
                raise ValueError('成交索引与分片不一致。')
            if part not in self.wanted:
                if self.wanted and (len(self.wanted) >= MAX_READ_PARTS or self.size+part.size > READ_BUDGET
                                    or self.rows+part.rows > MAX_READ_ROWS):
                    return False
                self.size += part.size
                self.rows += part.rows
            self.parts[run] = part
        self.wanted[self.parts[run]][key] = run
        return True

    def load(self, root):
        result = {}
        for part, wanted in self.wanted.items():
            table = _verified(part,root)
            ids = table['id'].to_pylist()
            start = bisect_left(ids, min(r.first_raw for r in wanted.values()))
            end = bisect_right(ids, max(r.last_raw for r in wanted.values()))
            for pos in range(start, end, WRITE_BATCH):
                for row in table.slice(pos, min(end-pos, WRITE_BATCH)).to_pylist():
                    item = _parse(row)
                    if not item:
                        continue
                    key = item.symbol, item.uid
                    run = wanted.get(key)
                    if run and run.first_raw <= item.raw <= run.last_raw and item.minute == run.t:
                        result[key] = item
            del table
            if not wanted.keys() <= result.keys():
                raise ValueError('成交原文校验失败。')
        return result


def _existing(db, market, item, cache):
    # Most input is sequential. Seek once for the entire gap preceding the
    # next known run, not once per trade. Sparse late IDs never scan the gap.
    symbol, uid = item.symbol, item.uid
    if symbol in cache:
        lo, hi, run = cache[symbol]
        if lo <= uid <= hi:
            return run
    row = db.execute(f'''SELECT {RUN_COLS} FROM warehouse_runs WHERE market=? AND symbol=? AND lo<=?
                          ORDER BY lo DESC LIMIT 1''', (market,symbol,uid)).fetchone()
    if row and row[1] >= uid:
        run = Run(*row)
        cache[symbol] = run.lo,run.hi,run
        return run
    following = db.execute('''SELECT lo FROM warehouse_runs WHERE market=? AND symbol=? AND lo>?
                              ORDER BY lo LIMIT 1''', (market,symbol,uid)).fetchone()
    cache[symbol] = (uid, following[0]-1 if following else trade_repair.MAX_ID, None)
    return None


def _plan_trades(db, root, part, items):
    # No writer lock during parsing, index probes or original-file verification.
    originals, known, accepted, duplicates = _Originals(), {}, {}, []
    runs, open_run, minutes = [], {}, {}
    arithmetic = Context(prec=96)  # up to 48 digits in each trade_repair.NUMBER
    used = 0
    for item in items:
        if item:
            symbol, uid = key = item.symbol, item.uid
            prior = None if key in accepted else _existing(db, part.market, item, known)
            if prior and not originals.add(db, part.market, key, prior):
                break  # next transaction resumes precisely before this row
            if prior or key in accepted:
                duplicates.append(item)
                open_run.pop(symbol, None)
            else:
                accepted[key] = item
                previous = open_run.get(symbol)
                if previous and previous[3]+1 == uid and previous[4] == item.minute:
                    previous[3], previous[7] = uid, item.raw
                else:
                    current = [part.market,symbol,uid,uid,item.minute,part.day,item.raw,item.raw]
                    open_run[symbol] = current
                    runs.append(current)
                sums = minutes.setdefault((symbol,item.minute), [0.,0.,0.,0.,0,0])
                value = arithmetic.multiply(Decimal(item.price),Decimal(item.quantity))
                sums[int(item.sell)] += float(value)
                if value >= LARGE:
                    sums[2+int(item.sell)] += float(value)
                sums[4] += 1
                sums[5] = max(sums[5],item.received)
        used += 1
    accepted.update(originals.load(root))
    evidence = []
    for item in duplicates:
        original = accepted[item.symbol,item.uid]
        mask = (1 << SOURCES.index(original.source)) | (1 << SOURCES.index(item.source))
        evidence.append((part.market,item.symbol,item.uid,original.minute,mask,item.signature()!=original.signature()))
    stats = [(part.market,symbol,t,*values) for (symbol,t),values in minutes.items()]
    return used, (runs, stats, evidence)


def _write_trades(db, runs, stats, evidence):
    db.executemany('INSERT INTO warehouse_runs VALUES(?,?,?,?,?,?,?,?)', runs)
    db.executemany('''INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,0,?)
        ON CONFLICT(market,symbol,t) DO UPDATE SET buys=buys+excluded.buys, sells=sells+excluded.sells,
        large_buys=large_buys+excluded.large_buys, large_sells=large_sells+excluded.large_sells,
        trades=trades+excluded.trades, trade_received=max(trade_received,excluded.trade_received)''', stats)
    db.executemany('''INSERT INTO warehouse_duplicates VALUES(?,?,?,?,?,?)
        ON CONFLICT(market,symbol,uid) DO UPDATE SET mask=mask|excluded.mask,
        conflict=max(conflict,excluded.conflict)''', evidence)


def _write_force(db, items):
    for item in items:
        if not item:
            continue
        symbol, stamp, identity, received, long, short = item
        added = db.execute('INSERT OR IGNORE INTO warehouse_force_keys VALUES(?,?,?)', (symbol,stamp,identity))
        if added.rowcount:
            db.execute('''INSERT INTO warehouse_force VALUES(?,?,?,?,?,1)
                ON CONFLICT(symbol,t) DO UPDATE SET received=max(received,excluded.received),
                long_usd=long_usd+excluded.long_usd, short_usd=short_usd+excluded.short_usd, snapshots=snapshots+1''',
                       (symbol,stamp//MINUTE*MINUTE,received,long,short))


def _pressure(db, root):
    import pressure
    if db.execute('SELECT rows FROM queue_totals WHERE id=1').fetchone()[0] >= trade_repair.BURST_BACKLOG:
        return 2
    return pressure.level(root)


def _consume(db, root, part, through, now, stop):
    table = _verified(part,root)
    ids = table['id'].to_pylist()
    offset = bisect_right(ids, through)
    if offset == len(ids):
        raise ValueError('分片处理游标没有前进。')
    while offset < len(ids):
        level = _pressure(db, root) if stop is not None else 0
        if stop is not None and (stop.is_set() or level >= 2):
            return
        items = [_parse(row) for row in table.slice(offset, WRITE_BATCH).to_pylist()]
        used = len(items)
        if part.kind == 'aggTrade':
            used, planned = _plan_trades(db, root, part, items)
        last = ids[offset+used-1]
        with db:
            db.execute('BEGIN IMMEDIATE')
            if compaction.indexed(db, part.path) != part:
                return  # the next pass resumes on the replacement part
            changed = db.execute('''UPDATE warehouse_groups SET through=?,touched=?,retry=0
                WHERE day=? AND market=? AND kind=? AND through=?''', (last,now,*part.group,through))
            if changed.rowcount != 1:
                return
            if part.kind == 'aggTrade':
                _write_trades(db, *planned)
            elif part.kind == 'depth20':
                db.executemany('INSERT OR IGNORE INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)', filter(None,items))
            else:
                _write_force(db, items)
            db.execute('''UPDATE warehouse_state SET updated=?,processed=processed+?,invalid=invalid+?,last_day=?
                          WHERE id=1''', (now,used,items[:used].count(False),part.day))
        through, offset = last, offset+used
        if stop is not None and offset < len(ids) and stop.wait(0.1 if level == 1 else 0.025):
            return


def step(db, root, now, stop=None):
    """One bounded catalog page and at most one verified source part."""
    with archive.exclusive(root, 'warehouse'):
        more = _seed(db)
        item = db.execute('''SELECT day,market,kind,through FROM warehouse_groups
            WHERE through<horizon AND retry<=? ORDER BY touched,day DESC LIMIT 1''', (now,)).fetchone()
        if not item:
            return more
        group, through = item[:3], item[3]
        part = None
        try:
            # A merge between the predecessor probe and the next-part probe
            # can move unread IDs below the seek key. Pin only those two reads.
            with db:
                db.execute('BEGIN')
                part = _part(db, group, through+1)
            _consume(db, root, part, through, now, stop)
        except Exception:
            if part is None or compaction.indexed(db, part.path) == part:
                logging.exception('warehouse projection deferred for %s', group)
                with db:
                    db.execute('''UPDATE warehouse_groups SET retry=?,touched=? WHERE day=? AND market=? AND kind=?''',
                               (now+RETRY,now,*group))
        return True


def run(stop):
    with closing(database()) as db:
        while not stop.is_set():
            worked, level = False, 0
            try:
                level = _pressure(db, DATA)
                paused = level >= 2
                if db.execute('SELECT paused FROM warehouse_state WHERE id=1').fetchone()[0] != paused:
                    with db:
                        db.execute('UPDATE warehouse_state SET paused=? WHERE id=1', (paused,))
                if not paused:
                    worked = step(db, DATA, now_ms(), stop)
            except BlockingIOError:
                pass
            except Exception:
                logging.exception('warehouse worker interrupted')
            stop.wait((0.8 if level == 1 else 0.2) if worked else 5)


def status(db, now):
    result = dict(ready=False, state='unavailable', updated=None, processed=0, failed=0, pending=0, invalid=0,
                  lastDay=None, message='等待采集器初始化研究仓。')
    if not _ready(db):
        return result
    seed, updated, paused, processed, invalid, last = db.execute('''SELECT seed,updated,paused,processed,invalid,last_day
        FROM warehouse_state WHERE id=1''').fetchone()
    pending, failed = db.execute('''SELECT count(*),coalesce(sum(retry>0),0) FROM warehouse_groups
                                    WHERE through<horizon''').fetchone()
    if paused:
        state, message = 'waiting', '磁盘空间紧张或采集积压，研究仓已暂停，压力解除后自动继续。'
    elif failed:
        state, message = 'error', '部分分区暂时无法校验，将自动重试；其他分区继续处理。'
    elif seed is not None or pending:
        state, message = 'building', '正在增量处理已归档数据，当前结果可能不完整。'
    else:
        state, message = 'idle', '已处理当前归档，不包含尚未归档的实时队列。'
    result.update(ready=True,state=state,updated=updated,processed=processed,failed=failed,pending=pending,
                  invalid=invalid,lastDay=last,message=message)
    return result


FEATURES = ('t','buys','sells','cvd','largeBuys','largeSells','trades','conflicts','tradeReceived','tradeMinutes',
            'bids','asks','bidWall','askWall','concentration','spreadBps','imbalance','depthReceived',
            'longUsd','shortUsd','snapshots','forceReceived','forceMinutes')


def features(db, symbol, start, end, step, market='futures'):
    """Read [start,end) within the caller's snapshot. Missing observations stay missing."""
    result = {}
    if not _ready(db) or end <= start:
        return result
    if step < MINUTE or start % MINUTE or step % MINUTE or end-start > 90*DAY:
        raise ValueError('研究仓按整分钟查询，单次最多 90 天。')

    def row(t):
        if t not in result:
            result[t] = dict.fromkeys(FEATURES)
            result[t]['t'] = t
        return result[t]

    trade_sql = '''SELECT (t-?)/? AS slot,sum(buys),sum(sells),sum(large_buys),sum(large_sells),
                       sum(trades),sum(conflicts),max(trade_received),count(*) FROM warehouse_minutes
                   WHERE market=? AND symbol=? AND t>=? AND t<? GROUP BY slot'''
    for slot, buy, sell, large_buy, large_sell, n, conflicts, received, minutes in db.execute(
            trade_sql, (start,step,market,symbol,start,end)):
        row(start+slot*step).update(buys=buy,sells=sell,cvd=buy-sell,largeBuys=large_buy,largeSells=large_sell,
                                    trades=n,conflicts=conflicts,tradeReceived=received,tradeMinutes=minutes)
    if market != 'futures':
        return result
    force_sql = '''SELECT (t-?)/? AS slot,sum(long_usd),sum(short_usd),sum(snapshots),max(received),count(*)
                   FROM warehouse_force WHERE symbol=? AND t>=? AND t<? GROUP BY slot'''
    for slot, long, short, n, received, minutes in db.execute(force_sql, (start,step,symbol,start,end)):
        row(start+slot*step).update(longUsd=long,shortUsd=short,snapshots=n,forceReceived=received,forceMinutes=minutes)
    # Only the final minute's terminal 5/15-second bucket stands in for a
    # period close. Never carry a stale book across a missing observation.
    stamps = range(start+step-MINUTE,end,step)
    for offset in range(0,len(stamps),512):
        keys = stamps[offset:offset+512]
        marks = ','.join('?' for _ in keys)
        depth_sql = f'''SELECT t,received,bids,asks,bid_wall,ask_wall,concentration,spread_bps
                        FROM warehouse_depth WHERE symbol=? AND t IN ({marks})'''
        for t, received, bids, asks, bid, ask, concentration, spread in db.execute(depth_sql, (symbol,*keys)):
            row(t+MINUTE-step).update(bids=bids,asks=asks,bidWall=bid,askWall=ask,concentration=concentration,
                                      spreadBps=spread,imbalance=(bids-asks)/(bids+asks),depthReceived=received)
    return result


def _trade_page(db, root, symbol, market, start, cursor):
    # Include a possible run straddling the cursor. The expression index uses
    # UTC transaction day, not the archive's event day; IDs can be sparse.
    where = 'FROM warehouse_runs WHERE market=? AND symbol=? AND t/86400000=?'
    args = market,symbol,start//DAY
    previous = db.execute(f'SELECT lo {where} AND lo<=? ORDER BY lo DESC LIMIT 1', (*args,cursor)).fetchone()
    runs = db.execute(f'SELECT {RUN_COLS} {where} AND lo>=? ORDER BY lo LIMIT ?',
                      (*args,previous[0] if previous else cursor,PAGE+2)).fetchall()
    evidence, originals, more = {}, _Originals(), None
    for record in runs:
        run = Run(*record)
        for uid in range(max(run.lo,cursor), run.hi+1):
            if len(evidence) >= PAGE or not originals.add(db,market,(symbol,uid),run):
                more = str(uid)
                break
            evidence[uid] = db.execute('''SELECT mask,conflict FROM warehouse_duplicates
                WHERE market=? AND symbol=? AND uid=?''', (market,symbol,uid)).fetchone()
        if more:
            break
    history._release(db)
    items = originals.load(root)
    rows = []
    for uid, info in evidence.items():
        item = items[symbol,uid]
        mask, conflict = info or (1 << SOURCES.index(item.source), False)
        rows.append(dict(id=str(uid),t=item.t,received=item.received,side='sell' if item.sell else 'buy',
                         price=item.price,quantity=item.quantity,source=item.source,
                         sources=[s for i,s in enumerate(SOURCES) if mask & (1 << i)], conflict=bool(conflict)))
    return rows, more


def _csv(page, cursor):
    if not page['rows']:
        raise ValueError('当前页没有可导出的记录。')
    name = f"{page['symbol']}-{page['market']}-{page['view']}-{page['day']}-{cursor}.csv"
    out = io.StringIO(newline='')
    writer = csv.writer(out)
    fields = tuple(page['rows'][0])
    writer.writerow(fields)
    for row in page['rows']:
        writer.writerow('|'.join(row[k]) if k=='sources' else history._csv_cell(row[k]) for k in fields)
    return name, 'text/csv; charset=utf-8', out.getvalue().encode('utf-8-sig')


def query(db, args, now, root=DATA):
    overview = status(db, now)
    if not args:
        return overview
    if not overview['ready']:
        raise ValueError(overview['message'])
    if (set(args)-{'symbol','market','day','view','cursor','format','snapshot'} or
            not all(isinstance(v,str) and 0 < len(v) <= 64 for v in args.values())):
        raise ValueError('研究仓查询参数无效。')
    symbol, market, day = args.get('symbol',''), args.get('market','futures'), args.get('day','')
    view, fmt = args.get('view','minutes'), args.get('format','json')
    if (not SYMBOL.fullmatch(symbol) or market not in ('spot','futures') or view not in ('minutes','trades')
            or fmt not in ('json','csv')):
        raise ValueError('请选择有效的币种、市场、数据类型及导出格式。')
    start, cursor = history._midnight(day), history._number(args.get('cursor','0'))
    if start < 0:
        raise ValueError('请选择有效的 UTC 日期。')
    if view == 'trades':
        try:
            rows, more = _trade_page(db, root, symbol, market, start, cursor)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise ValueError('成交归档已变动或校验失败，请重试；持续失败请检查归档状态。') from error
    else:
        data = features(db,symbol,start,start+DAY,MINUTE,market)
        history._release(db)
        keys = sorted(key for key in data if key >= cursor)
        rows = [data[key] for key in keys[:PAGE]]
        more = str(keys[PAGE]) if len(keys) > PAGE else None
    snapshot = hashlib.sha256(json.dumps([rows,more],separators=(',',':'),allow_nan=False).encode()).hexdigest()
    if 'snapshot' in args and args['snapshot'] != snapshot:
        raise ValueError('这批数据已更新，请重新查询后再下载。')
    page = dict(status=overview, symbol=symbol, market=market, day=day, view=view, rows=rows, next=more, snapshot=snapshot)
    return _csv(page,cursor) if fmt == 'csv' else page
