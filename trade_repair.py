"""Investigate aggregate-trade ID jumps without inventing trades or updating live quotes."""

import json
import re
from decimal import Decimal
from http.client import HTTPException
from typing import NamedTuple, Optional
from urllib.error import HTTPError

import storage


DAY = 86_400_000
GRACE = 15_000
REST_PAGE = 1000
DAILY_PAGE = 10_000
MAX_ID = 2**63-1
REST_RETRY = (60_000, 300_000)
DAILY_RETRY = (900_000, 3_600_000, 6*3_600_000, 12*3_600_000, DAY)
LEGACY = re.compile(r'成交序号跳跃 ([0-9]{1,19})–([0-9]{1,19}) · 待核实')
NUMBER = re.compile(r'[0-9]{1,24}(?:\.[0-9]{1,24})?')


class Gap(NamedTuple):
    id: Optional[int]
    symbol: str
    market: str
    first: int
    last: int
    cursor: int
    lower: int  # exchange timestamps of the bounding websocket prints
    upper: int
    day: int    # UTC day currently being checked, not the receipt day
    state: str
    attempts: int
    due: int
    updated: int
    error: str


def _save(db, gap):
    if gap.id is None:
        db.execute('INSERT INTO trade_gaps VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', gap)
    else:
        db.execute('''UPDATE trade_gaps SET first_id=?,last_id=?,cursor=?,lower_ms=?,upper_ms=?,
                      day=?,state=?,attempts=?,due=?,updated=?,error=? WHERE id=?''', (*gap[3:], gap.id))


def _new(symbol, market, first, last, lower, upper):
    return Gap(None, symbol, market, first, last, first, lower, upper, lower//DAY,
               'pending', 0, upper+GRACE, upper, '')


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS trade_watermarks(
            symbol TEXT, market TEXT, since INTEGER, high INTEGER, stamp INTEGER,
            PRIMARY KEY(symbol,market)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS trade_gaps(
            id INTEGER PRIMARY KEY, symbol TEXT, market TEXT, first_id INTEGER, last_id INTEGER,
            cursor INTEGER, lower_ms INTEGER, upper_ms INTEGER, day INTEGER, state TEXT,
            attempts INTEGER, due INTEGER, updated INTEGER, error TEXT);
        CREATE INDEX IF NOT EXISTS trade_due ON trade_gaps(due)
            WHERE state IN ('pending','daily');
        CREATE INDEX IF NOT EXISTS trade_late ON trade_gaps(symbol,market,first_id)
            WHERE state IN ('pending','daily','unavailable');
        CREATE INDEX IF NOT EXISTS trade_recent ON trade_gaps(updated DESC,id DESC);
    ''')
    with db:
        # A first post-upgrade trade may be the end of an outage. Respect the
        # old watch boundary; never bridge a previous, cancelled subscription.
        for symbol, name, since, stamp, raw in db.execute('''SELECT w.symbol,l.name,w.since,l.updated,l.payload
                FROM stream_watch w JOIN latest l ON l.symbol=w.symbol WHERE l.name IN ('aggTrade','spot_aggTrade')
                AND l.updated>=w.since'''):
            try:
                prior = json.loads(raw).get('id')
            except (ValueError, TypeError, AttributeError):
                continue
            if type(prior) is int and 0 <= prior <= MAX_ID:
                # An older image may have continued logging prints during a
                # rollback without knowing about our watermark table.
                db.execute('''INSERT INTO trade_watermarks VALUES(?,?,?,?,?) ON CONFLICT(symbol,market)
                              DO UPDATE SET since=excluded.since,high=excluded.high,stamp=excluded.stamp
                              WHERE excluded.since<>since OR (excluded.high>high AND excluded.stamp>=stamp)''',
                           (symbol, 'spot' if name.startswith('spot_') else 'futures', since, prior, stamp))
        if not db.execute("INSERT OR IGNORE INTO settings VALUES('trade_recovered',0)").rowcount:
            return
        # Old jumps were based on a latest quote (not a monotone cursor). We
        # cannot know which IDs subsequently arrived and were already archived.
        for symbol, channel, start, end, reason in db.execute('''SELECT symbol,channel,started,ended,reason
                FROM stream_interruptions WHERE channel IN ('spot:aggTrade','futures:aggTrade')
                AND ended>=started ORDER BY id'''):
            match = LEGACY.fullmatch(reason)
            if match and 0 <= int(match[1]) <= int(match[2]) < MAX_ID:
                gap = _new(symbol, channel.split(':')[0], int(match[1]), int(match[2]), start, end)
                _save(db, gap._replace(state='legacy', due=0, error='旧版跳号，需人工核对归档，未自动补写'))


def _late(db, symbol, market, uid, stamp):
    # Do not re-download a delayed websocket print, even if a repair call is
    # currently in flight. Only missing subranges are eligible for new work.
    row = db.execute('''SELECT * FROM trade_gaps WHERE symbol=? AND market=? AND first_id<=?
        AND cursor<=? AND last_id>=? AND ? BETWEEN lower_ms AND upper_ms
        AND state IN ('pending','daily','unavailable')
        ORDER BY first_id DESC LIMIT 1''', (symbol, market, uid, uid, uid, stamp)).fetchone()
    if not row:
        return
    gap = Gap(*row)
    updated = max(stamp, gap.updated)
    if uid == gap.cursor:
        gap = gap._replace(cursor=uid+1)
        if uid == gap.last:
            gap = gap._replace(state='done', error='')
    else:
        if uid < gap.last:
            _save(db, gap._replace(id=None, first=uid+1, cursor=uid+1, updated=updated))
        gap = gap._replace(last=uid-1)
    _save(db, gap._replace(updated=updated))


def valid_print(row):
    return (type(row.get('a')) is int and 0 <= row['a'] <= MAX_ID and type(row.get('T')) is int
            and type(row.get('m')) is bool and all(isinstance(row.get(k), str) and NUMBER.fullmatch(row[k])
            and Decimal(row[k]) > 0 for k in ('p','q')) and ('f' not in row and 'l' not in row or
            type(row.get('f')) is int and type(row.get('l')) is int and 0 <= row['f'] <= row['l'] <= MAX_ID))


def observe(db, symbol, market, trade_id, stamp):
    """Call for every valid WS trade including late ones, inside the ingest transaction."""
    if (type(trade_id) is not int or not 0 <= trade_id <= MAX_ID or type(stamp) is not int
            or not 1483228800000 <= stamp < 253402300800000 or market not in ('spot', 'futures')):
        return
    row = db.execute('''SELECT w.since,t.high,t.stamp FROM stream_watch w LEFT JOIN trade_watermarks t
        ON t.symbol=w.symbol AND t.market=? AND t.since=w.since WHERE w.symbol=?''', (market, symbol)).fetchone()
    if not row or stamp < row[0] or row[1] is not None and trade_id <= row[1]:
        _late(db, symbol, market, trade_id, stamp)
        return
    since, high, previous = row
    if high is not None and trade_id > high+1:
        gap = _new(symbol, market, high+1, trade_id-1, min(previous, stamp), max(previous, stamp))
        # Avoid scheduling unbounded remote work on relistings or malformed
        # sequence resets. The operator can explicitly resume such a range.
        if gap.upper-gap.lower > 30*DAY or gap.last-gap.first+1 >= 50_000_000:
            gap = gap._replace(state='unavailable', error='跨度异常，需人工确认后重试')
        _save(db, gap)
    db.execute('''INSERT INTO trade_watermarks VALUES(?,?,?,?,?) ON CONFLICT(symbol,market)
                  DO UPDATE SET since=excluded.since, high=excluded.high, stamp=excluded.stamp''',
               (symbol, market, since, trade_id, stamp))


def _validated(rows, gap, last, limit):
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError('聚合成交页无效')
    previous, stamp = gap.cursor-1, 0
    result = []
    for row in rows:
        if (not isinstance(row, dict) or row.get('s', gap.symbol) != gap.symbol
                or row.get('symbol', gap.symbol) != gap.symbol
                or any(type(row.get(k)) is not int or not 0 <= row[k] <= MAX_ID for k in ('a','T','f','l'))
                or row['f'] > row['l'] or row['a'] <= previous or row['T'] < stamp
                or type(row.get('m')) is not bool or type(row.get('M', False)) is not bool
                or any(not isinstance(row.get(k), str) or not NUMBER.fullmatch(row[k]) or not Decimal(row[k])
                       for k in ('p','q'))):
            raise ValueError('聚合成交字段无效')
        previous, stamp = row['a'], row['T']
        if previous <= last:
            if not gap.lower <= stamp <= gap.upper:
                raise ValueError('聚合成交时间超出观测区间')
            # Non-finite values in optional fields must not poison the SQL
            # transaction and repeatedly starve jobs for other symbols.
            storage.encode(row)
            result.append(row)
    return result


def _defer(gap, now, error):
    delays = DAILY_RETRY if gap.state == 'daily' else REST_RETRY
    if gap.attempts < len(delays):
        return gap._replace(attempts=gap.attempts+1, due=now+delays[gap.attempts], error=error)
    if gap.state == 'pending':
        return gap._replace(state='daily', attempts=0, due=max(now, (gap.day+1)*DAY), error='等待日包核验')
    return gap._replace(state='unavailable', error=error+'，未确认该区段完整')


def _missing(gap, now):
    if gap.state != 'daily':
        return _defer(gap, now, '接口未返回对应序号')
    if gap.day < gap.upper//DAY:
        return gap._replace(day=gap.day+1, attempts=0, due=max(now, (gap.day+2)*DAY), error='继续核对下一 UTC 日')
    return gap._replace(state='unavailable', error='日包无对应记录，不等于漏采')


def _advance(db, gap, rows, last, now):
    # A sparse response is not proof that skipped IDs were never traded.
    # Keep each hole open; advance the dense prefix in-place for large outages.
    current = gap._replace(updated=now)
    source = 'daily-repair' if gap.state == 'daily' else 'rest-repair'
    received = storage.now_ms()
    recovered = 0
    for row in rows:
        uid = row['a']
        if uid > current.cursor:
            _save(db, _missing(current._replace(last=uid-1), now))
            current = current._replace(id=None, first=uid)
        recovered += storage.queue_event(db, source, gap.market, gap.symbol, 'aggTrade',
                                         row['T'], received, row, uid)
        current = current._replace(cursor=uid+1)
    if recovered:
        db.execute("UPDATE settings SET value=CAST(value AS INTEGER)+? WHERE key='trade_recovered'", (recovered,))
    if current.cursor <= last:
        _save(db, _missing(current._replace(last=last), now))
        if last == gap.last:
            return
        current = current._replace(id=None, first=last+1, cursor=last+1)
    if current.cursor > gap.last:
        current = current._replace(state='done')
    _save(db, current._replace(attempts=0, due=now, error=''))


def repair_one(db, root, now, request, stop, *, recent=None):
    """At most one request/page per invocation. Use a dedicated connection."""
    if db.in_transaction:
        raise RuntimeError('成交核对需要独立空闲连接')
    symbols = storage.watchlist(db, now)
    if not symbols or stop and stop.is_set():
        return
    marks = ','.join('?' for _ in symbols)
    mode = '' if recent is None else "AND (state='pending' AND lower_ms>?)=?"
    params = () if recent is None else (now-2*DAY, recent)
    row = db.execute(f'''SELECT * FROM trade_gaps WHERE state IN ('pending','daily') AND due<=? {mode}
                         AND symbol IN ({marks}) ORDER BY due,id LIMIT 1''', (now, *params, *symbols)).fetchone()
    if not row:
        return
    original = gap = Gap(*row)
    if gap.state == 'pending' and gap.lower <= now-2*DAY:
        gap = gap._replace(state='daily', attempts=0)
    daily = gap.state == 'daily'
    limit = min(DAILY_PAGE if daily else REST_PAGE, gap.last-gap.cursor+1)
    last = gap.cursor+limit-1
    failed = None
    try:
        if daily:
            import official
            rows = official.load(root, gap.market, gap.symbol, storage.event_day(gap.day*DAY), 'aggTrade',
                                 start_id=gap.cursor, end_id=last, stop=stop)['rows']
        else:
            endpoint = ((storage.public.BASE, '/fapi/v1/aggTrades') if gap.market == 'futures'
                        else (storage.public.SPOT, '/api/v3/aggTrades'))
            rows = request(*endpoint, symbol=gap.symbol, fromId=gap.cursor, limit=limit)
        rows = _validated(rows, gap, last, limit)
    except (HTTPException, OSError, ValueError) as exc:
        message = '日包暂不可用或校验失败' if daily else '成交接口暂不可用或响应异常'
        failed = _defer(gap, now, message)
        if isinstance(exc, HTTPError) and exc.code in (418, 429):
            # The collector also applies its exchange-wide Retry-After policy.
            failed = failed._replace(due=max(now+60_000, failed.due))
    if stop and stop.is_set():
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if (db.execute('SELECT * FROM trade_gaps WHERE id=?', (gap.id,)).fetchone() != original
                or gap.symbol not in storage.watchlist(db, now)):
            return  # late print, watch edit, or another worker won the race
        if failed:
            _save(db, failed._replace(updated=now))
        else:
            _advance(db, gap, rows, last, now)


def retry(db, id, now):
    if type(id) is not int or not 0 < id <= MAX_ID or not db.execute('''UPDATE trade_gaps SET
            state='pending', attempts=0, due=?, day=lower_ms/?, updated=?, error=''
            WHERE id=? AND state='unavailable' ''', (now, DAY, now, id)).rowcount:
        raise ValueError('只可重试未能核实的成交区段，请刷新后再试')


def status(db, now):
    result = dict(trades=[], pending=0, recovered=0, failed=0)
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='trade_gaps'").fetchone():
        return result
    active = set(storage.watchlist(db, now))
    row = db.execute("SELECT value FROM settings WHERE key='trade_recovered'").fetchone()
    result['recovered'] = int(row[0]) if row else 0
    for symbol, state, count in db.execute('''SELECT symbol,state,count(*) FROM trade_gaps
            WHERE state IN ('pending','daily','unavailable') GROUP BY symbol,state'''):
        if state == 'unavailable':
            result['failed'] += count
        elif symbol in active:
            result['pending'] += count
    for row in db.execute('SELECT * FROM trade_gaps ORDER BY updated DESC,id DESC LIMIT 100'):
        gap = Gap(*row)
        paused = gap.state in ('pending', 'daily') and gap.symbol not in active
        result['trades'].append(dict(id=gap.id, symbol=gap.symbol, market=gap.market, first=gap.first,
                                     last=gap.last, next=gap.cursor, state='paused' if paused else gap.state,
                                     updated=gap.updated, error=gap.error))
    return result
