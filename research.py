"""Read models for the market research desk. Never feed previews back into the ledger."""

import json
import math
from collections import defaultdict
from functools import lru_cache

import archive
import compaction
from storage import CORE, DAY, MINUTE, SYMBOL, event_day, get


STEP = 5 * MINUTE
HEAT_STEP = 15_000
HEAT_SLOTS = 120
VIEWS = ('derivatives', 'ratios', 'flow', 'basis', 'depth', 'liquidations')
FORCE_PARTS = 256
FORCE_PENDING = 4096


def _number(value, signed=False):
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # Leave headroom for products and ratios even with malformed market payloads.
    if isinstance(value, bool) or not math.isfinite(x) or (x < 0 and not signed):
        return None
    return x if x == 0 or 1e-50 <= abs(x) <= 1e50 else None


def _latest(db, symbol, key, now):
    try:
        data = get(db, symbol, key, now, 20_000) if db else None
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _series(db, symbol, name, start, end, limit=320):
    if db is None:
        return
    for ts, row in db.execute('''SELECT observed,payload FROM series WHERE symbol=? AND name=?
        AND observed BETWEEN ? AND ? ORDER BY observed LIMIT ?''', (symbol, name, start, end, limit)):
        item = json.loads(row)
        if isinstance(item, dict) and item.get('symbol', symbol) == symbol:
            yield ts, item


def _derivatives(db, symbol, start, end, now, warnings):
    mark = _latest(db, symbol, 'mark', now)
    oi = _number(_latest(db, symbol, 'openInterest', now).get('openInterest'))
    if oi is None or not mark:
        warnings.append('实时持仓量或标记价格尚未就绪，已隐藏过期报价。')
    points = []
    previous = None
    # Include the sample immediately before this window only to compute its first delta.
    for ts, row in _series(db, symbol, 'openInterestHist', start, end):
        quantity = _number(row.get('sumOpenInterest'))
        if ts % STEP or quantity is None:
            continue
        if ts > start:
            prior = previous[1] if previous and previous[0] == ts - STEP else None
            points.append(dict(t=ts, oi=quantity, value=_number(row.get('sumOpenInterestValue')),
                               change=quantity-prior if prior is not None else None,
                               changePct=100*(quantity-prior)/prior if prior else None))
        previous = ts, quantity
    funding = []
    for ts, row in _series(db, symbol, 'fundingRate', now-30*DAY, now, 1000):
        rate = _number(row.get('fundingRate'), signed=True)
        if rate is not None:
            funding.append(dict(t=ts, ratePct=rate*100))
    if not funding:
        warnings.append('近 30 天暂无已结算资金费率。')
    rate = _number(mark.get('lastFundingRate'), signed=True)
    due = _number(mark.get('nextFundingTime'))
    return dict(points=points, oi=oi, mark=_number(mark.get('markPrice')), index=_number(mark.get('indexPrice')),
                fundingPct=rate*100 if rate is not None else None, nextFunding=int(due) if due and now < due <= now+DAY else None,
                funding=funding)


def _ratios(db, symbol, start, end, warnings):
    names = {'global': 'globalLongShortAccountRatio', 'account': 'topLongShortAccountRatio',
             'position': 'topLongShortPositionRatio'}
    points = {}
    for field, name in names.items():
        for ts, row in _series(db, symbol, name, start+1, end):
            ratio = _number(row.get('longShortRatio'))
            if ts % STEP == 0 and ratio is not None:
                points.setdefault(ts, dict.fromkeys(names))[field] = ratio
    if any(None in row.values() for row in points.values()):
        warnings.append('部分多空数据尚未发布或缺失，不使用其他时间的值填充。')
    return dict(points=[dict(t=ts, **points[ts]) for ts in sorted(points)])


def _closed(db, symbol, frame, start, end):
    if db is None:
        return
    for ts, raw in db.execute('''SELECT opened,payload FROM candles WHERE symbol=? AND frame=?
        AND opened>=? AND opened<? ORDER BY opened LIMIT 288''', (symbol, frame, start, end)):
        row = json.loads(raw)
        if (isinstance(row, list) and len(row) >= 7 and not ts % STEP and row[0] == ts
                and row[6] == ts+STEP-1 and _number(row[4])):
            yield ts+STEP, row


def _trade_flow(row):
    if len(row) < 11:
        return None
    volume, quote, buy_qty, buy = (_number(row[i]) for i in (5, 7, 9, 10))
    if None in (volume, quote, buy_qty, buy) or buy_qty > volume or buy > quote:
        return None
    sell, sell_qty = quote-buy, volume-buy_qty
    return dict(buy=buy, sell=sell, buyQty=buy_qty, sellQty=sell_qty, net=buy-sell,
                ratio=buy_qty/sell_qty if sell_qty else None, buyPct=100*buy/quote if quote else None,
                vwap=quote/volume if volume else None)


def _flows(db, symbol, view, start, end, warnings):
    points = []
    spot = dict(_closed(db, symbol, 'spot_5m', start, end)) if view == 'basis' else {}
    cvd = volume_delta = 0
    for ts, row in _closed(db, symbol, '5m', start, end):
        flow = _trade_flow(row)
        if view == 'flow' and flow:
            if points and ts != points[-1]['t'] + STEP:
                cvd = volume_delta = 0
            cvd += flow['net']
            volume_delta += flow['buyQty']-flow['sellQty']
            points.append(dict(t=ts, cvd=cvd, cvdQty=volume_delta, **flow))
        elif view == 'basis' and ts in spot:
            # Same trading pair, same confirmed close. No forward-fill between venues.
            futures, cash = float(row[4]), float(spot[ts][4])
            points.append(dict(t=ts, futures=futures, spot=cash, basis=futures-cash,
                               basisPct=100*(futures-cash)/cash, futuresNet=(flow or {}).get('net'),
                               spotNet=(_trade_flow(spot[ts]) or {}).get('net')))
    if view == 'basis' and not spot:
        warnings.append('所选区间缺少同名现货 5 分钟收盘记录，无法计算基差。')
    return dict(points=points)


def _book(row):
    if not isinstance(row, dict):
        return None
    levels = {}
    for key in ('bids', 'asks'):
        side = row.get(key)
        if not isinstance(side, list) or not side:
            return None
        levels[key] = []
        for pair in side[:20]:
            if not isinstance(pair, list) or len(pair) < 2:
                return None
            price, qty = map(_number, pair[:2])
            if not price or not qty:
                return None
            levels[key].append([price, qty])
        levels[key].sort(key=lambda level: level[0], reverse=key == 'bids')
    if levels['bids'][0][0] < levels['asks'][0][0]:
        return levels
    return None


def _pressure(bid, ask):
    return dict(bid=bid, ask=ask, pressurePct=100*bid/(bid+ask) if bid and ask else None)


def _depth(db, symbol, start, now, warnings):
    step = MINUTE if now-start <= 4*60*MINUTE else STEP
    raw = _latest(db, symbol, 'depth', now)
    book = _book(raw)
    if book:
        bid, ask = (sum(p*q for p, q in book[side][:10]) for side in ('bids', 'asks'))
    else:
        warnings.append('当前盘口未就绪或已过期。')
        bid = ask = None
    points, heat = [], []
    if db is not None:
        # Downsample on the index first: at 5s cadence only decode 1 in 60 rows for a day.
        samples = db.execute('''SELECT observed,payload FROM series WHERE symbol=? AND name='depth'
            AND observed IN (SELECT max(observed) FROM series WHERE symbol=? AND name='depth'
                AND observed BETWEEN ? AND ? GROUP BY observed/?) ORDER BY observed''',
                             (symbol, symbol, start, now, step))
        for ts, row in samples:
            summary = json.loads(row)
            if not isinstance(summary, dict):
                continue
            bids, asks = _number(summary.get('bids')), _number(summary.get('asks'))
            if bids and asks:
                observed = summary.get('time')
                if type(observed) is not int or not ts <= observed < ts+(5000 if symbol in CORE else 15000):
                    observed = None
                if observed is None or observed <= now:
                    points.append(dict(t=ts, sampledAt=observed, **_pressure(bids, asks)))
        ticks = db.execute('''SELECT updated,payload FROM latest WHERE symbol=? AND name GLOB 'heat20:*'
            AND updated BETWEEN ? AND ? ORDER BY updated LIMIT ?''',
                           (symbol, now-HEAT_STEP*HEAT_SLOTS, now, HEAT_SLOTS))
        for ts, row in ticks:
            snapshot = _book(json.loads(row))
            if snapshot:
                heat.append(dict(t=ts, **snapshot))
    if len(heat) < HEAT_SLOTS-1:
        warnings.append('热力图仅展示已采到的 20 档快照，升级后逐步积累近 30 分钟数据。')
    if len(points) < (now-start)//step:
        warnings.append('部分时段缺少盘口摘要。')
    return dict(points=points, heat=heat, step=step, heatStep=HEAT_STEP, updated=raw.get('T') if book else None,
                **(book or dict(bids=[], asks=[])), **_pressure(bid, ask))


def _forced(raw, symbol):
    try:
        order = json.loads(raw)['o']
        if not isinstance(order, dict) or order.get('s') != symbol or order.get('S') not in ('BUY', 'SELL'):
            return None
        price, qty, stamp = _number(order.get('ap')), _number(order.get('z')), order.get('T')
        # q and p are the *requested* amount and limit. Never count them as fills.
        if price and qty and type(stamp) is int:
            return stamp, 'long' if order['S'] == 'SELL' else 'short', price, qty
    except (ValueError, TypeError, KeyError):
        pass
    return None


def _read_forced(root, part, symbol, mtime):
    # mtime invalidates cached values if a file changes in place despite its immutable identity.
    pa, pq = archive._arrow()
    import pyarrow.compute as pc
    result = []
    try:
        with pq.ParquetFile(pa.BufferReader(part.checked_bytes(root)), page_checksum_verification=True) as reader:
            if reader.metadata.num_rows != part.rows or not reader.schema_arrow.equals(archive.schema()):
                raise ValueError('强平归档校验失败')
            for batch in reader.iter_batches(batch_size=2048, columns=['symbol', 'payload'], use_threads=False):
                values = pc.filter(batch.column(1), pc.equal(batch.column(0), symbol))
                result.extend(_forced(item.as_py(), symbol) for item in values)
    except pa.ArrowException as error:
        raise ValueError('强平归档读取失败') from error
    return result


# A hot dashboard must not continually decode the same small immutable parts.
_cached_forced = lru_cache(maxsize=256)(_read_forced)


def _liquidations(db, data, symbol, start, now, warnings):
    events = []
    if db is not None:
        # The queue and archive manifest are read in the same WAL snapshot. Restrict
        # queue lookups to the existing partial identity index, not all event kinds.
        pending = db.execute('''SELECT payload FROM raw_events INDEXED BY raw_event_identity
            WHERE source='websocket' AND market='futures' AND symbol=? AND kind='forceOrder'
            AND event_key IS NOT NULL ORDER BY event_key DESC LIMIT ?''', (symbol, FORCE_PENDING+1)).fetchall()
        events.extend(_forced(row, symbol) for (row,) in pending[:FORCE_PENDING])
        parts = []
        # Archive days use event time E, while the dashboard filters by trade time T.
        for day in sorted({event_day(start), event_day(now), event_day(now+5000)}, reverse=True):
            # The canonical path is also the primary key. Avoid a sort over all archives.
            prefix = f'archive/date={day}/market=futures/kind=forceOrder/'
            parts.extend(compaction.Part(*row) for row in db.execute(
                f'''SELECT {compaction.COLUMNS} FROM archive_parts WHERE path>? AND path<?
                    ORDER BY path DESC LIMIT ?''', (prefix, prefix+'~', FORCE_PARTS+1)))
        if db.in_transaction and db.execute('PRAGMA query_only').fetchone()[0]:
            db.rollback()  # Do not pin any WAL pages while reading files.
        if len(pending) > FORCE_PENDING or len(parts) > FORCE_PARTS:
            warnings.append('强平记录超过查询上限，仅统计最近读取的批次。')
        size = rows = 0
        for part in parts[:FORCE_PARTS]:
            rows += part.rows
            size += part.size
            if part.rows <= 0 or part.size <= 0 or rows > 100_000 or size > 16*1024**2:
                warnings.append('强平归档量较大，仅统计部分批次。')
                break
            try:
                reader = _cached_forced if part.rows <= 256 else _read_forced
                events.extend(reader(data, part, symbol, part.file(data).stat().st_mtime_ns))
            except (OSError, ValueError, TypeError, RuntimeError, ImportError):
                warnings.append('部分强平分片暂不可读或正在合并，统计可能不完整。')
                break
    if None in events:
        warnings.append('已排除缺少有效成交价格、数量或方向的强平快照。')
    # A snapshot can be redelivered after its queue row has been archived. There
    # is no public order ID; count identical trade-time/side/price/fill tuples once.
    unique = sorted({item for item in events if item and start <= item[0] <= now}, reverse=True)
    buckets = defaultdict(lambda: dict(long=0, short=0))
    recent = []
    for ts, side, price, qty in unique:
        value = price*qty
        buckets[ts//STEP*STEP][side] += value
        if len(recent) < 100:
            recent.append(dict(t=ts, side=side, price=price, qty=qty, value=value))
    if not recent:
        warnings.append('所选时段未观测到有效强平快照，不代表市场没有强平。')
    totals = {key: sum(row[key] for row in buckets.values()) if recent else None for key in ('long', 'short')}
    return dict(points=[dict(t=t, **buckets[t]) for t in sorted(buckets)], events=recent, count=len(unique),
                updated=recent[0]['t'] if recent else None, **totals)


def query(db, data, symbol, view, hours, now):
    if not SYMBOL.fullmatch(symbol) or view not in VIEWS or type(hours) is not int or hours not in (1, 4, 12, 24):
        raise ValueError('无效的研究查询')
    warnings = []
    if db is None:
        warnings.append('未挂载行情数据库，无法读取研究序列。')
    span = hours*60*MINUTE
    end = now//STEP*STEP
    start = end-span
    if view == 'liquidations':
        result = _liquidations(db, data, symbol, now-span, now, warnings)
    elif view == 'depth':
        result = _depth(db, symbol, now-span, now, warnings)
    else:
        if view == 'derivatives':
            result = _derivatives(db, symbol, start, end, now, warnings)
        elif view == 'ratios':
            result = _ratios(db, symbol, start, end, warnings)
        else:
            result = _flows(db, symbol, view, start, end, warnings)
        points = result['points']
        result['updated'] = points[-1]['t'] if points else None
        if not points:
            warnings.append('所选时段暂无有效 5 分钟数据。')
        elif len(points) < span//STEP:
            warnings.append('部分 5 分钟数据待发布或存在缺口。' + ('CVD 遇缺口重新起算。' if view == 'flow' else ''))
        if points and end-points[-1]['t'] > STEP:
            warnings.append('最新统计已延迟，展示的是历史数据。')
    result.setdefault('step', STEP)
    return dict(view=view, symbol=symbol, hours=hours, now=now, warnings=warnings, **result)
