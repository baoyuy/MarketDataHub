"""UTC coverage of observed markets; one day of reconciliation per worker pass."""

import json
from datetime import date

import storage
from storage import DAY, DERIVATIVES, MINUTE, WIDTH, encode, event_day, frame_start


FUTURES = tuple(sorted(WIDTH, key=WIDTH.get)) + DERIVATIVES
SPOT = ('spot_1m', 'spot_5m')
EPOCH = date(1970, 1, 1)


def initialize(db):
    # Keep the existing daily table readable/writable by a rolled-back image.
    # A v1.5 rewrite has a different updated stamp, so is not a full audit.
    db.executescript('''
        CREATE TABLE IF NOT EXISTS calendar_audits(
            day TEXT PRIMARY KEY, updated INTEGER NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS calendar_work(
            id INTEGER PRIMARY KEY CHECK(id=1), turn INTEGER NOT NULL, cursor INTEGER);
        INSERT OR IGNORE INTO calendar_work VALUES(1,0,NULL);
        CREATE INDEX IF NOT EXISTS coverage_start ON coverage_windows(start);
        CREATE INDEX IF NOT EXISTS coverage_end ON coverage_windows(end);
        CREATE TABLE IF NOT EXISTS calendar_signals(
            day TEXT PRIMARY KEY, generation INTEGER NOT NULL) WITHOUT ROWID;
        -- A repair can arrive while this day is already queued and being read.
        -- BEFORE also fires for an ignored duplicate on a rolled-back writer.
        CREATE TRIGGER IF NOT EXISTS calendar_signal BEFORE INSERT ON coverage_requests BEGIN
            INSERT INTO calendar_signals VALUES(NEW.day,1) ON CONFLICT(day)
                DO UPDATE SET generation=generation+1;
        END;
    ''')


def _begin(day):
    if not isinstance(day, str) or len(day) != 10:
        raise ValueError('请选择 UTC 日期。')
    parsed = date.fromisoformat(day)
    if parsed.isoformat() != day or parsed < EPOCH:
        raise ValueError('请选择 UTC 日期。')
    return (parsed-EPOCH).days*DAY


def _week(begin, now):
    # A weekly candle belongs to its Monday open day, not the following Sunday.
    return frame_start('1w', begin) == begin and begin+WIDTH['1w'] <= now


def _ranges(db, begin, end, now):
    periods = {}
    # No ORDER BY start: it can force a scan of all closed history instead of
    # the end index. Expected positions are sets, independent of interval order.
    for symbol, market, start, stop in db.execute('''SELECT symbol,market,start,end FROM coverage_windows
            WHERE start<? AND (end IS NULL OR end>?)''', (end, begin)):
        # Do not clip the right edge to one day: Monday's proof must span all 7 days.
        a, b = max(start, begin), min(now, stop if stop is not None else now)
        if a >= b:
            continue
        periods.setdefault((symbol, market), []).append((a, b))
    return periods


def _expected(name, spans, begin, end):
    if name == '1w':
        return {begin} if any(a == begin and b >= begin+WIDTH['1w'] for a, b in spans) else set()
    instant = name in DERIVATIVES and name != 'takerlongshortRatio'
    width = 5*MINUTE if name in DERIVATIVES else WIDTH[name.removeprefix('spot_')]
    expected = set()
    for a, b in spans:
        # Instantaneous series are measured at the sample timestamp; candle
        # data and taker ratios require a whole observed, completed interval.
        stop = min(end, b) - (0 if instant else width-1)
        expected.update(range((a+width-1)//width*width, stop, width))
    return expected


def audit(db, day, now, *, turn=None, cursor=None):
    begin = _begin(day)
    end = begin+DAY
    if end > now:
        raise ValueError('仅能巡检已经结束的 UTC 日期。')
    def generation():
        return db.execute('SELECT generation FROM calendar_signals WHERE day=?', (day,)).fetchone()
    signal = generation()
    periods = _ranges(db, begin, end, now)
    symbols = {s for s, _ in periods} | set(storage.watchlist(db, now))
    previous = db.execute('SELECT payload FROM coverage_days WHERE day=?', (day,)).fetchone()
    if previous:
        symbols.update(row['symbol'] for row in json.loads(previous[0]))
    rows = []
    week = _week(begin, now)
    for symbol in sorted(symbols):
        for name in FUTURES+SPOT:
            if name == '1w' and not week:
                continue
            market = 'spot' if name in SPOT else 'futures'
            expected = _expected(name, periods.get((symbol, market), ()), begin, end)
            table, field, ts = ('series','name','observed') if name in DERIVATIVES else ('candles','frame','opened')
            seen = {r[0] for r in db.execute(f'''SELECT {ts} FROM {table} WHERE symbol=? AND {field}=?
                        AND {ts}>=? AND {ts}<?''', (symbol, name, begin, end))}
            rows.append(dict(symbol=symbol, name=name, count=len(seen & expected) if expected else len(seen),
                             expected=len(expected) or None, missing=len(expected-seen) if expected else None))
    with db:
        db.execute('INSERT OR REPLACE INTO coverage_days VALUES(?,?,?)', (day, now, encode(rows)))
        db.execute('INSERT OR REPLACE INTO calendar_audits VALUES(?,?)', (day, now))
        if signal == generation():  # A newer request must survive this older calculation.
            db.execute('DELETE FROM coverage_requests WHERE day=?', (day,))
            db.execute('DELETE FROM calendar_signals WHERE day=?', (day,))
        if turn is not None:
            db.execute('UPDATE calendar_work SET turn=?,cursor=coalesce(?,cursor) WHERE id=1', (turn,cursor))
    return rows


def _recent(db, end, earliest, now):
    done = dict(db.execute('''SELECT day,updated FROM calendar_audits JOIN coverage_days USING(day,updated)
        WHERE day>=? AND day<?''', (event_day(end-30*DAY),event_day(end))))
    for t in range(end-DAY, max(earliest, end-30*DAY)-1, -DAY):
        day = event_day(t)
        ttl = 3_600_000 if t == end-DAY else 6*3_600_000
        if day not in done or done[day] < now-ttl or (_week(t, end) and done[day] < t+7*DAY):
            return day


def _historical(db, cursor, horizon):
    if cursor >= horizon:
        return None
    # Seek to the next known window rather than traversing long pauses or
    # loading every stored daily payload. Cursor advancement is transactional.
    active = db.execute('''SELECT 1 FROM coverage_windows WHERE start<=? AND
        (end IS NULL OR end>?) LIMIT 1''', (cursor,cursor)).fetchone()
    if not active:
        next_start = db.execute('''SELECT min(start) FROM coverage_windows WHERE start>? AND start<?
            AND (end IS NULL OR end>start)''', (cursor,horizon)).fetchone()[0]
        if next_start is None:
            return None
        cursor = next_start//DAY*DAY
    day = event_day(cursor)
    # A Monday audited Tuesday is not final for 1w. The next run could be
    # after a long outage, when that Monday is outside the recent repair loop.
    ready = cursor+(WIDTH['1w'] if frame_start('1w',cursor) == cursor else DAY)
    if db.execute('''SELECT 1 FROM calendar_audits JOIN coverage_days USING(day,updated)
                     WHERE day=? AND updated>=?''', (day,ready)).fetchone():
        with db:
            db.execute('UPDATE calendar_work SET cursor=? WHERE id=1', (cursor+DAY,))
        return None
    return day


def schedule(db, now):
    end = (now-5*MINUTE)//DAY*DAY
    first = db.execute('SELECT min(start) FROM coverage_windows').fetchone()[0]
    earliest = min(end-DAY, first//DAY*DAY) if first is not None else end-DAY
    turn, cursor = db.execute('SELECT turn,cursor FROM calendar_work WHERE id=1').fetchone()
    # Round-robin protects recent data, manual requests and old-volume catch-up
    # from each other, even while reconciliation keeps queuing corrections.
    for step in range(3):
        lane = (turn+step)%3
        if lane == 0:
            requested = db.execute('SELECT day FROM coverage_requests ORDER BY day LIMIT 1').fetchone()
            day = requested[0] if requested else None
        elif lane == 1:
            day = _recent(db, end, earliest, now)
        else:
            day = _historical(db, cursor if cursor is not None else earliest, end-30*DAY)
        if day:
            return audit(db, day, now, turn=(lane+1)%3, cursor=_begin(day)+DAY if lane == 2 else None)


def report(db, now, args):
    if not isinstance(args, dict):
        raise ValueError('报告条件无效。')
    period, day = args.get('period'), args.get('day')
    symbol, market = args.get('symbol'), args.get('market')
    if (set(args)-{'period','day','symbol','market'} or period not in ('day','week','month')
            or market not in (None,'spot','futures') or symbol is not None and
            (not isinstance(symbol,str) or not storage.SYMBOL.fullmatch(symbol))):
        raise ValueError('报告条件无效。')
    start = _begin(day)
    today = now//DAY*DAY
    if day < '2017-01-01' or start >= today:
        raise ValueError('请选择 2017 年起已结束的 UTC 日期。')
    if period == 'month':
        d = date.fromisoformat(day)
        start = (d.replace(day=1)-EPOCH).days*DAY
        end = (date(d.year+(d.month==12), d.month%12+1, 1)-EPOCH).days*DAY
    elif period == 'week':
        start = frame_start('1w',start)
        end = start+7*DAY
    else:
        end = start+DAY
    end = min(today,end)
    result = dict(period=period,start=event_day(start),end=event_day(end-DAY),days=(end-start)//DAY,
                  computed=0,rows=[])
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage_days'").fetchone():
        return result
    possible = dict(futures=0,spot=0)
    groups = {}
    for stamp, raw in db.execute('''SELECT day,payload FROM coverage_days WHERE day BETWEEN ? AND ?''',
                                 (result['start'],result['end'])):
        result['computed'] += 1
        possible['futures'] += len(FUTURES)-1+int(_week(_begin(stamp), now))
        possible['spot'] += len(SPOT)
        for row in json.loads(raw):
            s = row['symbol']
            m = 'spot' if row['name'] in SPOT else 'futures'
            if (symbol and s != symbol) or (market and m != market):
                continue
            group = groups.setdefault((s,m), dict(symbol=s,market=m,expected=0,count=0,known=0))
            if row.get('expected') and row.get('missing') is not None:
                group['known'] += 1
                group['expected'] += row['expected']
                group['count'] += row['expected']-row['missing']
    for key in sorted(groups):
        row = groups[key]
        # Missing sources in older versions and days outside the symbol's
        # observed range are unknown, never perfect coverage or real gaps.
        row['unknown'] = possible[row['market']]-row['known']
        row['missing'] = row['expected']-row['count']
        if not row['known']:
            row['expected'] = row['count'] = row['missing'] = None
        result['rows'].append(row)
    return result
