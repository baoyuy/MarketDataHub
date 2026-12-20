"""Watchlist alert rules, small live print index, and collector-side evaluation."""

import json
import logging
import math
import sqlite3
import threading
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import notifier
import operations
import research
from storage import MINUTE, SYMBOL, database, encode, frame_start, now_ms, put, watchlist


STEP = 5*MINUTE
TRADE_MIN = 100_000
MAX_RULES = 64
KINDS = {
    'price': ('价格变动', '%', 0.001, 2, '最近完整 5 分钟开盘至收盘涨跌幅的绝对值'),
    'oi': ('持仓变化', '%', 0.001, 3, '连续 4 个 5 分钟 OI 观测，比较首末 15 分钟变化幅度'),
    'volume': ('成交量比', '×', 0.01, 3, '已收盘 5 分钟成交额 ÷ 前 12 根连续均值'),
    'funding': ('资金费率', '%', 0.000001, 0.05, '标记价格推送中的实时资金费率绝对值，非结算记录'),
    'liquidation': ('强平快照', 'USDT', 1, 100_000, '合约单条强平快照的累计成交金额，非全部强平'),
    'cvd': ('价量背离', 'USDT', 1, 1_000_000, '15 分钟涨跌与主动净买额反向，按净额绝对值触发'),
    'basis': ('期现基差', '%', 0.001, 0.5, '同一 5 分钟收盘的合约相对现货溢价或折价幅度'),
    'book': ('盘口失衡', '%', 0.01, 50, '合约前十档买卖金额差的绝对值 ÷ 两侧总额'),
    'trade': ('聚合大单', 'USDT', TRADE_MIN, 500_000, '合约与现货分别监测单笔聚合成交金额'),
    'health': ('采集异常', '项', 1, 1, '采集、归档、磁盘、备份与修补异常类别数；首次、升级和恢复时通知，不重复冷却提醒。阈值 1 另含站内采集心跳监测。'),
}
RULE_FIELDS = ('id', 'symbol', 'kind', 'threshold', 'cooldown', 'enabled', 'notify', 'updated')


def initialize(db):
    operations.initialize(db)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS alert_rules(
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, kind TEXT NOT NULL,
            threshold REAL NOT NULL, cooldown INTEGER NOT NULL, enabled INTEGER NOT NULL,
            notify INTEGER NOT NULL, updated INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS alert_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, rule_id INTEGER NOT NULL, symbol TEXT NOT NULL,
            kind TEXT NOT NULL, market TEXT NOT NULL, value REAL NOT NULL, threshold REAL NOT NULL,
            t INTEGER NOT NULL, observed INTEGER NOT NULL, detail TEXT NOT NULL, price REAL,
            delivery TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS alert_last ON alert_events(rule_id,symbol,market,id DESC);
        CREATE INDEX IF NOT EXISTS alert_outbox ON alert_events(delivery,id) WHERE delivery IN ('queued','sending');
        CREATE TABLE IF NOT EXISTS alert_health(
            rule_id INTEGER, source TEXT, state TEXT NOT NULL, PRIMARY KEY(rule_id,source)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS alert_health_reset AFTER UPDATE ON alert_rules BEGIN
            DELETE FROM alert_health WHERE rule_id=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS alert_health_remove AFTER DELETE ON alert_rules BEGIN
            DELETE FROM alert_health WHERE rule_id=OLD.id;
        END;
        CREATE TABLE IF NOT EXISTS alert_tape(
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, symbol TEXT NOT NULL, market TEXT NOT NULL,
            stamp INTEGER NOT NULL, side TEXT NOT NULL, price REAL NOT NULL, qty REAL NOT NULL,
            value REAL NOT NULL, identity TEXT NOT NULL, UNIQUE(symbol,market,kind,identity));
        CREATE INDEX IF NOT EXISTS alert_prints ON alert_tape(kind,id DESC);
    ''')


def _ready(db):
    return db is not None and db.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('alert_rules','alert_events','alert_tape')"
    ).fetchone()[0] == 3


def _rules(db):
    for row in db.execute('SELECT '+','.join(RULE_FIELDS)+' FROM alert_rules ORDER BY id DESC'):
        rule = dict(zip(RULE_FIELDS, row))
        rule.update(enabled=bool(rule['enabled']), notify=bool(rule['notify']))
        yield rule


def change(db, payload, now):
    """Caller owns the transaction. Rule deletion deliberately preserves event history."""
    if not _ready(db):
        raise ValueError('提醒服务尚未初始化。')
    if not isinstance(payload, dict):
        raise ValueError('提醒请求格式错误。')
    action, rid = payload.get('action'), payload.get('id')
    if action != 'save' or 'id' in payload:
        if type(rid) is not int or not 0 < rid < 2**63:
            raise ValueError('无效的提醒编号。')
    if action == 'delete' and set(payload) == {'action', 'id'}:
        result = db.execute('DELETE FROM alert_rules WHERE id=?', (rid,))
    elif (action == 'toggle' and set(payload) == {'action', 'id', 'enabled'}
          and type(payload['enabled']) is bool):
        result = db.execute('UPDATE alert_rules SET enabled=?,updated=? WHERE id=?', (payload['enabled'], now, rid))
    elif action == 'save' and set(payload)-{'id'} == {'action', *RULE_FIELDS[1:-1]}:
        symbol, kind, threshold, cooldown, enabled, notify = (payload[k] for k in RULE_FIELDS[1:-1])
        if (not isinstance(kind, str) or kind not in KINDS or type(enabled) is not bool or type(notify) is not bool
                or type(cooldown) is not int or not 1 <= cooldown <= 1440):
            raise ValueError('请检查提醒类型、开关及冷却分钟数（1–1440）。')
        if (type(threshold) not in (float, int) or not KINDS[kind][2] <= threshold <= 1e15
                or kind == 'health' and int(threshold) != threshold or kind == 'book' and threshold > 100):
            raise ValueError('请检查提醒阈值与单位。')
        if symbol != '*' and (kind == 'health' or not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)
                              or symbol not in watchlist(db, now)):
            raise ValueError('请选择关注中的交易对；采集异常仅支持全部关注。')
        args = symbol, kind, threshold, cooldown, enabled, notify, now
        if rid is None:
            result = db.execute('''INSERT INTO alert_rules(symbol,kind,threshold,cooldown,enabled,notify,updated)
                SELECT ?,?,?,?,?,?,? WHERE (SELECT count(*) FROM alert_rules)<?''', (*args, MAX_RULES))
            if not result.rowcount:
                raise ValueError(f'最多设置 {MAX_RULES} 条提醒。')
            return dict(id=result.lastrowid)
        result = db.execute('''UPDATE alert_rules SET symbol=?,kind=?,threshold=?,cooldown=?,enabled=?,notify=?,updated=?
                               WHERE id=?''', (*args, rid))
    else:
        raise ValueError('提醒请求格式错误。')
    if not result.rowcount:
        raise ValueError('提醒规则不存在，请刷新。')
    return dict(id=rid)


def _tape(db, symbol, kind, market, stamp, received, side, price, qty, identity):
    if (type(stamp) is not int or type(received) is not int or not -5000 <= received-stamp < 30_000
            or not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)):
        return
    try:
        db.execute('INSERT OR IGNORE INTO alert_tape VALUES(NULL,?,?,?,?,?,?,?,?,?)',
                   (kind, symbol, market, stamp, side, price, qty, price*qty, identity))
    except sqlite3.OperationalError as error:
        if str(error) != 'no such table: alert_tape':
            raise  # Do not acknowledge an implicitly rolled-back batch.


def _meets(value, threshold):
    # Decimal prices such as 2.50 -> 2.55 produce 1.999999999999993 percent.
    return math.isfinite(value) and (value >= threshold or math.isclose(
        value, threshold, rel_tol=1e-12, abs_tol=1e-12))


def trade(db, symbol, market, row, received):
    """Fast reject before any second DB operation on the ordinary trade path."""
    price, qty = research._number(row.get('p')), research._number(row.get('q'))
    if not price or not qty or not _meets(price*qty, TRADE_MIN):
        return
    if (market in ('futures', 'spot') and type(row.get('a')) is int and 0 <= row['a'] < 2**63
            and type(row.get('m')) is bool and row.get('s', symbol) == symbol):
        _tape(db, symbol, 'trade', market, row.get('T'), received, 'sell' if row['m'] else 'buy',
              price, qty, str(row['a']))


def liquidation(db, symbol, row, received):
    order = row.get('o')
    if not isinstance(order, dict) or order.get('s') != symbol or order.get('S') not in ('BUY', 'SELL'):
        return
    price, qty = research._number(order.get('ap')), research._number(order.get('z'))
    if price and qty and type(order.get('T')) is int:
        side = 'long' if order['S'] == 'SELL' else 'short'
        _tape(db, symbol, 'liquidation', 'futures', order['T'], received, side, price, qty,
              f"{order['T']}:{side}:{price}:{qty}")


def latest(db):
    if not _ready(db):
        return None
    row = db.execute('SELECT id,t,symbol,detail FROM alert_events ORDER BY id DESC LIMIT 1').fetchone()
    return dict(zip(('id', 't', 'symbol', 'detail'), row)) if row else None


def _close(db, symbol, market, end):
    frame = 'spot_1m' if market == 'spot' else '1m'
    record = db.execute('SELECT payload FROM candles WHERE symbol=? AND frame=? AND opened=?',
                        (symbol, frame, end-MINUTE)).fetchone()
    if record:
        bar = json.loads(record[0])
        if isinstance(bar, list) and len(bar) >= 7 and bar[0] == end-MINUTE and bar[6] == end-1:
            return research._number(bar[4]) or None


def _returns(db, symbol, market, stamp, price, now):
    # Compare to the first full minute boundary at or after each target;
    # missing exact closes are not forward-filled and can be repaired later.
    result = {}
    for unit, minutes in (('15m', 15), ('1h', 60), ('4h', 240)):
        end = ((stamp+MINUTE-1)//MINUTE+minutes)*MINUTE
        close = _close(db, symbol, market, end) if price and end <= now else None
        result[unit] = 100*(close-price)/price if close else None
    return result


def status(db, now):
    data = dict(ready=_ready(db), now=now, updated=None, watch=[], minimum=TRADE_MIN, limit=MAX_RULES,
                channels=dict.fromkeys(notifier.PROVIDERS, 'off'), rules=[], events=[], trades=[],
                kinds=[dict(kind=k, label=v[0], unit=v[1], min=v[2], default=v[3], hint=v[4]) for k, v in KINDS.items()])
    if not data['ready']:
        return data
    data.update(watch=list(watchlist(db, now)), rules=list(_rules(db)))
    beat = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name='alerts'").fetchone()
    if beat:
        data['updated'] = beat[0]
        states = json.loads(beat[1])
        for key in data['channels']:
            if states.get(key) in ('off', 'ready', 'invalid'):
                data['channels'][key] = states[key]
    columns = ('id', 'ruleId', 'symbol', 'kind', 'market', 'value', 'threshold', 't', 'observed', 'detail', 'price', 'delivery')
    for row in db.execute('''SELECT id,rule_id,symbol,kind,market,value,threshold,t,observed,detail,price,delivery
                             FROM alert_events ORDER BY id DESC LIMIT 100'''):
        event = dict(zip(columns, row))
        event['returns'] = _returns(db, event['symbol'], event['market'], event['t'], event['price'], now)
        data['events'].append(event)
    data['trades'] = [dict(zip(('id', 't', 'symbol', 'market', 'side', 'price', 'qty', 'value'), row)) for row in
                      db.execute("""SELECT id,stamp,symbol,market,side,price,qty,value FROM alert_tape
                                    WHERE kind='trade' ORDER BY id DESC LIMIT 100""")]
    return data


def _fresh(db, symbol, name, now, ttl=20_000):
    row = db.execute('SELECT updated,payload FROM latest WHERE symbol=? AND name=?', (symbol, name)).fetchone()
    if row and 0 <= now-row[0] <= ttl:
        payload = json.loads(row[1])
        if isinstance(payload, dict) and payload.get('symbol', symbol) == symbol:
            return row[0], payload
    return None, {}


def _windows(db, symbol, kinds, now):
    end = frame_start('5m', now)
    if now-end >= 2*MINUTE:
        return
    if 'oi' in kinds:
        oi = {stamp: research._number(item.get('sumOpenInterest')) for stamp, item in
              research._series(db, symbol, 'openInterestHist', end-3*STEP, end, limit=4)}
        if all(oi.get(end-i*STEP) is not None for i in range(4)) and oi[end-3*STEP]:
            previous = oi[end-3*STEP]
            yield 'oi', end, 100*(oi[end]-previous)/previous
    if not kinds.intersection(('volume', 'cvd', 'price', 'basis')):
        return
    bars = dict(research._closed(db, symbol, '5m', end-13*STEP, end))
    if end not in bars:
        return
    last = bars[end]
    close = float(last[4])
    opened = research._number(last[1])
    if 'price' in kinds and opened:
        yield 'price', end, 100*(close-opened)/opened
    if 'volume' in kinds and len(bars) == 13:
        amounts = [research._number(bar[7]) if len(bar) > 7 else None for bar in bars.values()]
        if None not in amounts and sum(amounts[:-1]):
            yield 'volume', end, 12*amounts[-1]/sum(amounts[:-1])
    if 'cvd' in kinds and all(end-i*STEP in bars for i in range(3)):
        opening = research._number(bars[end-2*STEP][1])
        flows = [research._trade_flow(bars[end-i*STEP]) for i in range(3)]
        if opening and all(flows):
            net = sum(flow['net'] for flow in flows)
            if (close-opening)*net < 0:
                yield 'cvd', end, net
    if 'basis' in kinds:
        for _, spot in research._closed(db, symbol, 'spot_5m', end-STEP, end):
            cash = float(spot[4])
            yield 'basis', end, 100*(close-cash)/cash


def _metrics(db, symbol, kinds, now):
    if 'funding' in kinds:
        stamp, mark = _fresh(db, symbol, 'mark', now)
        rate = research._number(mark.get('lastFundingRate'), signed=True)
        if rate is not None:
            yield 'funding', stamp, 100*rate
    if 'book' in kinds:
        stamp, raw = _fresh(db, symbol, 'depth', now)
        book = research._book(raw)
        if book and min(len(book[k]) for k in ('bids', 'asks')) >= 10:
            bid, ask = (sum(p*q for p, q in book[side][:10]) for side in ('bids', 'asks'))
            yield 'book', stamp, 100*(bid-ask)/(bid+ask)
    yield from _windows(db, symbol, kinds, now)


def _issues(db, now):
    root = Path(db.execute('PRAGMA database_list').fetchone()[2]).parent
    _, issues = operations.conditions(db, root, now)
    return now, {key: level for key, (level, _) in issues.items()}


def _health_changes(db, rules, now, source):
    """Persist *transitions*, not a reminder for every poll after cooldown.

    A separate channel lets the verifier report a dead collector without
    clearing the collector's other incidents or reading notification secrets.
    """
    heartbeat = source == 'verifier'
    selected = [r for r in rules if r['enabled'] and r['kind'] == 'health' and r['updated'] <= now
                and (not heartbeat or r['threshold'] == 1)]
    if not selected:
        return []
    if heartbeat:
        beat = db.execute("SELECT updated FROM latest WHERE symbol='' AND name='collector'").fetchone()
        issues = {} if beat and -5000 <= now-beat[0] <= 30_000 else {'采集器心跳过期或缺失': 2}
    else:
        _, issues = _issues(db, now)
    previous = dict(db.execute('SELECT rule_id,state FROM alert_health WHERE source=?', (source,)))
    changes = []
    for rule in selected:
        if heartbeat and not beat and now-rule['updated'] <= 30_000:
            continue
        before = json.loads(previous.get(rule['id'], '{}'))
        after = issues if len(issues) >= rule['threshold'] else {}
        if before == after:
            continue
        detail = None
        if not after:
            detail = ('采集器心跳已恢复' if heartbeat else '采集异常已恢复至阈值以下')
            if issues:
                detail += ' · 仍有：'+'、'.join(issues)
        elif not before or any(level > before.get(key, 0) for key, level in after.items()):
            label = '首次告警' if not before else '告警升级'
            detail = f'{label} · {len(issues)} 项：'+'、'.join(issues)
        changes.append((rule, source, after, len(issues), detail))
    return changes


def _save_health(db, changes, active, now):
    # The caller owns the write transaction, including the outbox insert.
    for rule, source, state, count, detail in changes:
        rid = rule['id']
        if active.get(rid) != rule:
            continue
        if state:
            db.execute('INSERT OR REPLACE INTO alert_health VALUES(?,?,?)', (rid, source, encode(state)))
        else:
            db.execute('DELETE FROM alert_health WHERE rule_id=? AND source=?', (rid, source))
        if detail:
            delivery = 'queued' if source == 'collector' and rule['notify'] else 'web'
            db.execute('INSERT INTO alert_events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)',
                       (rid, '*', 'health', 'system', count, rule['threshold'], now, now, detail, None, delivery))


def heartbeat(db, now):
    """Verifier-only wall-clock watchdog. Must not depend on exchange-time freshness."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='alert_health'").fetchone():
        return
    if not _health_changes(db, _rules(db), now, 'verifier'):
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        # Check again after acquiring the writer lock: the collector may be back.
        rules = {rule['id']: rule for rule in _rules(db)}
        _save_health(db, _health_changes(db, rules.values(), now, 'verifier'), rules, now)


def _signals(db, rules, symbols, now, cursor):
    """Read one snapshot without taking the writer lock; condense one poll to one event per rule/pair/venue."""
    targets = defaultdict(list)
    for rule in rules:
        if rule['enabled']:
            targets[rule['kind']].append(rule)
    signals = {}

    def observe(kind, symbol, market, stamp, value, price=None, context=''):
        for rule in targets.get(kind, ()):
            if (rule['symbol'] not in ('*', symbol) or stamp < rule['updated'] or stamp > now
                    or not _meets(abs(value), rule['threshold'])):
                continue
            key = rule['id'], symbol, market
            if key in signals and abs(value) <= abs(signals[key][2]):
                continue
            label, unit = KINDS[kind][:2]
            venue = {'spot': '现货', 'futures': '合约', 'system': '系统'}[market]
            text = f'{venue} {label} {context} {value:,.6g} {unit}'.replace('  ', ' ')
            signals[key] = (rule, stamp, value, price, text)

    for symbol in symbols:
        wanted = {key for key, group in targets.items() if key not in ('trade', 'liquidation', 'health') and
                  any(rule['symbol'] in ('*', symbol) for rule in group)}
        if not wanted:
            continue
        for kind, stamp, value in _metrics(db, symbol, wanted, now):
            observe(kind, symbol, 'futures', stamp, value)
    if 'trade' in targets or 'liquidation' in targets:
        for uid, kind, symbol, market, stamp, side, price, value in db.execute('''
                SELECT id,kind,symbol,market,stamp,side,price,value FROM alert_tape
                WHERE id>? ORDER BY id LIMIT 4096''', (cursor,)):
            # The collector accepts up to 5 s of exchange clock skew. A print
            # in that interval is not due yet; revisit it on the next poll.
            # Never pin the cursor to an implausibly distant future timestamp.
            if kind in targets and symbol in symbols and 0 < stamp-now <= 5000:
                break
            cursor = uid
            if symbol in symbols and 0 <= now-stamp < 30_000:
                context = {'buy': '主动买', 'sell': '主动卖', 'long': '多头强平', 'short': '空头强平'}[side]
                observe(kind, symbol, market, stamp, value, price, context)
    else:
        cursor = db.execute('SELECT coalesce(max(id),0) FROM alert_tape').fetchone()[0]
    for key, (rule, stamp, value, price, text) in list(signals.items()):
        rid, symbol, market = key
        last = db.execute('''SELECT t,observed,kind FROM alert_events WHERE rule_id=? AND symbol=? AND market=?
                             ORDER BY id DESC LIMIT 1''', key).fetchone()
        if (last and last[0] >= rule['updated'] and last[2] == rule['kind']
                and (stamp <= last[1] or now-last[0] < rule['cooldown']*MINUTE)):
            del signals[key]
        elif price is None and market == 'futures':
            _, trade_row = _fresh(db, symbol, 'aggTrade', now)
            price = research._number(trade_row.get('price')) or _close(db, symbol, market, frame_start('1m', now))
            signals[key] = rule, stamp, value, price, text
    return signals, cursor


def evaluate(db, now):
    """Only the collector runs this loop. Do not hold the WAL writer lock over analysis or network I/O."""
    with db:
        db.execute('BEGIN')
        cursor = db.execute("SELECT value FROM settings WHERE key='alert_cursor'").fetchone()
        offset = int(cursor[0]) if cursor else 0
        rules = list(_rules(db))
        signals, current = _signals(db, rules, watchlist(db, now), now, offset)
        changes = _health_changes(db, rules, now, 'collector')
        beat = db.execute("SELECT updated FROM latest WHERE symbol='' AND name='alerts'").fetchone()
    states = notifier.load()[0] if not beat or now-beat[0] >= 15_000 else None
    if not signals and not changes and current == offset and states is None:
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if states is not None:
            put(db, '', 'alerts', now, states)
            # Cache only; raw prints and liquidations are still archived.
            db.execute('DELETE FROM alert_tape WHERE id<=?', (current-5000,))
        if current != offset:
            db.execute("INSERT OR REPLACE INTO settings VALUES('alert_cursor',?)", (str(current),))
        if not signals and not changes:
            return
        active = {rule['id']: rule for rule in _rules(db) if rule['enabled']}
        _save_health(db, changes, active, now)
        watch = set(watchlist(db, now)) | {'*'}
        for (rid, symbol, market), (rule, stamp, value, price, text) in signals.items():
            if active.get(rid) != rule or symbol not in watch:
                continue  # Rule or watchlist was changed while computing metrics.
            db.execute('INSERT INTO alert_events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)',
                       (rid, symbol, rule['kind'], market, value, rule['threshold'], now, stamp, text, price,
                        'queued' if rule['notify'] else 'web'))


def dispatch_one(db, now):
    """At most one attempt per event. Claim durably *before* contacting providers."""
    row = db.execute('''SELECT id FROM alert_events WHERE delivery IN ('queued','sending')
                        AND delivery='queued' ORDER BY id LIMIT 1''').fetchone()
    if row is None:
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        pending = db.execute('''SELECT e.t,e.symbol,e.detail,r.updated,r.enabled,r.notify FROM alert_events e
                  LEFT JOIN alert_rules r ON r.id=e.rule_id WHERE e.id=? AND e.delivery='queued' ''', row).fetchone()
        if not pending:
            return
        t, symbol, detail, changed, enabled, notify = pending
        if not enabled or not notify or changed > t or symbol != '*' and symbol not in watchlist(db, now):
            state = 'off'
        elif not 0 <= now-t <= 2*MINUTE:
            state = 'expired'
        else:
            state = 'sending'
        db.execute('UPDATE alert_events SET delivery=? WHERE id=?', (state, row[0]))
    if state == 'sending':
        when = datetime.fromtimestamp(t/1000, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        text = f"MarketDataHub · {symbol if symbol != '*' else '系统'}\n{detail}\n{when}"
        result = notifier.deliver(notifier.load()[1], text)
        with db:
            db.execute('UPDATE alert_events SET delivery=? WHERE id=?', (result, row[0]))
    return state


def _dispatch(stop):
    with closing(database()) as db:
        with db:
            # A crash can leave a sent request unacknowledged. Do not replay it.
            db.execute("UPDATE alert_events SET delivery='failed' WHERE delivery IN ('queued','sending') AND delivery='sending'")
        while not stop.is_set():
            try:
                state = dispatch_one(db, now_ms())
            except Exception:
                db.rollback()
                logging.error('alert delivery unavailable')
                state = None
            stop.wait(3 if state == 'sending' else 0.1 if state else 1)


def run(stop):
    threading.Thread(target=_dispatch, args=(stop,), daemon=True, name='alert-delivery').start()
    with closing(database()) as db:
        while not stop.is_set():
            try:
                evaluate(db, now_ms())
            except Exception:
                db.rollback()
                logging.exception('alert evaluation failed')
            stop.wait(3)
