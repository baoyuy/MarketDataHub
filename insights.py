"""Read-only market breadth, source health and reproducible forecast reviews."""

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import performance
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
    for symbol in watchlist(db, now):
        stamps = dict(db.execute('SELECT name,updated FROM latest WHERE symbol=?', (symbol,)))
        feeds = []

        def add(name, stamp, ttl=None, have=None, expected=None):
            age = round((now-stamp)/1000, 1) if stamp else None
            state = 'event' if ttl is None else ('missing' if age is None else 'late'
                    if not -5 <= age <= ttl else 'gap' if have != expected else 'ok')
            feeds.append(dict(name=name, time=stamp, age=age, state=state, have=have, expected=expected))

        for name, key, ttl in [('24h 行情', 'ticker', 20), ('标记价格', 'mark', 20), ('持仓量', 'openInterest', 20),
                               ('盘口', 'depth', 20), ('最优报价', 'ticker/bookTicker', 20),
                               ('合约成交', 'aggTrade', None), ('强平快照', 'liquidation', None),
                               ('现货行情', 'spot:ticker', 30), ('现货盘口', 'spot:depth', 30),
                               ('现货最优报价', 'spot:ticker/bookTicker', 30), ('现货成交', 'spot_aggTrade', None)]:
            add(name, stamps.get(key), ttl)
        add('资金费结算', db.execute("SELECT max(observed) FROM series WHERE symbol=? AND name='fundingRate'",
                                  (symbol,)).fetchone()[0])
        for frame in (*WIDTH, 'spot_1m', 'spot_5m'):
            end = frame_start(frame, now-10000)
            width = WIDTH[frame.removeprefix('spot_')]
            total = 60 if width == MINUTE else 12
            recent, have = db.execute('''SELECT max(opened),count(*) FROM candles
                WHERE symbol=? AND frame=? AND opened>=? AND opened<?''',
                (symbol, frame, end-width*total, end)).fetchone()
            add(frame.replace('spot_', '现货 ')+' 收盘', recent+width if recent is not None else None,
                width//1000+10, have, total)
            if frame != 'spot_5m':
                stream = 'ws:spot_kline_1m' if frame == 'spot_1m' else 'ws:kline_'+frame
                add(frame.replace('spot_', '现货 ')+' 推送', stamps.get(stream), 20)
        for key, name in zip(DERIVATIVES, ('历史持仓', '主动买卖比', '全市场账户', '大户账户', '大户持仓')):
            offset = STEP if key == 'takerlongshortRatio' else 0
            end = (now-MINUTE)//STEP*STEP-offset
            recent, have = db.execute('''SELECT max(observed),count(*) FROM series
                WHERE symbol=? AND name=? AND observed BETWEEN ? AND ?''', (symbol, key, end-11*STEP, end)).fetchone()
            add(name, recent+offset if recent is not None else None, 360, have, 12)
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
