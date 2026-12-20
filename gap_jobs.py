"""Operator-requested, gap-only historical REST repairs, independent of live polling."""

import json
import logging
import re
from contextlib import closing
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from urllib.error import HTTPError

import quality_calendar as calendar
import pressure
import series_quality
import storage
from storage import DAY, DERIVATIVES, WIDTH, encode, event_day, now_ms, public, watchlist


NAMES = calendar.FUTURES + calendar.SPOT
LIMITS = dict(days=90, symbols=8, units=720, active=8)
PAGE = 240
RETRIES = (60_000, 300_000)
ACTIVE = "state IN ('pending','running','paused')"


def initialize(db):
    # No trigger on the market tables: an old image can keep collecting after rollback.
    db.executescript('''
        CREATE TABLE IF NOT EXISTS gap_jobs(
            id INTEGER PRIMARY KEY, symbols TEXT, names TEXT, start TEXT, end TEXT,
            state TEXT, created INTEGER, updated INTEGER, generation INTEGER DEFAULT 0,
            message TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS gap_active ON gap_jobs(updated,id)
            WHERE state IN ('pending','running','paused');
        CREATE INDEX IF NOT EXISTS gap_completed ON gap_jobs(updated DESC,id DESC)
            WHERE state IN ('done','error','cancelled');
        CREATE TABLE IF NOT EXISTS gap_items(
            job INTEGER, day TEXT, symbol TEXT, name TEXT, state TEXT DEFAULT 'pending',
            missing INTEGER, inserted INTEGER DEFAULT 0, remaining INTEGER, attempts INTEGER DEFAULT 0,
            updated INTEGER, message TEXT DEFAULT '', due INTEGER, cursor INTEGER DEFAULT 0,
            retries INTEGER DEFAULT 0, PRIMARY KEY(job,day,symbol,name)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS gap_due ON gap_items(job,due) WHERE state='pending';
        CREATE TABLE IF NOT EXISTS gap_faults(
            day TEXT, symbol TEXT, name TEXT, checked INTEGER,
            PRIMARY KEY(day,symbol,name)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS gap_recheck ON gap_faults(checked);
    ''')


def _ready(db):
    return db is not None and db.execute('''SELECT count(*) FROM sqlite_master WHERE type='table'
        AND name IN ('gap_jobs','gap_items','gap_faults')''').fetchone() == (3,)


def has_faults(db):
    return _ready(db) and bool(db.execute('SELECT 1 FROM gap_faults LIMIT 1').fetchone())


def _capacity(db):
    if db.execute('SELECT count(*) FROM gap_jobs WHERE '+ACTIVE).fetchone()[0] >= LIMITS['active']:
        raise ValueError('最多同时保留 8 个未结束的任务（含暂停）。')


def _choices(values, allowed, limit):
    return (isinstance(values, list) and 1 <= len(values) <= limit
            and all(isinstance(v, str) and v in allowed for v in values) and len(set(values)) == len(values))


def _admit(db, symbols, names, start, end):
    _capacity(db)
    for other_symbols, other_names in db.execute('SELECT symbols,names FROM gap_jobs WHERE '+ACTIVE+
                                                ' AND start<=? AND end>=?', (end, start)):
        if set(symbols).intersection(json.loads(other_symbols)) and set(names).intersection(json.loads(other_names)):
            raise ValueError('存在日期、交易对与来源重叠的未结束任务，请先查看任务进度。')


def _create(db, payload, now):
    symbols, names = payload['symbols'], payload['names']
    start, end = payload['start'], payload['end']
    if not _choices(symbols, watchlist(db, now), LIMITS['symbols']) or not _choices(names, NAMES, len(NAMES)):
        raise ValueError('请选择 1–8 个当前关注的交易对及要修补的数据源，不能重复。')
    try:
        first, last = calendar._begin(start), calendar._begin(end)
    except ValueError:
        raise ValueError('请选择有效的 UTC 日期。') from None
    days = (last-first)//DAY+1
    if start < '2017-01-01' or end >= event_day(now) or not 1 <= days <= LIMITS['days']:
        raise ValueError('请选择 2017 年起连续 1–90 个已结束的 UTC 日期。')
    if days*len(symbols)*len(names) > LIMITS['units']:
        raise ValueError('每天每币种每数据源算一个子项，单次最多 720 项。')
    _admit(db, symbols, names, start, end)
    uid = db.execute('''INSERT INTO gap_jobs(symbols,names,start,end,state,created,updated)
        VALUES(?,?,?,?,'pending',?,?)''', (encode(symbols), encode(names), start, end, now, now)).lastrowid
    db.executemany('INSERT INTO gap_items(job,day,symbol,name,updated,due) VALUES(?,?,?,?,?,?)',
                   ((uid, event_day(t), symbol, name, now, now) for t in range(first,last+DAY,DAY)
                    for symbol in symbols for name in names))
    return dict(id=uid)


def change(db, payload, now):
    """The authenticated handler owns BEGIN IMMEDIATE and the commit."""
    if not _ready(db) or not isinstance(payload, dict):
        raise ValueError('历史修补服务尚未就绪或请求格式错误。')
    action, uid = payload.get('action'), payload.get('id')
    if action == 'create' and set(payload) == {'action','symbols','names','start','end'}:
        return _create(db, payload, now)
    if set(payload) != {'action','id'} or type(uid) is not int or not 0 < uid < 2**63:
        raise ValueError('请检查任务编号和操作。')
    row = db.execute('SELECT state,symbols,names,start,end FROM gap_jobs WHERE id=?', (uid,)).fetchone()
    if not row:
        raise ValueError('未找到历史修补任务。')
    state, symbols, names, start, end = row
    if action == 'pause' and state in ('pending','running'):
        target = 'paused'
    elif action == 'cancel' and state in ('pending','running','paused'):
        target = 'cancelled'
        db.execute("""UPDATE gap_items SET state='cancelled',updated=?,message='已取消，保留已补数据'
                      WHERE job=? AND state='pending'""", (now, uid))
    elif (action, state) in (('resume','paused'), ('retry','error')):
        if not set(json.loads(symbols)).issubset(watchlist(db, now)):
            raise ValueError('任务包含已移除的交易对，请先重新关注。')
        target = 'pending'
        if action == 'retry':
            _admit(db, json.loads(symbols), json.loads(names), start, end)
            db.execute("""UPDATE gap_items SET state='pending',updated=?,due=?,cursor=0,retries=0,
                          message='已安排重试' WHERE job=? AND state='error'""", (now, now, uid))
    else:
        raise ValueError('当前任务状态不支持该操作，请刷新。')
    # A quick pause + resume must still invalidate a previous in-flight page.
    db.execute("UPDATE gap_jobs SET state=?,generation=generation+1,updated=?,message='' WHERE id=?",
               (target, now, uid))
    return dict(id=uid)


def _pressure(db, now):
    if db.execute('SELECT rows FROM queue_totals WHERE id=1').fetchone()[0] >= 50_000:
        return '归档队列积压，等待实时任务'
    archive = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name='archive'").fetchone()
    if archive and (not -5000 <= now-archive[0] <= 30_000 or json.loads(archive[1]).get('error')):
        return '归档异常，等待恢复'
    beat = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name='collector'").fetchone()
    if beat:
        info = json.loads(beat[1])
        if not -5000 <= now-beat[0] <= 30_000:
            return '采集心跳异常，等待恢复'
        if info.get('diskLevel', 0) >= 2:
            return '磁盘空间不足，自动暂停历史修补，扩容后继续'
        if info.get('restBackoff'):
            return '交易所限流，等待恢复'
        if any((info.get('ingest') or {}).get(k) for k in ('blocked','stalled','waiting')) or info.get('queued',0) >= 6:
            return '实时采集繁忙，稍后继续'
    return None


def _items(db, uid, offset, limit, *, recent=False):
    order = 'updated DESC,day,symbol,name' if recent else 'day,symbol,name'
    rows = db.execute(f'''SELECT day,symbol,name,state,missing,inserted,remaining,attempts,updated,message
                          FROM gap_items WHERE job=? ORDER BY {order} LIMIT ? OFFSET ?''', (uid, limit, offset))
    fields = [f[0] for f in rows.description]
    return [dict(zip(fields, row)) for row in rows]


def details(db, now, id, offset=0):
    if (not _ready(db) or not re.fullmatch('[1-9][0-9]{0,18}', str(id)) or int(id) >= 2**63
            or not re.fullmatch('[0-9]{1,4}', str(offset))):
        raise ValueError('请检查任务编号和查询位置。')
    total = db.execute('SELECT count(*) FROM gap_items WHERE job=?', (int(id),)).fetchone()[0]
    if not total:
        raise ValueError('未找到历史修补任务。')
    return dict(rows=_items(db, int(id), int(offset), 50), total=total, offset=int(offset), limit=50)


def status(db, now):
    result = dict(ready=_ready(db), today=event_day(now), symbols=[], names=list(NAMES), limits=LIMITS,
                  pressure=None, jobs=[])
    if not result['ready']:
        return result
    result.update(symbols=list(watchlist(db, now)), pressure=_pressure(db, now))
    jobs = db.execute(f'''SELECT * FROM gap_jobs WHERE {ACTIVE} UNION ALL SELECT * FROM gap_jobs
        WHERE id IN (SELECT id FROM gap_jobs WHERE state IN ('done','error','cancelled')
                     ORDER BY updated DESC,id DESC LIMIT 24) ORDER BY updated DESC,id DESC''')
    for uid, symbols, names, start, end, state, created, updated, _, message in jobs:
        counts = db.execute('''SELECT count(*),sum(state IN ('done','error','unknown')),sum(state='error'),
            sum(state='unknown'),coalesce(sum(missing),0),sum(inserted),coalesce(sum(remaining),0),
            min(CASE WHEN state='pending' THEN due END) FROM gap_items WHERE job=?''', (uid,)).fetchone()
        total, completed, failed, unknown, missing, inserted, remaining, due = counts
        result['jobs'].append(dict(id=uid, state=state, start=start, end=end, symbols=json.loads(symbols),
            names=json.loads(names), created=created, updated=updated, total=total, completed=completed,
            failed=failed, unknown=unknown, missing=missing, inserted=inserted, remaining=remaining,
            nextAt=due if state != 'paused' and due and due > now else None, message=message,
            items=_items(db, uid, 0, 12, recent=True)))
    return result


def _holes(db, day, symbol, name, now):
    """Use the calendar's actual observation windows, including Monday-aligned weeks."""
    begin = calendar._begin(day)
    end = begin+DAY
    if end > now or (name == '1w' and not calendar._week(begin, now)):
        return None
    market = 'spot' if name in calendar.SPOT else 'futures'
    spans = calendar._ranges(db, begin, end, now).get((symbol, market), ())
    expected = calendar._expected(name, spans, begin, end)
    if not expected:
        return None
    if name in DERIVATIVES:
        sql = 'SELECT observed FROM series WHERE symbol=? AND name=? AND observed>=? AND observed<?'
    else:
        sql = 'SELECT opened FROM candles WHERE symbol=? AND frame=? AND opened>=? AND opened<?'
    expected.difference_update(t for t, in db.execute(sql, (symbol, name, begin, end)))
    return expected


def _page(name, holes, cursor, now):
    if not holes:
        return set()
    width = series_quality.STEP if name in DERIVATIVES else WIDTH[name.removeprefix('spot_')]
    if name in DERIVATIVES:
        cutoff = now//width*width-series_quality.HORIZON-(width if name=='takerlongshortRatio' else 0)
        cursor = max(cursor, cutoff)
    available = {t for t in holes if t >= cursor}
    if not available:
        return set()
    end = min(available) + PAGE*width
    return {t for t in available if t < end}


def _fetch(request, symbol, name, page):
    first, last = min(page), max(page)
    if name in DERIVATIVES:
        rows = series_quality.fetch(request, public.BASE, symbol, name, first, last, historical=True)
        for row in rows:
            if name == 'takerlongshortRatio' and not series_quality.valid_value(row.get('buySellRatio')):
                raise ValueError('缺少可用的主动买卖比')
            # Reject non-finite or unencodable optional fields before the write transaction.
            if len(encode(row).encode('utf-8')) > 4096:
                raise ValueError('统计响应过长')
        return {row['timestamp']:row for row in rows if row['timestamp'] in page}

    unit = name.removeprefix('spot_')
    width = WIDTH[unit]
    source = (public.SPOT, '/api/v3/klines') if name in calendar.SPOT else (public.BASE, '/fapi/v1/klines')
    # Same following-open proof as live backfill. The following candle can be
    # in progress; do not import its preview, or infer a close from local time.
    limit = (last-first)//width+2
    rows = request(*source, symbol=symbol, interval=unit, startTime=first, endTime=last+width, limit=limit)
    if (not isinstance(rows, list) or not 1 <= len(rows) <= limit or not isinstance(rows[-1], list)
            or len(rows[-1]) != 12 or type(rows[-1][0]) is not int or rows[-1][0] != last+width
            or type(rows[-1][6]) is not int or rows[-1][6] != last+2*width-1):
        raise ValueError('后继开盘尚未确认')
    previous = first-width
    for bar in rows[:-1]:
        if (not isinstance(bar, list) or len(bar) != 12 or type(bar[0]) is not int or type(bar[6]) is not int
                or not previous < bar[0] <= last or storage.frame_start(unit, bar[0]) != bar[0]
                or type(bar[8]) is not int or not 0 <= bar[8] < 2**63 or len(encode(bar).encode('utf-8')) > 4096
                or not all(series_quality.valid_value(bar[k]) for k in (1,2,3,4,5,7,9,10,11))):
            raise ValueError('K 线数据异常')
        # Decimal exchange strings can differ below floating-point resolution.
        op, high, low, close, volume, quote, buy, buy_quote = (
            Decimal(str(bar[i])) for i in (1,2,3,4,5,7,9,10))
        if not (0 < low <= min(op,close) <= max(op,close) <= high and 0 <= buy <= volume and 0 <= buy_quote <= quote):
            raise ValueError('K 线价格或成交量异常')
        storage.validate_bars([bar], width, bar[0]+width)
        previous = bar[0]
    return {bar[0]:bar for bar in rows[:-1] if bar[0] in page}


def _watching(db, uid, now):
    symbols = db.execute('SELECT symbols FROM gap_jobs WHERE id=?', (uid,)).fetchone()[0]
    if set(json.loads(symbols)).issubset(watchlist(db, now)):
        return True
    db.execute("""UPDATE gap_jobs SET state='paused',generation=generation+1,updated=?,
                  message='包含已移除的交易对，请重新关注后继续' WHERE id=?""", (now, uid))
    return False


def _recheck_fault(db, now):
    # Another producer (e.g. daily reconciliation) can fill the same holes.
    # Revisit at most one failed day per tick, not the entire history per API call.
    key = db.execute('SELECT day,symbol,name FROM gap_faults WHERE checked<=? ORDER BY checked LIMIT 1',
                     (now-60_000,)).fetchone()
    if not key:
        return
    holes = _holes(db, *key, now)
    with db:
        if holes == set():
            db.execute('DELETE FROM gap_faults WHERE day=? AND symbol=? AND name=?', key)
            db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)', (key[0],))
        else:
            db.execute('UPDATE gap_faults SET checked=? WHERE day=? AND symbol=? AND name=?', (now, *key))


def _outcome(name, holes, page, retries, now, failure, delay):
    """Visit later pages even if some early slots are missing from a valid response."""
    if holes is None:
        return 'unknown', '无完整观测窗口，不推断缺口', 0, 0, now
    if not holes:
        return 'done', '本地复核无缺口', 0, 0, now
    if not _page(name, holes, 0, now):
        return 'error', '尚有缺口超出 28 天统计修补窗口', 0, retries, now
    if not failure and page and _page(name, holes, max(page)+1, now):
        return 'pending', '继续检查后续时间格', max(page)+1, retries, now
    message = failure or '接口未返回全部缺口'
    if retries < len(RETRIES):
        return 'pending', message+'，等待重试', 0, retries+1, now+max(delay, RETRIES[retries])
    return 'error', message+'，仍有未补齐时间格', 0, retries, now


def _finish(db, uid, now, message):
    pending, failed, unknown = db.execute("""SELECT sum(state='pending'),sum(state='error'),sum(state='unknown')
                                            FROM gap_items WHERE job=?""", (uid,)).fetchone()
    state = 'running'
    if not pending:
        state = 'error' if failed else 'done'
        message = f'{failed} 项仍有缺口，可重试' if failed else '已完成本地复核'
        if unknown:
            message += f' · {unknown} 项无依据'
    db.execute('UPDATE gap_jobs SET state=?,updated=?,message=? WHERE id=?', (state, now, message, uid))


def step(db, request, stop=None):
    """Claim one page, release SQLite during network I/O, then re-read under the writer lock."""
    if db.in_transaction:
        raise RuntimeError('历史修补需要独立空闲连接')
    now = now_ms()
    if stop and stop.is_set() or _pressure(db, now):
        return
    _recheck_fault(db, now)
    row = db.execute(f'''SELECT id,generation FROM gap_jobs WHERE {ACTIVE} AND state!='paused' AND EXISTS
        (SELECT 1 FROM gap_items WHERE job=id AND state='pending' AND due<=?)
        ORDER BY updated,id LIMIT 1''', (now,)).fetchone()
    if not row:
        return
    uid, epoch = row
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute("""UPDATE gap_jobs SET state='running',generation=generation+1,updated=?
                     WHERE id=? AND generation=? AND state IN ('pending','running')""", (now, uid, epoch)).rowcount:
            return
        if not _watching(db, uid, now):
            return
        item = db.execute("""SELECT day,symbol,name,cursor,retries FROM gap_items WHERE job=? AND state='pending'
                             AND due<=? ORDER BY due,day,symbol,name LIMIT 1""", (uid, now)).fetchone()
    if not item:
        return
    day, symbol, name, cursor, retries = item
    key = day, symbol, name
    initial = _holes(db, *key, now)
    page = _page(name, initial, cursor, now)
    rows, failure, delay = {}, '', 0
    if page:
        try:
            rows = _fetch(request, symbol, name, page)
        except (OSError, HTTPException, ValueError, TypeError, OverflowError, InvalidOperation, RecursionError) as exc:
            failure = '接口暂不可用或响应校验失败'
            if isinstance(exc, HTTPError) and exc.code in (418,429):
                failure = '交易所限流'
                header = (exc.headers or {}).get('Retry-After', '')
                if isinstance(header, str) and re.fullmatch('[0-9]{1,9}', header):
                    delay = int(header)*1000
    received = now_ms()
    if stop and stop.is_set():
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if (not db.execute("SELECT 1 FROM gap_jobs WHERE id=? AND generation=? AND state='running'",
                           (uid, epoch+1)).fetchone() or not _watching(db, uid, received)):
            return
        if rows and _pressure(db, received):
            return  # Yield to hot writes; the next turn will re-request only missing positions.
        holes = _holes(db, *key, received)
        inserted = 0
        for t in sorted(rows.keys() & (holes or set())):
            if name in DERIVATIVES:
                storage.sample(db, symbol, name, t, rows[t])
                inserted += 1
            else:
                inserted += storage.save_bars(db, symbol, name, [rows[t]], received, source='rest-repair', received=received)
        if inserted:
            holes = _holes(db, *key, received)
        state, message, cursor, retries, due = _outcome(name, holes, page, retries, received, failure, delay)
        db.execute('''UPDATE gap_items SET state=?,missing=coalesce(missing,?),inserted=inserted+?,remaining=?,
            attempts=attempts+?,updated=?,message=?,due=?,cursor=?,retries=?
            WHERE job=? AND day=? AND symbol=? AND name=?''',
            (state, len(initial) if initial is not None else None, inserted, len(holes) if holes is not None else None,
             int(bool(page)), received, message, due, cursor, retries, uid, *key))
        if state == 'error':
            db.execute('INSERT OR REPLACE INTO gap_faults VALUES(?,?,?,?)', (*key, received))
        elif state == 'done':
            db.execute('DELETE FROM gap_faults WHERE day=? AND symbol=? AND name=?', key)
        if inserted or state != 'pending':
            db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)', (day,))
        _finish(db, uid, received, message)
    return True


def run(stop, request):
    with closing(storage.database()) as db:
        while not stop.is_set():
            level = pressure.level(storage.DATA)
            try:
                if level < 2:
                    step(db, request, stop)
            except Exception:
                db.rollback()
                logging.exception('historical gap job delayed')
            stop.wait(20 if level else 5)
