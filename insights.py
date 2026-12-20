"""Read-only market breadth, source health and reproducible forecast reviews."""

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import performance
import stream_quality
from storage import DERIVATIVES, MARKET_SYMBOL, MINUTE, SYMBOL, WIDTH, frame_start, watchlist
from scorecard import counts, read_ledger


BEIJING = timezone(timedelta(hours=8))
STEP = 5 * MINUTE


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def radar(db, now):
    """Use one consistent snapshot. Never interpret missing five-minute intervals as flat."""
    result = dict(rows=[], now=now, announcements=[], updated=None, delayed=True)
    if db is None:
        return result
    meta = {name: json.loads(payload) for name, payload in db.execute(
        "SELECT name,payload FROM latest WHERE symbol='' AND name IN ('announcements','perpetuals')")}
    contracts = set(meta.get('perpetuals', []))
    result['announcements'] = [dict(title=item['title'], t=item.get('releaseDate'))
                               for item in meta.get('announcements', []) if isinstance(item, dict)
                               and isinstance(item.get('title'), str)][:10]
    quotes = db.execute("SELECT symbol,updated,payload FROM latest WHERE name='market'")
    for symbol, updated, payload in quotes:
        if symbol not in contracts or not MARKET_SYMBOL.fullmatch(symbol) or updated > now+5000:
            continue
        try:
            quote = json.loads(payload)
            last, change, volume = (number(quote[key]) for key in ('lastPrice', 'priceChangePercent', 'quoteVolume'))
        except (TypeError, ValueError, KeyError):
            continue
        if last is None or last <= 0 or change is None or volume is None or volume < 0:
            continue
        samples = db.execute("""SELECT observed,payload FROM series WHERE symbol=? AND name='market5m'
                                AND observed<=? ORDER BY observed DESC LIMIT 13""", (symbol, now))
        history = {}
        for t, row in samples:
            try:
                history[t] = number(json.loads(row)[0])
            except (TypeError, IndexError, ValueError, KeyError):
                continue
        # series.observed is the *collector's* 5m bucket, not the (slightly earlier)
        # ticker closeTime. Never bridge a missing baseline with a different interval.
        end = max(history, default=0)
        def move(steps):
            base = history.get(end - steps*STEP)
            if base and base > 0 and abs(end-updated) <= STEP and history.get(end) == last:
                return round((last/base-1)*100, 4)
        result['rows'].append(dict(symbol=symbol, watchable=bool(SYMBOL.fullmatch(symbol)),
                                   last=last, change=change, volume=volume,
                                   m5=move(1), h1=move(12), updated=updated,
                                   trend=[history.get(end-i*STEP) for i in range(12, -1, -1)]))
    newest = max((row['updated'] for row in result['rows']), default=None)
    if newest:
        result['updated'] = newest
        result['delayed'] = now-newest > 7*MINUTE
        result['rows'] = [row for row in result['rows'] if newest-row['updated'] < STEP]
    return result


def quality(db, now):
    """Event age and measured closed-window coverage are different quantities."""
    sources = []
    if db is None:
        return sources
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master
        WHERE name IN ('stream_archive','stream_interruptions','stream_watch')""")}
    for symbol in watchlist(db, now):
        # Do not read the sizeable heatmap snapshots or scan archived files.
        stamps, receipt = {}, {}
        for key, stamp, payload in db.execute('''SELECT name,updated,
                CASE WHEN name GLOB 'ws:*' OR name GLOB 'rest:*' THEN payload END FROM latest WHERE symbol=?
                AND (name GLOB 'ws:*' OR name GLOB 'rest:*' OR name GLOB 'link:*'
                     OR name IN ('openInterest','depth','ticker','mark','ticker/bookTicker'))''', (symbol,)):
            stamps[key] = stamp
            if key.startswith(('ws:', 'rest:')):
                data = json.loads(payload)
                if isinstance(data, dict) and type(data.get('received')) is int:
                    receipt[key] = data['received']
        published = {}
        if 'stream_archive' in tables:
            published = {(source, market, kind): (through, written) for source, market, kind, through, written in
                         db.execute('SELECT source,market,kind,through,written FROM stream_archive WHERE symbol=?',
                                    (symbol,))}
        offline = {}
        if 'stream_interruptions' in tables:
            offline = dict(db.execute('''SELECT channel,started FROM stream_interruptions
                                         WHERE symbol=? AND ended IS NULL''', (symbol,)))
        watch = db.execute('SELECT since FROM stream_watch WHERE symbol=?',
                           (symbol,)).fetchone() if 'stream_watch' in tables else None
        since = watch[0] if watch else 0
        feeds = []

        def add(name, stamp, key, repair, ttl=None, have=None, expected=None, offset=0):
            age = round((now-stamp)/1000, 1) if stamp else None
            state = 'event' if ttl is None else ('missing' if age is None else 'late'
                    if not -5000 <= now-stamp <= ttl*1000 else 'gap' if have != expected else 'ok')
            through, written = published.get(key, (None, None))
            row = dict(name=name, time=stamp, age=age, state=state, have=have, expected=expected,
                       archiveAt=written, archiveThrough=through+offset if through is not None else None,
                       repair=repair)
            feeds.append(row)
            return row

        def push(name, kind, ttl, fallback=None):
            market = 'spot' if kind.startswith('spot_') else 'futures'
            plain = kind.removeprefix('spot_')
            key = 'ws:'+kind
            channel = stream_quality.channel(kind)
            restored = stamps.get('link:'+channel)
            repair = 'trade' if plain == 'aggTrade' else 'close' if plain.startswith('kline_') else 'none'
            row = add(name, stamps.get(key), ('websocket', market, plain), repair, ttl)
            row.update(wsReceived=receipt.get(key), channel=channel, downSince=offline.get(channel),
                       restoredAt=restored, irregular=ttl is None)
            if row['downSince'] is not None:
                row['state'] = 'down'
            elif ttl and row['state'] == 'ok' and (receipt.get(key) or row['time']) < max(since, restored or 0):
                row['state'] = 'waiting'
            elif ttl and row['state'] == 'ok' and key in receipt and not -5000 <= now-receipt[key] <= ttl*1000:
                row['state'] = 'late'
            row['wsState'] = row['state']
            if fallback:
                rest = 'rest:'+fallback
                stamp = stamps.get(rest)
                row.update(restTime=stamp, restReceived=receipt.get(rest))
                # A subsequent WS push supersedes an earlier REST observation;
                # a disconnect alone cannot reactivate the old fallback.
                seen = receipt.get(rest)
                boundary = max(since, row['downSince'] or 0, restored or 0)
                if (row['state'] != 'ok' and stamp and seen and stamp == stamps.get(fallback)
                        and -5000 <= now-stamp <= ttl*1000 and -5000 <= now-seen <= ttl*1000
                        and seen >= boundary and seen > receipt.get(key, 0)):
                    row['state'] = 'fallback'

        push('24h 行情', 'ticker', 20, 'ticker')
        push('标记价格', 'markPrice', 20, 'mark')
        add('持仓量', stamps.get('openInterest'), ('series', 'futures', 'openInterest'), 'none', 20)
        push('盘口', 'depth20', 20, 'depth')
        push('最优报价', 'bookTicker', 20, 'ticker/bookTicker')
        push('合约成交', 'aggTrade', None)
        push('强平快照', 'forceOrder', None)
        push('现货行情', 'spot_ticker', 30)
        push('现货盘口', 'spot_depth20', 30)
        push('现货最优报价', 'spot_bookTicker', 30)
        push('现货成交', 'spot_aggTrade', None)
        add('资金费结算', db.execute("SELECT max(observed) FROM series WHERE symbol=? AND name='fundingRate'",
                                  (symbol,)).fetchone()[0], ('series', 'futures', 'fundingRate'), 'limited')
        for frame in (*WIDTH, 'spot_1m', 'spot_5m'):
            end = frame_start(frame, now-10000)
            width = WIDTH[frame.removeprefix('spot_')]
            total = 60 if width == MINUTE else 12
            recent, have = db.execute('''SELECT max(opened),count(*) FROM candles
                WHERE symbol=? AND frame=? AND opened>=? AND opened<?''',
                (symbol, frame, end-width*total, end)).fetchone()
            add(frame.replace('spot_', '现货 ')+' 收盘', recent+width if recent is not None else None,
                ('candle', 'spot' if frame.startswith('spot_') else 'futures', frame), 'candle',
                width//1000+10, have, total, width)
            if frame != 'spot_5m':
                stream = 'spot_kline_1m' if frame == 'spot_1m' else 'kline_'+frame
                push(frame.replace('spot_', '现货 ')+' 推送', stream, 20)
        for key, name in zip(DERIVATIVES, ('历史持仓', '主动买卖比', '全市场账户', '大户账户', '大户持仓')):
            offset = STEP if key == 'takerlongshortRatio' else 0
            end = (now-MINUTE)//STEP*STEP-offset
            recent, have = db.execute('''SELECT max(observed),count(*) FROM series
                WHERE symbol=? AND name=? AND observed BETWEEN ? AND ?''', (symbol, key, end-11*STEP, end)).fetchone()
            add(name, recent+offset if recent is not None else None,
                ('series', 'futures', key), 'limited', 360, have, 12, offset)
        sources.append(dict(symbol=symbol, feeds=feeds))
    return sources


def review(folder, now, horizon, days=0, minimum=0):
    """Derive the curve and period tables from the same validated, read-only ledger."""
    if (horizon not in ('15m', '1h', '4h') or folder.is_symlink()
            or days not in (0, 7, 30, 90, 365) or minimum not in (0, 40, 50, 60, 70)):
        raise ValueError('invalid forecast review')
    result = dict(unit=horizon, days=days, minimum=minimum, points=[], errors=[], daily=[], weekly=[],
                  total=0, warning=None, performance=None)
    try:
        rows, trials = read_ledger(folder, now, evidence_for=horizon)
        selected = performance.select(rows[horizon], now, days, minimum)
        plans = performance.select(trials, now, days, minimum) if horizon == '1h' else None
        result['performance'] = performance.report(selected, plans)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, ArithmeticError):
        result['warning'] = '台账不完整，暂不展示复盘统计。请检查核验服务。'
        return result
    groups = {'daily': defaultdict(list), 'weekly': defaultdict(list)}
    verified = []
    for row in selected:
        if row.get('recordError'):
            result['warning'] = '部分核验记录异常，未计入准确率。'
        day = datetime.fromtimestamp(row['snapshotMs']/1000, BEIJING).date()
        groups['daily'][day].append(row)
        groups['weekly'][day-timedelta(days=day.weekday())].append(row)
        if row['status'] == 'VERIFIED':
            verified.append(row)
    correct = 0
    errors = []
    for index, row in enumerate(verified, 1):
        correct += int(row['correct'])
        if index > len(verified)-300:
            result['points'].append(dict(t=row['snapshotMs'], total=index, accuracy=round(100*correct/index, 2)))
        if not row['correct']:
            errors.append({key: row.get(key) for key in ('snapshotMs', 'direction', 'actual', 'confidence',
                                                        'price', 'close', 'lower', 'upper', 'review')})
    result.update(total=len(verified), errors=errors[-100:][::-1])
    for unit, periods in groups.items():
        for start in sorted(periods, reverse=True)[:90]:
            items = periods[start]
            stats = counts([row for row in items if row['status'] == 'VERIFIED'])
            result[unit].append(dict(start=start.isoformat(), issued=len(items), **stats))
    return result
