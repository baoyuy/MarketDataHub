"""Immutable official-file conflicts and read-only, paginated candle provenance."""

import json
import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation

import storage


LIMIT = 50


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS official_diffs(
        job INTEGER NOT NULL, opened INTEGER NOT NULL, local TEXT, official TEXT NOT NULL, fields TEXT NOT NULL,
        PRIMARY KEY(job,opened)) WITHOUT ROWID''')
    # Keep the schema of official_jobs intact: old collectors insert into it
    # and old dashboards unpack SELECT *. No inferred proof for past jobs.
    db.execute('''CREATE TABLE IF NOT EXISTS official_provenance(
        job INTEGER PRIMARY KEY, realtime INTEGER NOT NULL, backfill INTEGER NOT NULL,
        unknown INTEGER NOT NULL, revised INTEGER NOT NULL, compared INTEGER NOT NULL, matched INTEGER NOT NULL,
        CHECK (min(realtime,backfill,unknown,revised,matched)>=0 AND matched<=compared
               AND max(revised,compared)<=realtime+backfill+unknown))''')


def _source(name, received, opened, stamp):
    # A legacy writer (including a rollback) records neither source nor
    # receipt. Retain the collector's five-second tolerance for clock skew.
    if type(received) is int and opened+storage.MINUTE-1-5000 <= received <= stamp:
        return name


def reconcile(db, job, symbol, frame, begin, packet, stamp):
    """Freeze first origin and current independent agreement in the same write transaction."""
    # Only the two endpoints of each chain are needed. Both are primary-key
    # lookups; avoid reading all historical revisions on every dashboard load.
    present = {row[0]: row[1:] for row in db.execute('''
        SELECT c.opened,c.payload,f.source,f.received,r.revision,r.source,r.received
        FROM candles c LEFT JOIN candle_revisions f ON f.symbol=c.symbol AND f.frame=c.frame
            AND f.opened=c.opened AND f.revision=0
        LEFT JOIN candle_revisions r ON r.symbol=c.symbol AND r.frame=c.frame AND r.opened=c.opened
            AND r.revision=(SELECT max(revision) FROM candle_revisions
                WHERE symbol=c.symbol AND frame=c.frame AND opened=c.opened)
        WHERE c.symbol=? AND c.frame=? AND c.opened>=? AND c.opened<?''',
        (symbol, frame, begin, begin+storage.DAY))}
    inserted = different = realtime = backfill = unknown = revised = compared = matched = 0
    for bar in packet['rows']:
        t = bar[0]
        if t not in present:
            inserted += storage.save_bars(db, symbol, frame, [bar], stamp, source='daily', received=stamp)
            backfill += 1
            continue
        raw, first, initial_ms, revision, latest, received = present[t]
        origin = _source(first, initial_ms, t, stamp)
        if origin == 'websocket':
            realtime += 1
        elif origin in ('rest', 'rest-repair', 'daily'):
            backfill += 1
        else:
            unknown += 1
        revised += type(revision) is int and revision > 0
        # Retain all differences, including a subsequent change to a daily
        # file. Only a current value independently received via WS/REST can
        # add a comparison; repeating a daily file never manufactures one.
        conflict = record(db, job, t, raw, bar)
        different += conflict
        if _source(latest, received, t, stamp) in ('websocket', 'rest', 'rest-repair'):
            compared += 1
            matched += not conflict
    if realtime+backfill+unknown != packet['total']:
        raise ValueError('官方分钟线条数与清单不符')
    db.execute('INSERT INTO official_provenance VALUES(?,?,?,?,?,?,?)',
               (job, realtime, backfill, unknown, revised, compared, matched))
    return inserted, different


def _number(text):
    # If encoding a legacy JSON number back as a float would hide the
    # difference, send its original digits like the exchange's price strings.
    value = float(text)
    return value if math.isfinite(value) and _equal(value, text) else text


def _bar(raw, *, exact=False):
    # Preserve malformed input verbatim in SQLite, but never let a bad legacy
    # row break the audit or the JSON response. Do not round JSON decimals
    # through a binary float before comparing them to the exchange file.
    if not isinstance(raw, (str, bytes)) or len(raw) > 8192:
        return None
    try:
        row = json.loads(raw, parse_float=str if exact else _number, parse_constant=str)
        if not isinstance(row, list):
            return None
        cells = []
        for value in row[:12]:
            if isinstance(value, str):
                value.encode('utf-8')  # Reject isolated surrogates from malformed JSON.
            elif type(value) not in (int, float):
                value = None
            cells.append(value)
        return cells
    except (ValueError, TypeError, RecursionError, OverflowError):
        return None


def _equal(a, b):
    try:
        value = Decimal(str(a))
        return value.is_finite() and value == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


def record(db, job, opened, raw, official):
    """Join the caller's job transaction. Field 11 is explicitly ignored by Binance."""
    local = _bar(raw, exact=True) or []
    fields = [i for i in range(11) if i >= len(local) or not _equal(local[i], official[i])]
    if not fields:
        return False
    db.execute('INSERT INTO official_diffs VALUES(?,?,?,?,?)',
               (job, opened, raw, storage.encode(official), storage.encode(fields)))
    return True


def _has(db, name):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _diff(db, result, args):
    job = args.get('id', '')
    if set(args)-{'view', 'id', 'offset'} or not re.fullmatch('[1-9][0-9]{0,18}', job) or int(job) >= 2**63:
        raise ValueError('请指定核对任务。')
    if not _has(db, 'official_diffs'):
        return result
    result['total'] = db.execute('SELECT count(*) FROM official_diffs WHERE job=?', (int(job),)).fetchone()[0]
    rows = db.execute('''SELECT opened, CASE WHEN length(local)<=8192 THEN local END, official, fields
        FROM official_diffs WHERE job=? ORDER BY opened LIMIT ? OFFSET ?''', (int(job), LIMIT, result['offset']))
    result['rows'] = [dict(opened=t, local=_bar(local), official=_bar(official), fields=json.loads(fields))
                      for t,local,official,fields in rows]
    return result


def _revisions(db, result, args, now):
    symbol, market, frame, day = (args.get(k, '') for k in ('symbol','market','frame','day'))
    if (set(args)-{'view','symbol','market','frame','day','offset'} or not storage.SYMBOL.fullmatch(symbol)
            or market not in ('spot','futures') or frame not in storage.WIDTH
            or (market == 'spot' and frame not in ('1m','5m'))
            or not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', day)):
        raise ValueError('请选择有效的币种、市场、周期和日期。')
    start = (date.fromisoformat(day)-date(1970, 1, 1)).days*storage.DAY
    if day < '2017-01-01' or start >= now//storage.DAY*storage.DAY:
        raise ValueError('请选择已结束的 UTC 日期。')
    if not _has(db, 'candle_revisions') or not _has(db, 'candles'):
        return result
    params = dict(symbol=symbol, frame='spot_'+frame if market == 'spot' else frame, start=start,
                  end=min(start+storage.DAY, storage.frame_start(frame, now)), limit=LIMIT, offset=result['offset'])
    # Only corrected candles. Every first correction contributes the original
    # value too, including candles predating the revision ledger (no r0 row).
    scope = 'symbol=:symbol AND frame=:frame AND opened>=:start AND opened<:end'
    result['total'] = db.execute(f'''SELECT count(*)+count(CASE WHEN revision=1 THEN 1 END)
        FROM candle_revisions WHERE {scope} AND revision>0''', params).fetchone()[0]
    # Page the keys *before* looking up the next revision's `previous` field.
    # A page boundary in the middle of a chain must not substitute today's price.
    rows = db.execute(f'''WITH page AS (
        SELECT opened,revision FROM candle_revisions WHERE {scope} AND revision>0
        UNION ALL SELECT opened,0 FROM candle_revisions WHERE {scope} AND revision=1
        ORDER BY opened DESC,revision DESC LIMIT :limit OFFSET :offset)
        SELECT p.opened,p.revision,r.received,coalesce(r.source,'legacy'),
            CASE WHEN n.revision IS NULL THEN c.payload ELSE n.previous END
        FROM page p LEFT JOIN candle_revisions r ON r.symbol=:symbol AND r.frame=:frame
            AND r.opened=p.opened AND r.revision=p.revision
        LEFT JOIN candle_revisions n ON n.symbol=:symbol AND n.frame=:frame
            AND n.opened=p.opened AND n.revision=p.revision+1
        LEFT JOIN candles c ON c.symbol=:symbol AND c.frame=:frame AND c.opened=p.opened
        ORDER BY p.opened DESC,p.revision DESC''', params)
    result['rows'] = [dict(opened=t, revision=rev, received=stamp, source=source, bar=_bar(payload))
                      for t, rev, stamp, source, payload in rows]
    return result


def query(db, now, args):
    if (not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values())
            or not re.fullmatch('0|[1-9][0-9]{0,11}', args.get('offset', '0'))):
        raise ValueError('分页参数无效。')
    result = dict(rows=[], total=0, offset=int(args.get('offset', '0')), limit=LIMIT)
    if args.get('view') == 'diff':
        return _diff(db, result, args)
    if args.get('view') == 'revisions':
        return _revisions(db, result, args, now)
    raise ValueError('核对明细类型无效。')
