"""MarketDataHub dashboard, read APIs, and permanent watchlist management."""

import argparse
import gzip
import json
import math
import mimetypes
import os
import re
import select
import socket
import sqlite3
import threading
import time
from contextlib import closing
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import admin
import ai_access
import ai_archive
import ai_market
import ai_reports
import alerts
import archive_metrics
import capacity
import daily
import factors
import gap_jobs
import history
import insights
import experiments
import lab
import lens
import market_timeline
import operations
import portfolio
import quality
import maintenance
import replay
import research
import releases
import tape
import workstation
import warehouse
from storage import (MAX_WATCH, WIDTH, add_watch, archive_status, configured_watchlist,
                     database, frame_start, remove_watch, watchlist)
from scorecard import accuracy, counts, plan_stats, read_ledger, settled


ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = ROOT/'data'
DEFAULT_STATIC = ROOT/'web'
SYMBOL = re.compile(r'[A-Z0-9]{1,32}USDT')
FRAMES = (*WIDTH, 'spot_1m', 'spot_5m')
CHARTS = ROOT/'node_modules/lightweight-charts'
STATIC = {'index.html', 'styles.css', 'icons.js', 'app.js', 'chart.js', 'updates.js', 'mark.svg',
          'ai.js', 'ai.css',
          'desk.css', 'desk.js', 'tape.css', 'tape.js', 'panels.js',
          'terminal.css', 'research.js', 'technicals.css', 'technicals.js', 'history.css',
          'history.js', 'monitor.js', 'monitor.css', 'integrity.js', 'workstation.js', 'workstation.css',
          'alerts.js', 'alerts.css', 'replay.js', 'replay.css', 'lab.js', 'lab.css', 'performance.css',
          'quality.js', 'quality.css', 'maintenance.js', 'maintenance.css', 'updates.css',
          'studio.js', 'studio.css', 'daily.js', 'daily.css', 'portfolio.js', 'portfolio.css', 'workspace.css',
          'gap-jobs.js', 'gap-jobs.css', 'diagnostics.js', 'diagnostics.css', 'warehouse.js', 'warehouse.css'}
LOGIN_FILES = {'/login': 'login.html', '/login.css': 'login.css', '/login.js': 'login.js'}
AI_READ = {*ai_market.VIEWS, 'manifest', 'part', 'reports', 'evaluation'}
HOST = re.compile(r'([a-z0-9.-]{1,253}|\[::1\])(?::[0-9]{1,5})?')
UPDATE_SOCKET = '/run/mdh-updater/control.sock'
UPDATE_TOKEN = Path('/run/mdh-updater/web.token')


def update_token():
    try:
        token = UPDATE_TOKEN.read_text(encoding='ascii').strip()
        if re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
            return token
    except (OSError, UnicodeError):
        pass  # A normal deployment without the optional host updater.


def updater_request(**request):
    """The optional host service owns all Docker privileges and authenticates commands."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(UPDATE_SOCKET)
        connection.sendall(json.dumps(request).encode()+b'\n')
        with connection.makefile('rb') as stream:
            response = json.loads(stream.readline(8192))
    return response['code'], response['body']


def version_info(check=None, data=None):
    current = releases.current()
    result = dict(current=current, enabled=False, history=[], operation=None, admin=True, oneClick=False)
    if check in ('1', 'force'):
        result.update(releases.check(current['revision'], force=check == 'force',
                                     display_path=data/'release-display.json' if data else None))
        result['serverTime'] = now_ms()
    if current['revision']:
        try:
            code, info = updater_request(action='status')
            if code == 200:
                enabled = info['enabled'] is True
                result.update(enabled=enabled, history=info['history'], operation=info['operation'],
                              oneClick=enabled and bool(update_token()))
        except (OSError, ValueError, TypeError, KeyError):
            pass  # No socket is the normal, read-only deployment.
    return result


def now_ms():
    return time.time_ns()//1_000_000


def read_json(path, default=None):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError, TypeError):
        return default


def newest(folder, pattern):
    return max(folder.glob(pattern), default=None)


def open_database(data):
    path = data/'market.sqlite3'
    if not path.is_file():
        return None
    connection = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)
    connection.execute('pragma query_only=ON')
    connection.execute('pragma busy_timeout=2000')
    connection.execute('BEGIN')
    return connection


def update_watch(data, symbol, remove=False, now=None):
    path = Path(data)/'market.sqlite3'
    if not path.is_file():
        raise FileNotFoundError(path)
    db = database(path)
    try:
        if not remove:
            row = db.execute("SELECT payload FROM latest WHERE symbol='' AND name='perpetuals'").fetchone()
            available = json.loads(row[0]) if row else None
            if available is not None and symbol not in available:
                raise ValueError('该合约不是正在交易的 USDT 永续合约')
        with db:
            changed = remove_watch(db, symbol) if remove else add_watch(db, symbol, now)
        return dict(changed=changed, symbols=configured_watchlist(db), limit=MAX_WATCH)
    finally:
        db.close()


def latest_row(db, symbol, name):
    if db is None:
        return None, None
    row = db.execute('SELECT updated,payload FROM latest WHERE symbol=? AND name=?',
                     (symbol, name)).fetchone()
    if row is None:
        return None, None
    try:
        return row[0], json.loads(row[1])
    except (ValueError, TypeError):
        return row[0], None


def age_seconds(timestamp, now):
    return None if not timestamp else round(max(0, now-timestamp)/1000, 1)


def service_status(payload, timestamp, now, ttl):
    age = age_seconds(timestamp, now)
    if not isinstance(payload, dict) or age is None:
        return {'status': 'unavailable', 'ageSec': None}
    state = 'degraded' if payload.get('failed') or payload.get('restBackoff') else 'healthy'
    flow = payload.get('ingest') or {}
    if flow.get('stalled') or flow.get('blocked'):
        state = 'degraded'
    if not -5000 <= now-timestamp <= ttl*1000:
        state = 'stale'
    return {**payload, 'status': state, 'ageSec': age}


def scorecard(folder, now):
    summary = read_json(folder/'summary.json')
    if isinstance(summary, dict):
        warning = '有核验记录异常，请检查服务。' if summary.get('recordErrors') else summary.get('warning')
        return dict(primary=summary.get('stats', {}), auxiliary=summary.get('auxiliary', {}),
                    plans=summary.get('plans', {}), warning=warning, source='summary')
    try:
        rows, trials = read_ledger(folder, now)
        auxiliary = {key: counts([row for row in rows[key] if row['status'] == 'VERIFIED'])
                     for key in ('15m', '4h')}
        return dict(primary=accuracy(rows['1h']), auxiliary=auxiliary, plans=plan_stats(trials), source='ledger')
    except (ValueError, TypeError, OSError, KeyError, AttributeError):
        return dict(primary={}, auxiliary={}, plans={}, warning='台账记录异常，累计成绩暂不可用。', source=None)


def accuracy_brief(stats):
    all_rows = stats.get('all', {}) if isinstance(stats, dict) else {}
    return {
        'issued': stats.get('issued', 0) if isinstance(stats, dict) else 0,
        'pending': stats.get('pending', 0) if isinstance(stats, dict) else 0,
        'unverified': stats.get('unverified', 0) if isinstance(stats, dict) else 0,
        'total': all_rows.get('total', 0),
        'correct': all_rows.get('correct', 0),
        'wrong': all_rows.get('wrong', 0),
        'accuracyPct': all_rows.get('accuracyPct'),
    }


def prediction_result(folder, prediction, now):
    stamp = f"{prediction['snapshotMs']:015d}"
    results = {}
    for unit in ('15m', '1h', '4h'):
        if prediction['horizons'].get(unit, {}).get('dueMs', now+1) > now:
            continue
        try:
            result = settled(folder/'reports'/f'{stamp}.{unit}.json', prediction, unit, None, None)
            if result and 'error' not in result:
                results[unit] = result
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return results


def archived_snapshot(folder):
    path = newest(folder, '*Z.json')
    payload = read_json(path) if path else None
    return payload if isinstance(payload, dict) else {}


def tick_size(db, symbol, snapshot):
    info = latest_row(db, symbol, 'exchangeInfo')[1] if db else snapshot.get('exchangeInfo')
    if not isinstance(info, list):
        return None
    for contract in info:
        if not isinstance(contract, dict) or contract.get('symbol', symbol) != symbol:
            continue
        for rule in contract.get('filters') or []:
            if isinstance(rule, dict) and rule.get('filterType') == 'PRICE_FILTER':
                tick = str(rule.get('tickSize', ''))
                if re.fullmatch(r'\d+(?:\.\d+)?', tick) and 0 < float(tick) < math.inf:
                    return tick
    return None


def market_quote(db, symbol, snapshot, now):
    if db is None:
        ticker = snapshot.get(symbol+'_24h', {})
        updated = ticker.get('closeTime') or snapshot.get('time', {}).get('serverTime')
        mark = snapshot.get(symbol+'_mark', {})
        interest = snapshot.get('openInterest', {})
    else:
        updated, ticker = latest_row(db, symbol, 'ticker')
        mark_time, mark = latest_row(db, symbol, 'mark')
        oi_time, interest = latest_row(db, symbol, 'openInterest')
        if not mark_time or not -5000 <= now-mark_time <= 20000:
            mark = None
        if not oi_time or not -5000 <= now-oi_time <= 20000:
            interest = None
    ticker, mark, interest = ticker or {}, mark or {}, interest or {}
    return dict(updated=updated, ageSec=age_seconds(updated, now),
                fresh=bool(db and updated and -5000 <= now-updated <= 20000),
                source='database' if db else 'snapshot', lastPrice=ticker.get('lastPrice'),
                tickSize=tick_size(db, symbol, snapshot),
                indexPrice=mark.get('indexPrice'), nextFundingTime=mark.get('nextFundingTime'),
                openPrice=ticker.get('openPrice'), volume=ticker.get('volume'),
                markPrice=mark.get('markPrice'), fundingRate=mark.get('lastFundingRate'),
                openInterest=interest.get('openInterest'), changePct=ticker.get('priceChangePercent'),
                highPrice=ticker.get('highPrice'), lowPrice=ticker.get('lowPrice'), quoteVolume=ticker.get('quoteVolume'))


def orderbook(db, symbol, snapshot, now):
    if db is None:
        payload = snapshot.get('depth')
    else:
        updated, payload = latest_row(db, symbol, 'depth')
        if not updated or not -5000 <= now-updated <= 20000:
            return None
    if not isinstance(payload, dict):
        return None
    try:
        result = {side: [[float(price), float(size)] for price, size in payload[side][:10]]
                  for side in ('bids', 'asks')}
        if any(not 0 < value < math.inf for rows in result.values() for row in rows for value in row):
            return None
        if result['bids'][0][0] < result['asks'][0][0]:
            return result
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def archived_bars(snapshot, symbol, frame):
    rows = snapshot.get('spot5m' if frame == 'spot_5m' else symbol+'_'+frame)
    cutoff = snapshot.get('time', {}).get('serverTime', 0)
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, list) and len(row) >= 7 and row[6] < cutoff]


def recent_bars(db, snapshot, symbol, frame, limit, now):
    if db is None:
        return archived_bars(snapshot, symbol, frame)[-limit:]
    rows = db.execute('''SELECT payload FROM candles WHERE symbol=? AND frame=? AND opened<?
                         ORDER BY opened DESC LIMIT ?''', (symbol, frame, frame_start(frame, now), limit))
    return [json.loads(row[0]) for row in rows][::-1]


def coverage(db, symbol, snapshot):
    if db is None:
        return {frame: dict(count=len(bars), latestOpenMs=bars[-1][0]) for frame in FRAMES
                if (bars := archived_bars(snapshot, symbol, frame))}
    rows = db.execute('''SELECT frame,count(*),max(opened) FROM candles
                         WHERE symbol=? GROUP BY frame ORDER BY frame''', (symbol,))
    return {frame: {'count': count, 'latestOpenMs': opened} for frame, count, opened in rows}


def market_info(data, db, symbol, now, include_coverage=False, detail=False):
    folder = data/'klines'/symbol
    snapshot = archived_snapshot(folder) if db is None else {}
    quote = market_quote(db, symbol, snapshot, now)
    files = list((folder/'predictions').glob('*.json'))
    result = dict(symbol=symbol, quote=quote, predictionCount=len(files))
    if include_coverage:
        result['coverage'] = coverage(db, symbol, snapshot)
    if not detail:
        bars = recent_bars(db, snapshot, symbol, '5m', 36, now)
        result['trend'] = [float(row[4]) for row in bars]
        if bars and bars[-1][6]+1 == frame_start('5m', now if db else snapshot.get('time', {}).get('serverTime', 0)):
            flow = research._trade_flow(bars[-1])
            if flow:
                result.update(net5m=flow['net'], netAt=bars[-1][6]+1)
        return result
    card = scorecard(folder, now)
    forecasts = []
    for path in sorted(files, reverse=True):
        record = read_json(path)
        if (not isinstance(record, dict) or record.get('symbol') != symbol or not path.stem.isdigit()
                or int(path.stem) != record.get('snapshotMs') or record['snapshotMs'] > now
                or not isinstance(record.get('horizons'), dict) or '1h' not in record['horizons']):
            continue
        forecasts.append(dict(record, results=prediction_result(folder, record, now)))
        if len(forecasts) == 10:
            break
    latest = forecasts[0] if forecasts else None
    result.update(latestPrediction=latest, latestResults=latest['results'] if latest else {},
                  scorecard=card, accuracy=accuracy_brief(card['primary']), recentPredictions=forecasts,
                  depth=orderbook(db, symbol, snapshot, now))
    if latest is None:
        result['performance'] = []
        for frame in ('5m', '15m', '1h', '4h', '1d'):
            bars = recent_bars(db, snapshot, symbol, frame, 32, now)
            if bars and float(bars[-1][1]) > 0:
                last = bars[-1]
                result['performance'].append(dict(frame=frame, closedAt=last[6]+1,
                    changePct=100*(float(last[4])/float(last[1])-1), trend=[float(row[4]) for row in bars]))
    return result


def discover_symbols(data, db, now):
    symbols = []
    if db is not None:
        active = watchlist(db, now)
        symbols.extend(symbol for symbol in active if SYMBOL.fullmatch(symbol) and db.execute(
            "SELECT 1 FROM latest WHERE symbol=? AND name='ticker'", (symbol,)).fetchone())
    root = data/'klines'
    if root.is_dir():
        symbols.extend(sorted(path.name for path in root.iterdir() if not path.is_symlink() and path.is_dir()
                              and SYMBOL.fullmatch(path.name)))
    return list(dict.fromkeys(symbols))


def overview(data=DEFAULT_DATA, now=None, include_coverage=False):
    data, now = Path(data), now or now_ms()
    db = open_database(data)
    try:
        collector_time, collector = latest_row(db, '', 'collector')
        verification = read_json(data/'verification.json', {})
        verifier_time = verification.get('time') if isinstance(verification, dict) else None
        services = {
            'collector': service_status(collector, collector_time, now, 30),
            'verifier': service_status(verification, verifier_time, now, 90),
        }
        symbols = [market_info(data, db, symbol, now, include_coverage) for symbol in discover_symbols(data, db, now)]
        database_path = data/'market.sqlite3'
        archive = archive_status(db) if db is not None else dict(pendingRows=0, parts=0, archivedRows=0, sizeBytes=0)
        archive_time, archive_heartbeat = latest_row(db, '', 'archive')
        if isinstance(archive_heartbeat, dict):
            archive.update(lastBatchRows=archive_heartbeat.get('lastBatchRows', 0),
                           error=archive_heartbeat.get('error'), ageSec=age_seconds(archive_time, now))
        if db is not None:
            _, archive['compaction'] = latest_row(db, '', 'compaction')
            if include_coverage:
                archive['storage'] = archive_metrics.details(db, data, now)
        configured = configured_watchlist(db) if db is not None else []
        return {
            'generatedAt': now,
            'mode': ('live' if services['collector']['status'] in ('healthy', 'degraded') else 'delayed') if db else 'offline',
            'database': {'available': db is not None,
                         'sizeMiB': round(database_path.stat().st_size/1048576, 2) if database_path.exists() else 0},
            'archive': archive,
            'integrity': operations.summary(db, data, now, archive, include_coverage,
                                            services['collector'].get('ingest')),
            'latestAlert': alerts.latest(db),
            'quality': insights.quality(db, now) if include_coverage else [],
            'watchlist': {'symbols': configured, 'limit': MAX_WATCH},
            'services': services,
            'symbols': symbols,
        }
    finally:
        if db is not None:
            db.close()


def symbol_detail(symbol, data=DEFAULT_DATA, now=None):
    if not SYMBOL.fullmatch(symbol):
        raise ValueError('invalid symbol')
    data, now = Path(data), now or now_ms()
    db = open_database(data)
    try:
        if symbol not in discover_symbols(data, db, now):
            raise FileNotFoundError(symbol)
        return {'generatedAt': now, **market_info(data, db, symbol, now, detail=True)}
    finally:
        if db is not None:
            db.close()


def candle_fields(row):
    return dict(openMs=row[0], open=row[1], high=row[2], low=row[3], close=row[4], volume=row[5], closeMs=row[6],
                quoteVolume=row[7] if len(row)>7 else None)


def market_time(db, now):
    clock_time, clock = latest_row(db, '', 'clock')
    if clock_time and -5000 <= now-clock_time <= 120000 and isinstance(clock, dict):
        offset = clock.get('offset')
        if type(offset) is int and abs(offset) <= 3000:
            return now+offset
    return now


def chart_data(db, snapshot, symbol, frame, limit, now, *, cutoff=None):
    now = market_time(db, now) if cutoff is None else cutoff
    rows = recent_bars(db, snapshot, symbol, frame, limit, now)
    candles = [candle_fields(row) for row in rows if isinstance(row, list) and len(row) >= 7]
    boundary = frame_start(frame, now)
    width = WIDTH[frame.removeprefix('spot_')]
    gap = any(b['openMs']-a['openMs'] != width for a, b in zip(candles, candles[1:]))
    if db and candles and candles[-1]['closeMs']+1 != boundary:
        gap = True
    # Never infer a close when an in-progress row expires. Only the collector can
    # promote an exchange-confirmed close into the separate historical series.
    live = tick = None
    delayed = False
    if frame in WIDTH and cutoff is None:
        tick = tick_size(db, symbol, snapshot)
        updated, row = latest_row(db, symbol, 'kline_'+frame)
        if updated and isinstance(row, list) and len(row) >= 7:
            delayed = not -5000 <= now-updated < 15000
            if not delayed and row[0] == boundary and row[6] == boundary+width-1:
                live = dict(candle_fields(row), updated=updated)
    return dict(symbol=symbol, frame=frame, source='database' if db else 'snapshot', candles=candles,
                serverTime=now, live=live, tickSize=tick, gap=gap, delayed=delayed)


def candle_rows(symbol, frame='5m', limit=120, data=DEFAULT_DATA, *, at=None):
    if not SYMBOL.fullmatch(symbol) or frame not in FRAMES:
        raise ValueError('invalid candle request')
    limit = max(10, min(400, int(limit)))
    data = Path(data)
    db = open_database(data)
    try:
        now = now_ms()
        if at is not None and (not re.fullmatch(r'[1-9][0-9]{12}', at) or int(at)>market_time(db, now)
                               or db is None or frame not in WIDTH or frame_start(frame, int(at))!=int(at)):
            raise ValueError('invalid close boundary')
        if symbol not in discover_symbols(data, db, now):
            raise FileNotFoundError(symbol)
        snapshot = archived_snapshot(data/'klines'/symbol) if db is None else {}
        if at is None:
            return chart_data(db, snapshot, symbol, frame, limit, now)
        result = chart_data(db, snapshot, symbol, frame, limit, now, cutoff=int(at))
        result['cutoff'] = int(at)
        return result
    finally:
        if db is not None:
            db.close()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = 'MarketDataHub/2.0'
    timeout = 15

    def log_message(self, *args):
        pass  # Never log request lines, cookies or user-supplied credentials.

    @property
    def data_dir(self):
        return self.server.data_dir

    @property
    def static_dir(self):
        return self.server.static_dir

    def end_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'")
        super().end_headers()

    def send_bytes(self, body, content_type, status=HTTPStatus.OK, *, cookie=None, filename=None):
        self.send_response(status)
        if (status == HTTPStatus.OK and not filename and urlparse(self.path).path in
                ('/api/quality','/api/portfolio','/api/factors','/api/daily','/api/warehouse','/api/lab','/api/lens')
                and self.command in ('GET','HEAD') and len(body) > 8192):
            self.send_header('Vary', 'Accept-Encoding')
            if 'gzip' in (s.strip().lower() for s in self.headers.get('Accept-Encoding','').split(',')):
                body = gzip.compress(body,compresslevel=1,mtime=0)
                self.send_header('Content-Encoding','gzip')
        if status != HTTPStatus.NO_CONTENT:
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            self.send_header('Retry-After', '60')
        if filename:
            fallback = filename if filename.isascii() else 'market-'+filename.split('-', 1)[1]
            self.send_header('Content-Disposition', f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename)}')
        if cookie is not None:
            flags = 'HttpOnly; SameSite=Lax' + ('' if self.local else '; Secure')
            self.send_header('Set-Cookie', f'{self.cookie_name}={cookie}; Path=/; '
                             f'Max-Age={admin.LIFETIME if cookie else 0}; {flags}')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD' and body:
            self.wfile.write(body)

    def send_json(self, payload, status=HTTPStatus.OK, *, cookie=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        self.send_bytes(body, 'application/json; charset=utf-8', status, cookie=cookie)

    def send_error_json(self, status, message):
        self.send_json({'error': message}, status)

    def payload(self, limit=4096):
        length = int(self.headers.get('Content-Length', '0'))
        if (self.headers.get_content_type() != 'application/json' or not 0 < length <= limit
                or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1):
            raise ValueError
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload

    def login(self):
        data = self.payload()
        if (set(data) not in ({'username', 'password'}, {'username', 'password', 'newPassword'})
                or not all(isinstance(value, str) and len(value) <= 128 for value in data.values())):
            raise ValueError
        status, session = self.server.sessions.login(data['username'], data['password'],
                                                     data.get('newPassword'), host=self.host)
        self.send_json({'ok': status == 200}, status, cookie=session)

    def serve_login(self, path):
        file = self.static_dir/LOGIN_FILES[path]
        content = file.read_bytes()
        if path == '/login':
            credentials = self.server.sessions.credentials()
            if not credentials:
                content = content.replace(b'<body>', b'<body data-unconfigured>', 1)
            elif credentials[2]:
                content = content.replace(b'<body>', b'<body data-initial>', 1)
        self.send_bytes(content, mimetypes.guess_type(file.name)[0]+'; charset=utf-8')

    def session(self):
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', '')).get(self.cookie_name)
            return cookie.value if cookie else None
        except CookieError:
            return None

    def dispatch(self, request):
        # Every route, including future APIs, requires a session unless listed here.
        read = self.command in ('GET', 'HEAD')
        path = request.path
        if read and path == '/healthz':
            return self.send_json({'status': 'ok', 'time': now_ms()})
        self.host = self.headers.get('Host', '').lower()
        host = HOST.fullmatch(self.host)
        if (not host or len(self.headers.get_all('Host', [])) != 1
                or self.server.admin_host and self.host != self.server.admin_host):
            return self.send_error_json(HTTPStatus.FORBIDDEN, '无效的访问地址。')
        self.local = host[1] in ('localhost', '127.0.0.1', '[::1]')
        self.cookie_name = 'mdh-admin' if self.local else admin.COOKIE
        if read and path in LOGIN_FILES:
            return self.serve_login(path)
        # A reverse proxy may forward its own Basic header. It never grants
        # dashboard access here: the regular cookie and origin checks still apply.
        auth = self.headers.get_all('Authorization', [])
        if auth and (len(auth) != 1 or not auth[0].lower().startswith('basic ')):
            if (len(auth) != 1 or 'Cookie' in self.headers
                    or 'Origin' in self.headers or 'Sec-Fetch-Site' in self.headers
                    or not self.server.analyst.valid(self.host, auth[0])):
                return self.send_error_json(HTTPStatus.UNAUTHORIZED, '研究凭据无效，或客户端混用了浏览器身份。')
            return self.ai_route(request, analyst=True)
        if not read:
            origin = self.headers.get('Origin')
            if ((origin != 'https://'+self.host and not (self.local and origin == 'http://'+self.host))
                    or self.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
                return self.send_error_json(HTTPStatus.FORBIDDEN, '请通过同源 HTTPS 或本机地址操作。')
        if self.command == 'POST' and path == '/login':
            return self.login()
        logout = self.command == 'POST' and path == '/logout'
        if not self.server.sessions.valid(self.session(), logout=logout, host=self.host):
            if read and path in ('/', '/index.html'):
                self.send_response(HTTPStatus.FOUND)
                self.send_header('Location', '/login')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            return self.send_error_json(HTTPStatus.UNAUTHORIZED, '请登录管理员账号。')
        if logout:
            return self.send_json({'ok': True}, cookie='')
        if path.startswith('/api/ai/'):
            return self.ai_route(request, analyst=False)
        if read:
            return self.read_route(request)
        if self.command == 'POST':
            return self.post_route(request)
        return self.delete_route(request)

    def do_GET(self):
        try:
            return self.dispatch(urlparse(self.path))
        except (ValueError, TypeError, RecursionError):
            self.send_error_json(HTTPStatus.BAD_REQUEST, '请求格式不正确。')
        except OSError:
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '服务暂不可用。')

    do_HEAD = do_POST = do_DELETE = do_GET

    def ai_route(self, request, *, analyst):
        view = request.path.removeprefix('/api/ai/')
        post = self.command == 'POST'
        allowed = ({'reports'} if post else AI_READ) if analyst else (
            {'access'} if post else {'access', 'reports', 'evaluation'})
        if (not request.path.startswith('/api/ai/') or view not in allowed
                or self.command not in ('GET', 'POST')):
            return self.send_error_json(HTTPStatus.FORBIDDEN, '当前身份无此操作权限。')
        if (request.fragment or request.params or request.netloc or len(request.query)>2048
                or (post or view == 'access') and request.query):
            raise ValueError
        params = parse_qs(request.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12) if request.query else {}
        if any(len(v) != 1 or not 0 < len(v[0]) <= (512 if k == 'symbols' else 64) for k,v in params.items()):
            raise ValueError
        args = {k:v[0] for k,v in params.items()}
        body = self.payload(32768 if view == 'reports' else 256) if post else None
        if view == 'access':
            return self.send_json(self.server.analyst.manage(self.host, now_ms(), body))
        slots = self.server.analytics
        if view in ('part', 'manifest'):
            slots = self.server.exports
        elif view in ('backtest', 'features'):
            slots = self.server.simulations
        if not slots.acquire(blocking=False):
            return self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '研究查询繁忙，请稍后重试。')
        try:
            now = now_ms()
            if post:
                path = self.data_dir/'market.sqlite3'
                if not path.is_file():
                    raise OSError
                with closing(database(path)) as db:
                    result = ai_reports.publish(db, self.server.drafts, body, now)
            else:
                db = open_database(self.data_dir)
                try:
                    if view in ('reports', 'evaluation'):
                        result = ai_reports.read(db, view, args, market_time(db, now))
                    elif view in ('manifest', 'part'):
                        result = ai_archive.query(db, self.data_dir, view, args, now)
                    else:
                        result = ai_market.query(db, self.data_dir, view, args, now)
                        if view in ('snapshot', 'backtest'):
                            result[view+'Id'] = self.server.drafts.issue(view, result, now)
                finally:
                    if db is not None:
                        db.close()
            if view == 'part':
                return self.send_bytes(result, 'application/octet-stream')
            return self.send_json(result)
        except FileNotFoundError:
            self.send_error_json(HTTPStatus.NOT_FOUND, '报告或分片不存在，请刷新后重试。')
        except ValueError as exc:
            message = str(exc) if str(exc).endswith('。') else '研究参数或数据无效。'
            self.send_error_json(HTTPStatus.BAD_REQUEST, message)
        except (sqlite3.Error, OSError):
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '研究数据尚未就绪，请稍后重试。')
        finally:
            slots.release()

    def read_route(self, request):
        try:
            if request.path == '/api/session':
                return self.send_bytes(b'', '', HTTPStatus.NO_CONTENT)
            if request.path == '/api/version':
                return self.send_json(version_info(parse_qs(request.query).get('check', [None])[0], self.data_dir))
            if request.path == '/api/overview':
                coverage_requested = parse_qs(request.query).get('coverage') == ['1']
                return self.send_json(overview(self.data_dir, include_coverage=coverage_requested))
            if request.path in ('/api/history', '/api/radar', '/api/research', '/api/review',
                                '/api/workstation', '/api/alerts', '/api/replay', '/api/lab', '/api/quality',
                                '/api/maintenance', '/api/gap-jobs', '/api/experiments', '/api/warehouse',
                                '/api/factors', '/api/portfolio', '/api/daily', '/api/lens', '/api/tape'):
                return self.analysis_route(request)
            if request.path == '/api/watchlist':
                db = open_database(self.data_dir)
                if db is None:
                    raise FileNotFoundError('database')
                try:
                    return self.send_json({'symbols': configured_watchlist(db), 'limit': MAX_WATCH})
                finally:
                    db.close()
            match = re.fullmatch(r'/api/symbols/([A-Z0-9]+USDT)', request.path)
            if match:
                return self.send_json(symbol_detail(match.group(1), self.data_dir))
            match = re.fullmatch(r'/api/symbols/([A-Z0-9]+USDT)/candles(/stream)?', request.path)
            if match:
                params = parse_qs(request.query, max_num_fields=3, keep_blank_values=True)
                if any(len(v)!=1 for v in params.values()) or (match.group(2) and 'at' in params):
                    raise ValueError
                frame = params.get('frame', ['5m'])[0]
                if match.group(2):
                    return self.candle_stream(match.group(1), frame)
                limit = params.get('limit', ['120'])[0]
                return self.send_json(candle_rows(match.group(1), frame, limit, self.data_dir,
                                                  at=params.get('at', [None])[0]))
            if request.path.startswith('/api/'):
                return self.send_error_json(HTTPStatus.NOT_FOUND, 'API endpoint not found')
            return self.serve_static(request.path)
        except FileNotFoundError:
            self.send_error_json(HTTPStatus.NOT_FOUND, 'symbol not found')
        except (ValueError, TypeError):
            self.send_error_json(HTTPStatus.BAD_REQUEST, 'invalid request')
        except (OSError, sqlite3.Error):
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, 'market data not ready')

    def analysis_route(self, request):
        maximum = 32 if request.path == '/api/portfolio' else 12
        params = parse_qs(request.query, max_num_fields=maximum, keep_blank_values=True, strict_parsing=True) if request.query else {}
        long_fields = {'/api/workstation': {'symbols'}, '/api/factors': {'symbols'},
                       '/api/portfolio': {'symbols','weights','factors'}}
        if any(len(v) != 1 or len(v[0]) > (512 if k in long_fields.get(request.path, ()) else 64)
               for k, v in params.items()):
            raise ValueError
        args = {k: v[0] for k, v in params.items()}
        path, now = request.path, now_ms()
        slots = self.server.analytics
        if path in ('/api/history','/api/warehouse'):
            slots = self.server.exports
        elif path=='/api/lab' or path in ('/api/portfolio','/api/factors') and args:
            slots = self.server.simulations
        if not slots.acquire(blocking=False):
            return self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '查询繁忙，请稍后重试。')
        try:
            symbol = args.get('symbol', '')
            if path == '/api/review':
                days, minimum = args.get('days', '0'), args.get('minimum', '0')
                if (not SYMBOL.fullmatch(symbol) or set(args)-{'symbol', 'unit', 'days', 'minimum'}
                        or not re.fullmatch(r'\d{1,3}', days, re.ASCII) or not re.fullmatch(r'\d{1,2}', minimum, re.ASCII)):
                    raise ValueError
                return self.send_json(insights.review(self.data_dir/'klines'/symbol, now, args.get('unit', '1h'),
                                                      int(days), int(minimum)))
            db = open_database(self.data_dir)
            try:
                studies = {'/api/lab':lab, '/api/factors':factors, '/api/portfolio':portfolio, '/api/daily':daily}
                if path in studies or path in ('/api/history', '/api/replay', '/api/warehouse'):
                    try:
                        if path == '/api/warehouse':
                            result = warehouse.query(db, args, now, root=self.data_dir)
                        elif path in studies:
                            result = studies[path].query(db, args, now)
                        elif path == '/api/replay':
                            result = replay.query(db, self.data_dir, args, now)
                        else:
                            result = history.query(db, self.data_dir, args, now)
                    except ValueError as error:
                        # Only relay deliberately authored validation messages.
                        message = str(error) if str(error).endswith('。') else '历史查询失败，请检查参数或数据。'
                        return self.send_error_json(HTTPStatus.BAD_REQUEST, message)
                elif path == '/api/lens':
                    result = lens.query(db, self.data_dir, args, market_time(db, now), timeline=market_timeline.build)
                elif path == '/api/tape':
                    result = tape.query(db, self.data_dir, args, market_time(db, now))
                elif path == '/api/radar' and not args:
                    result = insights.radar(db, now)
                elif path == '/api/workstation':
                    result = workstation.query(db, self.data_dir, args, now)
                elif path == '/api/alerts' and not args:
                    result = alerts.status(db, now)
                elif path == '/api/experiments':
                    result = experiments.read(db, args)
                elif path == '/api/quality':
                    result = quality.query(db, now, args)
                elif path == '/api/gap-jobs' and not args:
                    result = gap_jobs.status(db, now)
                elif path == '/api/gap-jobs' and set(args) in ({'id'}, {'id','offset'}):
                    result = gap_jobs.details(db, now, **args)
                elif path == '/api/maintenance' and not args:
                    result = maintenance.status(db, self.data_dir, now)
                elif path == '/api/maintenance' and args.get('view') == 'intake' and set(args) == {'view', 'day'}:
                    result = capacity.intake(db, now, args)
                elif path == '/api/research':
                    view = args.get('view')
                    hours = args.get('hours', '24')
                    if (set(args)-{'symbol', 'view', 'hours'} or view not in research.VIEWS or
                            not SYMBOL.fullmatch(symbol) or hours not in ('1', '4', '12', '24')):
                        raise ValueError
                    result = research.query(db, self.data_dir, symbol, view, int(hours), now)
                else:
                    raise ValueError
            finally:
                if db is not None:
                    db.close()
            if isinstance(result, tuple):
                name, mime, body = result
                if not re.fullmatch(r'(?:[^\W_]{1,32}USDT-[a-zA-Z0-9_-]+\.(csv|parquet|zip)|MarketDataHub-daily-\d{4}-\d{2}-\d{2}\.csv)', name):
                    raise ValueError
                return self.send_bytes(body, mime, filename=name)
            return self.send_json(result)
        finally:
            slots.release()

    def candle_stream(self, symbol, frame):
        if not SYMBOL.fullmatch(symbol) or frame not in WIDTH:
            raise ValueError('invalid candle stream')
        db = open_database(self.data_dir)
        if db is None:
            raise FileNotFoundError('database')
        try:
            if symbol not in discover_symbols(self.data_dir, db, now_ms()):
                raise FileNotFoundError(symbol)
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store, no-transform')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()
            if self.command == 'HEAD':
                return
            session = self.session()
            previous, heartbeat = None, 0
            try:
                while self.server.sessions.valid(session, host=self.host):
                    # Get an atomic snapshot, releasing it *before* network I/O and
                    # sleeps so a long-lived tab cannot keep the WAL from checkpointing.
                    if not db.in_transaction:
                        db.execute('BEGIN')
                    payload = chart_data(db, {}, symbol, frame, 2, now_ms())
                    db.rollback()
                    state = (payload['candles'], payload['live'], payload['gap'], payload['tickSize'], payload['delayed'])
                    if state != previous or time.monotonic() >= heartbeat:
                        message = json.dumps(payload, separators=(',', ':'), allow_nan=False)
                        self.wfile.write(f'data: {message}\n\n'.encode())
                        previous, heartbeat = state, time.monotonic()+5
                    if select.select([self.connection], [], [], 0.5)[0]:
                        break  # Client disconnected or left this view.
            except (OSError, sqlite3.Error, ValueError):
                # Headers are already sent. EventSource retries a dropped stream.
                return
        finally:
            db.close()

    def post_route(self, request):
        if request.path == '/api/version':
            return self.request_update(request.query)
        if request.path in ('/api/experiments','/api/portfolio') and not request.query:
            backend = portfolio if request.path == '/api/portfolio' else experiments
            payload = self.payload(4096 if backend is portfolio else 2048)
            if not self.server.simulations.acquire(blocking=False):
                return self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '回测繁忙，请稍后重试。')
            try:
                db = open_database(self.data_dir)
                if db is None:
                    raise FileNotFoundError('database')
                try:
                    verified = backend.verify(db, payload, now_ms())
                finally:
                    db.close()
                db = database(self.data_dir/'market.sqlite3')
                try:
                    with db:
                        db.execute('BEGIN IMMEDIATE')
                        result = backend.save(db, verified, now_ms())
                finally:
                    db.close()
            except ValueError as error:
                message = str(error) if str(error).endswith('。') else '请检查实验参数。'
                return self.send_error_json(HTTPStatus.BAD_REQUEST, message)
            except (OSError, sqlite3.Error):
                return self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '实验存储尚未就绪，请稍后重试。')
            finally:
                self.server.simulations.release()
            return self.send_json(result)
        changes = {'/api/alerts': alerts.change, '/api/quality': quality.change, '/api/maintenance': maintenance.change,
                   '/api/gap-jobs': gap_jobs.change, '/api/daily': daily.change}
        if request.path in changes and not request.query:
            handler = changes[request.path]
            payload = self.payload(1024)
            try:
                db = database(self.data_dir/'market.sqlite3')
                try:
                    with db:
                        db.execute('BEGIN IMMEDIATE')
                        result = handler(db, payload, now_ms())
                finally:
                    db.close()
            except ValueError as error:
                message = str(error) if str(error).endswith('。') else '请检查请求参数。'
                return self.send_error_json(HTTPStatus.BAD_REQUEST, message)
            except (OSError, sqlite3.Error):
                return self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '数据服务尚未就绪，请稍后重试。')
            return self.send_json(result)
        if request.path != '/api/watchlist':
            return self.send_error_json(HTTPStatus.NOT_FOUND, 'API endpoint not found')
        payload = self.payload()
        if set(payload) != {'symbol'} or not isinstance(payload['symbol'], str):
            raise ValueError
        try:
            symbol = payload['symbol'].strip().upper().replace('/', '')
            self.send_json(update_watch(self.data_dir, symbol, now=now_ms()), HTTPStatus.CREATED)
        except FileNotFoundError:
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, 'market data not ready')
        except ValueError as error:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(error) or 'invalid request')
        except (OSError, sqlite3.Error):
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, 'watchlist update failed')

    def request_update(self, query):
        payload = self.payload(512)
        if (query or set(payload) != {'action', 'revision'} or payload['action'] not in ('update', 'rollback')
                or not isinstance(payload['revision'], str) or not releases.REVISION.fullmatch(payload['revision'])):
            return self.send_error_json(HTTPStatus.BAD_REQUEST, '更新请求格式不正确。')
        if self.headers.get('X-MDH-Action') != payload['action'] or 'X-MDH-Token' in self.headers:
            return self.send_error_json(HTTPStatus.FORBIDDEN, '请通过版本菜单操作。')
        state = version_info()
        token = update_token() if state['oneClick'] else None
        if token:
            try:
                code, result = updater_request(**payload, current=state['current']['revision'], token=token)
                if code == 202:
                    return self.send_json({'operation': result['operation']}, code)
                if code == 409:
                    return self.send_error_json(code, result['error'])
            except (OSError, ValueError, TypeError, KeyError):
                pass
        self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, '更新器不可用，请检查部署机和任务状态。')

    def delete_route(self, request):
        match = re.fullmatch(r'/api/watchlist/([A-Z0-9]+USDT)', request.path)
        if not match:
            return self.send_error_json(HTTPStatus.NOT_FOUND, 'API endpoint not found')
        try:
            self.send_json(update_watch(self.data_dir, match.group(1), remove=True))
        except FileNotFoundError:
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, 'market data not ready')
        except ValueError as error:
            self.send_error_json(HTTPStatus.BAD_REQUEST, str(error))
        except (OSError, sqlite3.Error):
            self.send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, 'watchlist update failed')

    def serve_static(self, request_path):
        name = 'index.html' if request_path == '/' else request_path.removeprefix('/')
        if name == 'charts.js':
            path = CHARTS/'dist/lightweight-charts.standalone.production.js'
        elif name == 'licenses.txt':
            content = (self.static_dir/'third-party.txt').read_bytes()+b'\n'+(CHARTS/'LICENSE').read_bytes()
            return self.send_bytes(content, 'text/plain; charset=utf-8')
        elif name in STATIC:
            path = self.static_dir/name
        else:
            return self.send_error_json(HTTPStatus.NOT_FOUND, 'not found')
        if not path.is_file():
            return self.send_error_json(HTTPStatus.NOT_FOUND, 'not found')
        mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        self.send_bytes(path.read_bytes(), mime)


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, data_dir, static_dir, *, admin_dir=None):
        self.data_dir = Path(data_dir)
        self.static_dir = Path(static_dir)
        self.admin_host = os.environ.get('MDH_ADMIN_HOST', '').lower()
        if self.admin_host and not HOST.fullmatch(self.admin_host):
            raise ValueError('MDH_ADMIN_HOST 只填写域名和非默认端口，不包含协议或路径。')
        self.sessions = admin.Sessions(admin_dir or admin.admin_dir())
        self.analyst = ai_access.Access(self.sessions)
        self.drafts = ai_reports.Drafts()
        self.analytics = threading.BoundedSemaphore(4)
        self.exports = threading.BoundedSemaphore(2)
        self.simulations = threading.BoundedSemaphore(1)
        super().__init__(address, DashboardHandler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('MDH_WEB_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('MDH_WEB_PORT', '8080')))
    parser.add_argument('--data', type=Path, default=Path(os.environ.get('MDH_DATA_DIR', DEFAULT_DATA)))
    parser.add_argument('--static', type=Path, default=Path(os.environ.get('MDH_STATIC_DIR', DEFAULT_STATIC)))
    args = parser.parse_args()
    if not args.static.is_dir():
        parser.error(f'static directory not found: {args.static}')
    server = DashboardServer((args.host, args.port), args.data, args.static)
    print(f'MarketDataHub dashboard listening on http://{args.host}:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
