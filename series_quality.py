"""Persistent 5m coverage ledger. A recent observation is not proof of a full series."""

import json
import math
from itertools import groupby
from pathlib import Path
from urllib.error import HTTPError


STEP = 300_000
DAY = 86_400_000
HORIZON = 28 * DAY  # Conservative local repair budget, not an exchange retention guarantee.
PAGE = 300
RETRY = (300_000, 900_000, 3_600_000, 6*3_600_000)


def initialize(db):
    # Additive schema only: old collectors can continue to use series and raw_events.
    db.executescript('''
        CREATE TABLE IF NOT EXISTS series_revisions(
            id INTEGER PRIMARY KEY, symbol TEXT, name TEXT, observed INTEGER,
            received INTEGER, previous TEXT NOT NULL, payload TEXT NOT NULL);
        -- The original journal records when the correction arrived, NOT when
        -- its previous value was first known. Attach only observed receipts;
        -- never manufacture earlier receipts from old journal timestamps.
        CREATE TABLE IF NOT EXISTS series_links(
            revision INTEGER PRIMARY KEY, prior_received INTEGER NOT NULL, prior_revision INTEGER);
        CREATE TABLE IF NOT EXISTS series_heads(
            symbol TEXT, name TEXT, observed INTEGER, revision INTEGER NOT NULL,
            PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID;
        -- The v1.9 triggers invalidate receipts on replace/update/expiry. A
        -- downgraded writer cannot accidentally reconnect an old history even
        -- if the new payload is byte-identical and the clock has not advanced.
        CREATE TRIGGER IF NOT EXISTS series_detach AFTER DELETE ON series_receipts
        WHEN OLD.name!='depth' BEGIN
            DELETE FROM series_heads WHERE symbol=OLD.symbol AND name=OLD.name AND observed=OLD.observed;
        END;
        CREATE TABLE IF NOT EXISTS series_progress(
            symbol TEXT, name TEXT, scanned INTEGER NOT NULL,
            PRIMARY KEY(symbol, name)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS series_gaps(
            symbol TEXT, name TEXT, start INTEGER, end INTEGER, state TEXT NOT NULL,
            attempts INTEGER NOT NULL, retry INTEGER NOT NULL, updated INTEGER NOT NULL,
            PRIMARY KEY(symbol, name, start)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS repair_due ON series_gaps(retry) WHERE state='pending';
        CREATE INDEX IF NOT EXISTS repair_status ON series_gaps(updated DESC);
    ''')


def expire_spot(db, now):
    """Retire an old spot summary only after verifying its individual archive record.

    v1.1.0 did not expire these buckets, so an upgrade may face a large backlog.
    Walk one UTC partition at a time, by event ID (not file name), resuming even
    if compaction changes the part boundaries. Unmatched rows remain available.
    """
    import archive
    import compaction
    from storage import event_day

    cutoff = now-7*DAY
    cursor = db.execute("SELECT value FROM settings WHERE key='spot_expiry'").fetchone()
    day, after = json.loads(cursor[0]) if cursor else (0, 0)
    # Seek by (symbol,name,observed); building an index over the entire legacy
    # series table at startup could exhaust the container's small /tmp volume.
    key, oldest = '', None
    while row := db.execute('SELECT symbol FROM series WHERE symbol>? ORDER BY symbol LIMIT 1', (key,)).fetchone():
        key = row[0]
        stamp = db.execute("""SELECT observed FROM series WHERE symbol=? AND name='spot:depth'
            AND observed>=? AND observed<? ORDER BY observed LIMIT 1""", (key, day, cutoff)).fetchone()
        if stamp and (oldest is None or stamp[0] < oldest):
            oldest = stamp[0]
        if oldest == day:
            break
    if oldest is None:
        if cursor:
            db.execute("DELETE FROM settings WHERE key='spot_expiry'")
        return
    if oldest >= day+DAY:
        day, after = oldest//DAY*DAY, 0
    group = event_day(day), 'spot', 'spot:depth'
    prefix = archive.part_path(group, 1, 1).rsplit('-', 2)[0]+'-'
    rows = db.execute(f'''SELECT {compaction.COLUMNS} FROM archive_parts WHERE path BETWEEN ? AND ?
                          AND last_id>? ORDER BY path LIMIT 65''', (prefix, prefix+'~', after)).fetchall()
    root = Path(db.execute('PRAGMA database_list').fetchone()[2]).parent
    checked = {}
    size = 0
    for index, row in enumerate(rows):
        part = compaction.Part(*row)
        if index == 64 or index and size+part.size > compaction.MAX_BYTES:
            break
        if part.group != group or not 0 < part.size <= 24*1024**2:
            raise ValueError('无法安全验证现货盘口归档，已保留缓存。')
        table = part.read(root)
        size += part.size
        columns = table.select(['id', 'source', 'symbol', 'event_time', 'payload'])
        for batch in columns.to_batches(max_chunksize=512):
            for event in batch.to_pylist():
                if event['id'] <= after:
                    continue
                after = event['id']
                t = event['event_time']
                if event['source'] == 'series' and day <= t < min(day+DAY, cutoff):
                    # Old collectors queued multiple snapshots in a single
                    # bucket, but retained the first as the SQLite summary.
                    checked.setdefault((event['symbol'], t), event['payload'])
                if len(checked) >= 4096:
                    break
            if len(checked) >= 4096:
                break
        if len(checked) >= 4096:
            break
    else:
        day, after = day+DAY, 0
    # All file I/O happened before taking the SQLite writer lock. Match the
    # archived bytes, not just a symbol/day or an approximate row count.
    db.executemany("DELETE FROM series WHERE symbol=? AND name='spot:depth' AND observed=? AND payload=?",
                   [(s, t, p) for (s, t), p in checked.items()])
    db.execute("INSERT OR REPLACE INTO settings VALUES('spot_expiry',?)", (json.dumps([day, after]),))


def _gap(db, symbol, name, start, end, now, state='pending', attempts=0, retry=None):
    if start <= end:
        db.execute('INSERT INTO series_gaps VALUES(?,?,?,?,?,?,?,?)',
                   (symbol, name, start, end, state, attempts, now if retry is None else retry, now))


def detect(db, symbol, name, expected, now):
    """Scan the newly covered interval. Never infer a hole before the first known point."""
    pair = symbol, name
    last = db.execute('SELECT max(observed) FROM series WHERE symbol=? AND name=? AND observed<=?',
                      (*pair, expected)).fetchone()[0]
    if last is None:
        return
    cursor = db.execute('SELECT scanned FROM series_progress WHERE symbol=? AND name=?', pair).fetchone()
    cutoff = expected-HORIZON
    if cursor:
        start = cursor[0]+STEP
        if start < cutoff:
            # A downgraded collector can keep inserting rows without advancing
            # our cursor. Never label already present history as a long outage.
            anchor = db.execute('''SELECT max(observed) FROM series WHERE symbol=? AND name=?
                                   AND observed BETWEEN ? AND ?''', (*pair, start, cutoff)).fetchone()[0]
            if anchor is not None:
                start = anchor+STEP
    else:
        # On upgrading, audit the recent window. If the last observation before
        # it was much older, keep the unrepairable portion of that outage too.
        anchor = db.execute('SELECT max(observed) FROM series WHERE symbol=? AND name=? AND observed<=?',
                            (*pair, cutoff)).fetchone()[0]
        first = anchor if anchor is not None else db.execute(
            'SELECT min(observed) FROM series WHERE symbol=? AND name=?', pair).fetchone()[0]
        start = first+STEP
    if start > last and cursor:
        return
    if start < cutoff:
        _gap(db, *pair, start, min(last-STEP, cutoff-STEP), now, 'expired')
        start = cutoff
    for (stamp,) in db.execute('''SELECT observed FROM series WHERE symbol=? AND name=?
                                  AND observed BETWEEN ? AND ? ORDER BY observed''', (*pair, start, last)):
        _gap(db, *pair, start, stamp-STEP, now)
        start = stamp+STEP
    db.execute('''INSERT INTO series_progress VALUES(?,?,?) ON CONFLICT(symbol,name)
                  DO UPDATE SET scanned=excluded.scanned''', (*pair, last))


def valid_value(value, *, signed=False):
    try:
        number = float(value)
        return not isinstance(value, bool) and math.isfinite(number) and (signed or number >= 0)
    except (TypeError, ValueError, OverflowError):
        return False


def fetch(request, base, symbol, name, start, end, *, historical=False):
    # Binance's taker series uses the start of the measured interval as timestamp.
    shift = STEP if name == 'takerlongshortRatio' else 0
    # Preserve the existing live request. For a single skipped observation do
    # not send an empty [t,t) window to providers using an exclusive end time.
    bounds = {'endTime': end+shift+1} if historical else {}
    rows = request(base, '/futures/data/'+name, symbol=symbol, period='5m', startTime=start+shift,
                   limit=(end-start)//STEP+1, **bounds)
    previous = start-STEP
    if not isinstance(rows, list):
        raise ValueError('invalid derivatives response')
    for row in rows:
        if not isinstance(row, dict) or row.get('symbol', symbol) != symbol:
            raise ValueError('invalid derivatives response')
        stamp = row.get('timestamp')
        if type(stamp) is not int or not previous < stamp <= end or stamp % STEP:
            raise ValueError('invalid derivatives timestamp')
        field = {'openInterestHist':'sumOpenInterest', 'takerlongshortRatio':'buySellRatio'}.get(name, 'longShortRatio')
        if not valid_value(row.get(field)) and not (field == 'buySellRatio' and
                all(valid_value(row.get(k)) for k in ('buyVol', 'sellVol'))):
            raise ValueError('invalid derivatives observation')
        previous = stamp
    return rows


def repair_one(db, symbols, now, request, base, sample):
    """One page per scheduled run. No SQLite write transaction during the network call."""
    if not symbols:
        return
    marks = ','.join('?' for _ in symbols)
    gap = db.execute(f'''SELECT symbol,name,start,end,attempts FROM series_gaps
                         WHERE state='pending' AND retry<=? AND symbol IN ({marks})
                         ORDER BY retry,start LIMIT 1''', (now, *symbols)).fetchone()
    if not gap:
        return
    symbol, name, start, end, attempts = gap
    pair = symbol, name
    limit = min(start+(PAGE-1)*STEP, end)
    cutoff = now//STEP*STEP-HORIZON-(STEP if name == 'takerlongshortRatio' else 0)
    query_from = max(start, cutoff)
    existing = {t for (t,) in db.execute('''SELECT observed FROM series WHERE symbol=? AND name=?
                                           AND observed BETWEEN ? AND ?''', (*pair, start, limit))}
    missing = set(range(query_from, limit+1, STEP))-existing
    result = []
    state = 'pending'
    if missing:
        try:
            result = fetch(request, base, symbol, name, min(missing), max(missing), historical=True)
        except (OSError, ValueError) as error:
            code = error.code if isinstance(error, HTTPError) else None
            if code in (404, 405, 410):
                state = 'unsupported'
            elif code != 400:
                # A broken endpoint must not starve other pairs or spend the
                # missing-data retry budget. Keep the scheduler's 429 handling.
                with db:
                    db.execute('''UPDATE series_gaps SET retry=? WHERE symbol=? AND name=?
                                  AND start=? AND state='pending' ''', (now+RETRY[0], *pair, start))
                raise
        attempts += 1
        if state == 'pending' and attempts > len(RETRY):
            state = 'unavailable'
    # The ordinary poll may already have recovered a point while we waited.
    # A repair must never replace that new value with an older response.
    removed = db.execute('''DELETE FROM series_gaps WHERE symbol=? AND name=? AND start=?
                            AND end=? AND state='pending' ''', (*pair, start, end))
    if not removed.rowcount:
        return
    for row in result:
        stamp = row['timestamp']
        if stamp in missing and not db.execute('SELECT 1 FROM series WHERE symbol=? AND name=? AND observed=?',
                                               (*pair, stamp)).fetchone():
            sample(db, *pair, stamp, row)
    present = {t for (t,) in db.execute('''SELECT observed FROM series WHERE symbol=? AND name=?
                                          AND observed BETWEEN ? AND ?''', (*pair, start, limit))}

    def outcome(t):
        return 'repaired' if t in present else 'expired' if t < cutoff else state

    for outcome_name, stamps in groupby(range(start, limit+1, STEP), outcome):
        chunk = list(stamps)
        retry = now+RETRY[attempts-1] if outcome_name == 'pending' else now
        _gap(db, *pair, chunk[0], chunk[-1], now, outcome_name, attempts, retry)
    _gap(db, *pair, limit+STEP, end, now)


def status(db, now):
    from storage import watchlist
    result = dict(open=0, missing=0, activeMissing=0, repaired=0, unavailable=0, revisions=0, recent=[])
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='series_gaps'").fetchone():
        return result
    result['revisions'] = db.execute('SELECT count(*) FROM series_revisions').fetchone()[0]
    for state, count, points in db.execute('SELECT state,count(*),sum((end-start)/?+1) FROM series_gaps GROUP BY state', (STEP,)):
        if state == 'pending':
            result.update(open=count, missing=points)
        elif state == 'repaired':
            result['repaired'] = points
        else:
            result['unavailable'] += points
    active = set(watchlist(db, now))
    result['activeMissing'] = sum(points for symbol, points in db.execute(
        "SELECT symbol,sum((end-start)/?+1) FROM series_gaps WHERE state='pending' GROUP BY symbol", (STEP,))
        if symbol in active)
    result['recent'] = [dict(symbol=symbol, name=name, start=start, end=end, count=(end-start)//STEP+1,
                             state='paused' if state == 'pending' and symbol not in active else state,
                             attempts=attempts, updated=updated)
                        for symbol, name, start, end, state, attempts, updated in db.execute('''
            SELECT symbol,name,start,end,state,attempts,updated FROM series_gaps ORDER BY updated DESC LIMIT 30''')]
    return result
