"""Supervise the Go WebSocket process and reconcile closed data with public REST."""

import json
import logging
import os
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import alerts
import archive
import daily
import gap_jobs
import ingress
import maintenance
import operations
import pressure
import quality
import scrub
import trade_repair
import compaction
import series_quality
import stream_quality
import telemetry
import warehouse
from research import HEAT_SLOTS, HEAT_STEP
from storage import (CORE, DATA, DAY, DERIVATIVES, MINUTE, ROOT, WIDTH, cache_indicators, database,
                     archive_status, frame_start, get, missing_start, now_ms, public, put, queue_event,
                     sample, save_bars, validate_bars, watchlist)


STOP = threading.Event()
BACKOFF = 0
PULSE = ingress.Pulse()


class PublicationPending(Exception):
    pass


def request(origin, path, **params):
    global BACKOFF
    if time.monotonic() < BACKOFF:
        raise ValueError('REST rate-limit backoff')
    url = origin+path+'?'+urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code in (418, 429):
            BACKOFF = time.monotonic()+max(60, int(error.headers.get('Retry-After', 60)))
        raise


def event_identity(kind, row):
    plain = kind.removeprefix('spot_')
    if plain == 'aggTrade':
        return row.get('a')
    if plain == 'depth20':
        return row.get('u', row.get('lastUpdateId'))
    if plain == 'bookTicker':
        return row.get('u', row.get('T', row.get('E')))
    if plain.startswith('kline_'):
        candle = row.get('k', {})
        return ':'.join(str(value) for value in
                        (plain, row.get('E'), *(candle.get(k) for k in ('t', 'n', 'x', 'o', 'h', 'l', 'c', 'v'))))
    if plain == 'forceOrder':
        order = row.get('o', {})
        return ':'.join(str(value) for value in
                        (row.get('E'), *(order.get(name, '') for name in ('T', 's', 'S', 'p', 'q', 'ap', 'z', 'X'))))
    return row.get('E', row.get('T'))


def stream_event(db, event, now, timings=None, metrics=None):
    if event['kind'] == '_link':
        stream_quality.link(db, event['data'], now)
        return
    symbol, kind, row = event['symbol'], event['kind'], event['data']
    embedded = row.get('s') or (row['o'].get('s') if kind == 'forceOrder' else None)
    if embedded is not None and embedded != symbol:
        return
    market = 'spot' if kind.startswith('spot_') else 'futures'
    plain = kind.removeprefix('spot_')
    # Spot bookTicker and depth can lack exchange time. Use the socket's read
    # time, not the wall clock at the end of a potentially backlogged pipe.
    received = event.get('received', now)
    timestamp = row.get('E', row.get('T', received))
    quote_time = row.get('C', timestamp) if plain == 'ticker' else (
        row.get('T', timestamp) if plain in ('bookTicker', 'aggTrade') else timestamp)
    # Prevent seconds instead of ms, future timestamps and bools from advancing
    # live watermarks or creating invalid day partitions.
    if any(type(t) is not int or not 1483228800000 <= t <= now+5000 for t in (timestamp, quote_time, received)):
        stream_quality.count(db, symbol, kind, rejected=True)
        return
    # Keep the original 1m partition. Share one new partition across higher intervals
    # instead of creating ten small Parquet files per batch. The raw k.i is retained.
    partition = 'kline_multi' if plain.startswith('kline_') and plain != 'kline_1m' else plain
    if plain == 'aggTrade' and not trade_repair.valid_print(row):
        stream_quality.count(db, symbol, kind, rejected=True)
        queue_event(db, 'websocket', market, symbol, 'aggTrade_invalid', timestamp, received, row)
        return
    inserted = queue_event(db, 'websocket', market, symbol, partition, timestamp, received, row, event_identity(kind, row))
    if inserted and timings is not None:
        if 'E' in row or 'T' in row:
            stream_quality.measure(timings, 'websocket', market, plain, 'receive', received-timestamp)
        stream_quality.measure(timings, 'websocket', market, plain, 'process', now-received)
    if inserted and metrics is not None:
        metrics.arrival(symbol, received, row.get('E', row.get('T')), now)
    if plain == 'aggTrade':
        adjacent = trade_repair.observe(db, symbol, market, row.get('a'), row.get('T'))
        if inserted and metrics is not None:
            metrics.transition(symbol, adjacent)
    if now-min(timestamp, quote_time) >= 30000:
        # Retain the exchange JSON and both timestamps. REST reconciliation
        # owns any missing closes; stale quotes must not drive the live UI.
        if inserted:
            stream_quality.count(db, symbol, kind)
        return
    prefix = 'spot:' if market == 'spot' else ''
    if plain == 'bookTicker':
        stamp = quote_time
        put(db, symbol, prefix+'ticker/bookTicker', stamp, dict(symbol=symbol, bidPrice=row['b'], askPrice=row['a'],
                                                                bidQty=row['B'], askQty=row['A'], time=stamp))
    elif plain == 'depth20':
        save_depth(db, symbol, dict(T=timestamp, bids=row['bids'] if 'bids' in row else row['b'],
                                   asks=row['asks'] if 'asks' in row else row['a'],
                                   lastUpdateId=row.get('u', row.get('lastUpdateId'))), prefix)
        if market == 'futures':
            # A small, persistent ring for the heatmap. Copy the first real 20-level
            # snapshot in each slot; no extra raw events or full-book REST responses.
            bucket = timestamp//HEAT_STEP
            db.execute('''INSERT INTO latest(symbol,name,updated,payload)
                          SELECT symbol,?,updated,payload FROM latest WHERE symbol=? AND name='depth' AND updated=?
                          ON CONFLICT(symbol,name) DO UPDATE SET updated=excluded.updated,payload=excluded.payload
                          WHERE latest.updated<?''',
                       (f'heat20:{bucket % HEAT_SLOTS}', symbol, timestamp, bucket*HEAT_STEP))
    elif plain == 'ticker':
        close = row.get('C', timestamp)
        put(db, symbol, prefix+'ticker', close, dict(symbol=symbol, closeTime=close, lastPrice=row['c'],
            openPrice=row.get('o'), volume=row.get('v'),
            highPrice=row['h'], lowPrice=row['l'], quoteVolume=row['q'], priceChangePercent=row['P']))
    elif plain == 'markPrice':
        put(db, symbol, 'mark', timestamp, dict(symbol=symbol, time=timestamp, markPrice=row['p'],
            indexPrice=row['i'], lastFundingRate=row['r'], nextFundingTime=row['T']))
    elif plain.startswith('kline_'):
        candle = row['k']
        unit = plain.removeprefix('kline_')
        if (unit not in WIDTH or (market == 'spot' and unit != '1m') or candle['i'] != unit
                or candle.get('s', symbol) != symbol or not isinstance(candle['x'], bool)):
            return
        bar = [candle[name] for name in ('t', 'o', 'h', 'l', 'c', 'v', 'T', 'q', 'n', 'V', 'Q')]+['0']
        if frame_start(unit, bar[0]) != bar[0] or bar[6]+1 != bar[0]+WIDTH[unit]:
            return
        frame = 'spot_1m' if market == 'spot' else unit
        if candle['x']:
            # A late final packet must not undo an authoritative REST reconciliation.
            confirmed = db.execute('SELECT updated FROM latest WHERE symbol=? AND name=?',
                                   (symbol, 'confirmed:'+frame)).fetchone()
            if timestamp >= bar[6] and (not confirmed or confirmed[0] <= bar[0]):
                # E is exchange time. A slightly slow host clock shouldn't delay
                # a confirmed close until the scheduled REST run.
                save_bars(db, symbol, frame, [bar], max(now, timestamp), source='websocket', received=received)
        elif bar[0] <= timestamp <= bar[6]:
            validate_bars([bar], WIDTH[unit], bar[6]+1)
            put(db, symbol, kind, timestamp, bar)
    elif plain == 'aggTrade':
        if inserted:
            alerts.trade(db, symbol, market, row, received)
        if not stream_quality.trade(db, symbol, kind, row.get('a'), row['T']):
            return
        put(db, symbol, kind, row['T'], dict(time=row['T'], id=row.get('a'), price=row['p'], quantity=row['q'],
                                             maker=bool(row.get('m')), firstId=row.get('f'), lastId=row.get('l')))
    elif plain == 'forceOrder':
        order = row['o']
        if inserted and market == 'futures':
            alerts.liquidation(db, symbol, row, received)
        put(db, symbol, 'liquidation', timestamp, dict(time=order.get('T', timestamp), side=order.get('S'),
            orderType=order.get('o'), timeInForce=order.get('f'), quantity=order.get('q'), price=order.get('p'),
            averagePrice=order.get('ap'), status=order.get('X'), filledQuantity=order.get('z')))
    # The public quote cache can also be updated by REST. Store socket read
    # time separately from the WS event clock (legacy payloads were scalars).
    put(db, symbol, 'ws:'+kind, timestamp, dict(received=received))


def save_depth(db, symbol, payload, prefix=''):
    put(db, symbol, prefix+'depth', payload['T'], payload)
    summary = {side: round(sum(float(price)*float(size) for price, size in payload[side][:10]), 2)
               for side in ('bids', 'asks')}
    summary.update(bid=payload['bids'][0][0], ask=payload['asks'][0][0], time=payload['T'])
    period = 5000 if symbol in CORE else 15000
    sample(db, symbol, prefix+'depth', payload['T']//period*period, summary)


def consume_batch(db, line, read_at):
    # The caller owns the transaction, including its durable batch acknowledgement.
    now = now_ms()
    payload = json.loads(line)
    timings = {}
    metrics = telemetry.Batch()
    for item in payload.values() if isinstance(payload, dict) else payload:
        try:
            item.setdefault('received', read_at)
            stream_event(db, item, now, timings, metrics)
        except (IndexError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            logging.warning('invalid websocket item: %s', error)
    stream_quality.record(db, timings, now)
    metrics.record(db, now)


def stop_stream(db, process, spool=None):
    # The Go client flushes on SIGTERM. Drain stdout while waiting or its last
    # write can fill the pipe and stall the entire watchlist restart.
    process.terminate()
    # Read through the same buffered reader as the normal batch loop so that a
    # prefetched part of the last line isn't lost when switching to a timed wait.
    watchdog = threading.Timer(8, process.kill)
    watchdog.start()
    inbox = spool or ingress.Spool(db, PULSE)
    try:
        for line in process.stdout:
            inbox.deliver(line, consume_batch, STOP, now_ms())
    finally:
        if not spool:
            inbox.close()
        process.stdout.close()
        if process.stdin:
            process.stdin.close()
        process.wait()
        watchdog.cancel()


def follow_stream(db, process, symbols, spool=None):
    inbox = spool or ingress.Spool(db, PULSE)
    try:
        _follow(db, process, symbols, inbox)
    finally:
        if not spool:
            inbox.close()


def _follow(db, process, symbols, spool):
    # Empty Go batches keep this loop responsive during a complete outage.
    next_check = next_heartbeat = 0
    for line in ingress.batches(process, PULSE, STOP):
        spool.deliver(line, consume_batch, STOP, now_ms())
        if STOP.is_set():
            break
        elapsed = time.monotonic()
        if elapsed < next_check:
            continue
        if spool.pending:
            continue  # Don't block staging on a watch heartbeat during writer contention.
        next_check = elapsed+1
        now = now_ms()
        try:
            wanted = watchlist(db, now)
            changed = set(wanted) != set(symbols)
            if changed or elapsed >= next_heartbeat:
                with db:
                    stream_quality.reconcile(db, wanted, now)
                    quality.windows(db, wanted, now)
                next_heartbeat = elapsed+10
        except sqlite3.OperationalError:
            # Watch bookkeeping is best effort. A short writer lock must not
            # tear down healthy sockets, even on an empty heartbeat.
            logging.warning('stream watch heartbeat delayed; keeping current subscriptions', exc_info=True)
            continue
        if changed:
            process.stdin.write(json.dumps(wanted).encode()+b'\n')
            process.stdin.flush()
            symbols = wanted


def stream():
    db = database()
    db.execute('PRAGMA busy_timeout=350')
    try:
        run_stream(db)
    finally:
        db.close()


def run_stream(db):
    from contextlib import closing
    from storage import DATA
    with archive.exclusive(DATA, 'stream-supervisor'), closing(ingress.Spool(db, PULSE)) as spool:
        _supervise(db, spool)


def _supervise(db, spool):
    while not STOP.is_set():
        try:
            spool.flush(consume_batch)
            now = now_ms()
            symbols = watchlist(db, now)
            with db:
                stream_quality.reconcile(db, symbols, now, restarting=True)
                quality.windows(db, symbols, now)
            if not symbols:
                STOP.wait(2)
                continue
            process = subprocess.Popen([ROOT/'bin/stream', '--watch', *symbols],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            logging.info('stream started: %s', ','.join(symbols))
            try:
                follow_stream(db, process, symbols, spool)
            finally:
                stop_stream(db, process, spool)
                if STOP.is_set():
                    spool.flush(consume_batch)
        except Exception:
            logging.exception('stream failed')
        STOP.wait(2)


def archive_stream():
    db = database()
    interval = max(1, int(os.environ.get('MDH_ARCHIVE_INTERVAL', '5')))
    batch = max(100, int(os.environ.get('MDH_ARCHIVE_BATCH', '10000')))
    failure = None
    try:
        while not STOP.is_set():
            try:
                count = archive.archive_once(db, limit=batch)
                failure = None
                with db:
                    put(db, '', 'archive', now_ms(), dict(**archive_status(db), lastBatchRows=count, error=None))
                if count >= batch:
                    continue
            except Exception as error:
                failure = str(error)
                logging.exception('archive failed')
                try:
                    with db:
                        put(db, '', 'archive', now_ms(), dict(**archive_status(db), lastBatchRows=0, error=failure))
                except sqlite3.OperationalError:
                    logging.exception('archive heartbeat delayed by database lock')
            STOP.wait(interval)
        for _ in range(3):
            if not archive.archive_once(db, limit=batch):
                break
    finally:
        db.close()


def backfill(db, symbol, frame, now, *, reconcile=False):
    unit = frame.removeprefix('spot_')
    width = WIDTH[unit]
    spot = frame.startswith('spot_')
    end = frame_start(frame, now)
    count = 60 if frame == 'spot_5m' else 400
    start = missing_start(db, symbol, frame, end, count)
    if reconcile and not spot:
        # Recheck recent closes and all WS-only bars since the last REST success.
        confirmed = db.execute('SELECT updated FROM latest WHERE symbol=? AND name=?',
                               (symbol, 'confirmed:'+frame)).fetchone()
        start = min(start, end-3*width, confirmed[0] if confirmed else end)
    if start >= end:
        put(db, symbol, 'confirmed:'+frame, end, end)
        if frame in public.INTERVALS:
            cache_indicators(db, symbol, unit, now)
        return
    origin, path = (public.SPOT, '/api/v3/klines') if spot else (public.BASE, '/fapi/v1/klines')
    for _ in range(4):
        until = min(start+498*width, end)
        rows = request(origin, path, symbol=symbol, interval=unit, startTime=start, endTime=until,
                       limit=(until-start)//width+1)
        if len(rows) == 1 and rows[0][0] == until == end and not db.execute(
                'SELECT 1 FROM candles WHERE symbol=? AND frame=? LIMIT 1', (symbol, frame)).fetchone():
            # A newly listed contract can be in its first day/week. No close exists yet.
            return
        if len(rows) < 2 or rows[-1][0] != until or rows[-2][6]+1 != until:
            raise ValueError(f'{frame} waiting for following candle')
        rows = rows[:-1]
        if rows[0][0] != start:
            oldest = db.execute('SELECT min(opened) FROM candles WHERE symbol=? AND frame=?', (symbol, frame)).fetchone()[0]
            if rows[0][0] < start or oldest is not None and oldest < rows[0][0]:
                raise ValueError(f'{frame} gap before first returned bar')
        with db:
            save_bars(db, symbol, frame, rows, now)
            if rows[0][0] != start:
                put(db, symbol, 'first:'+frame, rows[0][0], rows[0][0])
            put(db, symbol, 'confirmed:'+frame, until, until)
        start = until
        if start >= end:
            break
    if start < end:
        raise ValueError('catch-up continues next cycle')
    if frame in public.INTERVALS:
        cache_indicators(db, symbol, unit, now)


def collect_global(db, task, symbols):
    now = now_ms()
    if task == 'clock':
        stamp = request(public.BASE, '/fapi/v1/time')['serverTime']
        put(db, '', task, now, dict(offset=stamp-(now+now_ms())//2))
    elif task in ('exchangeInfo', 'fundingInfo'):
        payload = request(public.BASE, '/fapi/v1/'+task)
        rows = payload['symbols'] if task == 'exchangeInfo' else payload
        indexed = {row['symbol']: row for row in rows}
        if task == 'exchangeInfo':
            put(db, '', 'perpetuals', now, [row['symbol'] for row in rows if row['status'] == 'TRADING'
                and row['contractType'] == 'PERPETUAL' and row['quoteAsset'] == 'USDT'])
        for symbol in symbols:
            put(db, symbol, task, now, [indexed[symbol]] if symbol in indexed else [])
    elif task == 'market':
        contracts = set(get(db, '', 'perpetuals', now, 1800000))
        rows = request(public.BASE, '/fapi/v1/ticker/24hr')
        for ticker in rows:
            if ticker['symbol'] in contracts:
                put(db, ticker['symbol'], task, ticker['closeTime'], ticker)
                sample(db, ticker['symbol'], 'market5m', now//300000*300000,
                       [ticker['lastPrice'], ticker['priceChangePercent'], ticker['quoteVolume']])
    elif task == 'announcements':
        payload = request(public.ANNOUNCEMENTS, '/bapi/composite/v1/public/cms/article/list/query',
                          type=1, pageNo=1, pageSize=10)
        items = [{field: item[field] for field in ('title', 'code', 'releaseDate')}
                 for catalog in payload['data']['catalogs'] for item in catalog['articles']]
        put(db, '', task, now, items)
    elif task == 'series_repair':
        series_quality.repair_one(db, symbols, now, request, public.BASE, sample)
    elif task == 'cleanup_spot':
        series_quality.expire_spot(db, now)
    elif task == 'cleanup':
        # Retire only hot caches. Bound write-lock time when an upgraded database
        # holds months of old spot snapshots. Never touch the queue or archives.
        for name, days in (('depth', 7), ('openInterest', 90), ('market5m', 30)):
            db.execute("""DELETE FROM series WHERE (symbol,name,observed) IN (
                          SELECT symbol,name,observed FROM series WHERE name IN ('depth','openInterest','market5m')
                          AND name=? AND observed<? ORDER BY observed LIMIT 4096)""", (name, now-days*DAY))
        db.execute('DELETE FROM watch WHERE until_ms<=?', (now,))
        telemetry.expire(db, now)


def collect_symbol(db, symbol, task):
    now = now_ms()
    if task.removeprefix('spot_') in WIDTH:
        backfill(db, symbol, task, now, reconcile=True)
    elif task in DERIVATIVES:
        previous = db.execute('SELECT max(observed) FROM series WHERE symbol=? AND name=?', (symbol, task)).fetchone()[0]
        width = WIDTH['5m']
        boundary = now//width*width
        shift = width if task == 'takerlongshortRatio' else 0
        expected = boundary-shift
        start = max(expected-300*width, (previous or 0)-width)
        rows = series_quality.fetch(request, public.BASE, symbol, task, start, expected)
        for row in rows:
            sample(db, symbol, task, row['timestamp'], row)
        series_quality.detect(db, symbol, task, expected, now)
        if (not rows or rows[-1]['timestamp'] < expected) and (previous is None or previous < expected):
            db.commit()
            raise PublicationPending()
    elif task == 'fundingRate':
        # Reconcile the full history daily; other polls overlap one day for
        # corrections, extending back to the last settlement after an outage.
        checked = db.execute("SELECT updated FROM latest WHERE symbol=? AND name='checked:fundingRate'", (symbol,)).fetchone()
        previous = db.execute("SELECT max(observed) FROM series WHERE symbol=? AND name='fundingRate'", (symbol,)).fetchone()[0]
        start = now-31*DAY
        if checked and 0 <= now-checked[0] < DAY and previous:
            start = max(start, previous-DAY)
        rows = request(public.BASE, '/fapi/v1/fundingRate', symbol=symbol, startTime=start, limit=1000)
        if not isinstance(rows, list) or not rows or any(
                not isinstance(row, dict) or row.get('symbol') != symbol or type(row.get('fundingTime')) is not int
                or not 0 < row['fundingTime'] <= now+5000 or not series_quality.valid_value(row.get('fundingRate'), signed=True)
                for row in rows):
            raise ValueError('invalid funding response')
        info = get(db, symbol, 'fundingInfo', now, 1800000)
        hours = int(info[0]['fundingIntervalHours']) if info else 8
        if now-rows[-1]['fundingTime'] >= hours*60*MINUTE:
            raise ValueError('waiting for funding settlement')
        for row in rows:
            sample(db, symbol, task, row['fundingTime'], row)
        if start == now-31*DAY:
            put(db, symbol, 'checked:fundingRate', now, now)
    elif task == 'spotInfo':
        payload = request(public.SPOT, '/api/v3/exchangeInfo', symbol=symbol)['symbols'][0]
        put(db, symbol, task, now, {key: payload[key] for key in ('symbol', 'status', 'baseAsset', 'quoteAsset')})
    elif task == 'openInterest':
        row = request(public.BASE, '/fapi/v1/openInterest', symbol=symbol)
        put(db, symbol, task, row['time'], row)
        sample(db, symbol, task, row['time'], row)
    else:
        try:
            get(db, symbol, task, now, 6000)
            return
        except ValueError:
            pass
        name, timestamp = {'ticker': ('ticker/24hr', 'closeTime'), 'mark': ('premiumIndex', 'time'),
                           'depth': ('depth', 'T'), 'ticker/bookTicker': ('ticker/bookTicker', 'time')}[task]
        row = request(public.BASE, '/fapi/v1/'+name, symbol=symbol)
        received = now_ms()
        if task == 'depth':
            save_depth(db, symbol, row)
        else:
            put(db, symbol, task, row[timestamp], row)
        put(db, symbol, 'rest:'+task, row[timestamp], dict(received=received))


def execute(symbol, task, symbols):
    db = database()
    try:
        with db:
            if symbol:
                collect_symbol(db, symbol, task)
            else:
                collect_global(db, task, symbols)
    finally:
        db.close()


def jobs(symbols, now, disk_level=0):
    for task, seconds in [('clock', 30), ('exchangeInfo', 600), ('fundingInfo', 300), ('market', 300),
                          ('announcements', 300), ('cleanup', 300), ('cleanup_spot', 300), ('series_repair', 15)]:
        if task == 'series_repair':
            if disk_level >= 2:
                continue
            if disk_level:
                seconds *= 4
        yield '', task, now+seconds*1000
    for symbol in symbols:
        yield symbol, 'openInterest', now+(7000 if symbol in CORE else 8000)
        for task in ('ticker', 'mark', 'depth', 'ticker/bookTicker'):
            yield symbol, task, now+(10000 if symbol in CORE else 12000)
        for frame in (*WIDTH, 'spot_5m', 'spot_1m'):
            width = WIDTH[frame.removeprefix('spot_')]
            # Long intervals also get checked during the open candle, not once a week.
            yield symbol, frame, min(frame_start(frame, now)+width+4000, now+15*MINUTE)
        for task in DERIVATIVES:
            yield symbol, task, (now//(5*MINUTE)+1)*5*MINUTE+35000
        yield symbol, 'fundingRate', (now//(60*MINUTE)+1)*60*MINUTE+3000
        yield symbol, 'spotInfo', now+3600000


def serve():
    db = database(initialize=True)
    stream_thread = threading.Thread(target=stream, daemon=True)
    archive_thread = threading.Thread(target=archive_stream, daemon=True)
    compact_thread = threading.Thread(target=compaction.run, args=(STOP,), daemon=True)
    stream_thread.start()
    archive_thread.start()
    compact_thread.start()
    threading.Thread(target=operations.run, args=(STOP,), daemon=True, name='integrity').start()
    threading.Thread(target=scrub.run, args=(STOP,), daemon=True, name='archive-scrub').start()
    threading.Thread(target=quality.run, args=(STOP, request), daemon=True, name='quality').start()
    threading.Thread(target=quality.run, args=(STOP, request, True), daemon=True, name='recent-trades').start()
    threading.Thread(target=gap_jobs.run, args=(STOP, request), daemon=True, name='gap-repair').start()
    threading.Thread(target=warehouse.run, args=(STOP,), daemon=True, name='warehouse').start()
    threading.Thread(target=daily.run, args=(STOP,), daemon=True, name='daily').start()
    maintenance_thread = threading.Thread(target=maintenance.run, args=(STOP,), daemon=True, name='backup')
    maintenance_thread.start()
    threading.Thread(target=alerts.run, args=(STOP,), daemon=True, name='alerts').start()
    next_run, active, failures, waiting = {}, {}, {}, set()
    previous = ()
    with ThreadPoolExecutor(max_workers=6) as workers:
        while not STOP.is_set():
            now = now_ms()
            if not stream_thread.is_alive():
                raise RuntimeError('websocket supervisor exited')
            if not archive_thread.is_alive():
                raise RuntimeError('archive supervisor exited')
            if not compact_thread.is_alive():
                logging.error('restarting archive compaction worker')
                compact_thread = threading.Thread(target=compaction.run, args=(STOP,), daemon=True)
                compact_thread.start()
            symbols = watchlist(db, now)
            if set(symbols) != set(previous):
                for task in ('exchangeInfo', 'fundingInfo'):
                    next_run.pop(('', task), None)
                previous = symbols
            for key, future in list(active.items()):
                if future.done():
                    del active[key]
                    error = future.exception()
                    waiting.discard(key)
                    if isinstance(error, PublicationPending):
                        failures.pop(key, None)
                        waiting.add(key)
                        next_run[key] = now+30000
                    elif error:
                        failures[key] = failures.get(key, 0)+1
                        delay = min(300, 2**min(9, failures[key]))
                        if isinstance(error, urllib.error.HTTPError) and error.code == 400:
                            delay = 900
                        next_run[key] = now+delay*1000
                        logging.warning('%s %s: %s (retry %ds)', *key, error, delay)
                    else:
                        failures.pop(key, None)
            disk_level = pressure.level(DATA)
            for symbol, task, due in jobs(symbols, now, disk_level):
                key = symbol, task
                if key not in active and now >= next_run.get(key, 0) and time.monotonic() >= BACKOFF:
                    next_run[key] = due
                    active[key] = workers.submit(execute, symbol, task, symbols)
            try:
                with db:
                    put(db, '', 'collector', now, dict(symbols=symbols, diskLevel=disk_level,
                        failed=[':'.join(key) for key in failures if not key[0] or key[0] in symbols],
                        waiting=[':'.join(key) for key in sorted(waiting) if key[0] in symbols],
                        ingest=PULSE.snapshot(now, bool(symbols)),
                        queued=len(active), restBackoff=max(0, int(BACKOFF-time.monotonic()))))
            except sqlite3.OperationalError:
                # A transient write lock is exactly when we must not abandon the spool.
                logging.exception('cannot update collector heartbeat')
            STOP.wait(1)
    maintenance_thread.join(timeout=2)
    stream_thread.join(timeout=8)
    compact_thread.join(timeout=5)
    archive_thread.join(timeout=5)


if __name__ == '__main__':
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    serve()
