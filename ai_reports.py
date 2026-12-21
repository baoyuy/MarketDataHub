"""Publish frozen research snapshots and settle the single 1h view, separately from legacy forecasts."""

import json
import math
import re
import secrets
import threading
from collections import OrderedDict

import storage
from evaluation import classify
from forecast import SIDES, due_at
from indicators import validate_bars


STEP = storage.WIDTH['5m']
REF = re.compile('[0-9a-f]{32}')
TEXT = {'headline': 100, 'thesis': 2000, 'counter': 1000, 'invalidation': 1000, 'risk': 1000}


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS ai_reports(
            id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL, asof INTEGER NOT NULL,
            due INTEGER NOT NULL, direction TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(symbol,due));
        CREATE INDEX IF NOT EXISTS ai_latest ON ai_reports(symbol,id DESC);
        CREATE INDEX IF NOT EXISTS ai_performance ON ai_reports(symbol,due,asof,direction);
        CREATE TABLE IF NOT EXISTS ai_queue(report INTEGER PRIMARY KEY, next_check INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS ai_ready ON ai_queue(next_check);
        CREATE TABLE IF NOT EXISTS ai_results(
            report INTEGER PRIMARY KEY, verified INTEGER NOT NULL, close REAL NOT NULL,
            actual TEXT NOT NULL, correct INTEGER NOT NULL, source TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS ai_errors ON ai_results(report DESC) WHERE correct=0;
        CREATE TRIGGER IF NOT EXISTS ai_no_replace BEFORE INSERT ON ai_reports
            WHEN EXISTS(SELECT 1 FROM ai_reports WHERE id=NEW.id OR ref=NEW.ref OR
                        (symbol=NEW.symbol AND due=NEW.due)) BEGIN
            SELECT RAISE(ABORT,'report already published'); END;
        CREATE TRIGGER IF NOT EXISTS ai_result_no_replace BEFORE INSERT ON ai_results
            WHEN EXISTS(SELECT 1 FROM ai_results WHERE report=NEW.report) BEGIN
            SELECT RAISE(ABORT,'report already settled'); END;
        CREATE TRIGGER IF NOT EXISTS ai_frozen BEFORE UPDATE ON ai_reports BEGIN
            SELECT RAISE(ABORT,'immutable AI report'); END;
        CREATE TRIGGER IF NOT EXISTS ai_keep BEFORE DELETE ON ai_reports BEGIN
            SELECT RAISE(ABORT,'immutable AI report'); END;
        CREATE TRIGGER IF NOT EXISTS ai_settled BEFORE UPDATE ON ai_results BEGIN
            SELECT RAISE(ABORT,'immutable AI result'); END;
        CREATE TRIGGER IF NOT EXISTS ai_result_keep BEFORE DELETE ON ai_results BEGIN
            SELECT RAISE(ABORT,'immutable AI result'); END;
    ''')


def _summary(run):
    test = run['test']
    summary = {k:run[k] for k in ('symbol','strategy','frame','fee','slippage','oos','hold','warnings',
                                  'mode','funding','fingerprint','method','split','asOf','missing')}
    summary.update({'from':run['start'], 'to':run['end']}, trainTrades=run['train']['count'],
                   testTrades=test['count'], netPct=test['netPct'], drawdownPct=test['drawdownPct'],
                   winPct=test['winPct'])
    return summary


class Drafts:
    """Bounded, short-lived receipts; reading market data never creates a permanent forecast."""

    def __init__(self):
        self.items = OrderedDict()
        self.lock = threading.Lock()

    def issue(self, view, data, now):
        if view == 'snapshot':
            forecast = data.get('forecast')
            if not forecast:
                return None
            unit = forecast['horizons']['1h']
            frozen = dict(symbol=data['symbol'], asOf=forecast['snapshotMs'], price=forecast['price'],
                          direction=unit['direction'], confidence=unit['confidence'], lower=unit['lower'],
                          upper=unit['upper'], due=unit['dueMs'], levels=data['levels'], evidence=data['evidence'],
                          forecast=forecast, quality=data['quality'], analysis=data['analysis'])
            if (data['asOf'] != frozen['asOf'] or forecast['symbol'] != frozen['symbol']
                    or not -3000 <= now-frozen['asOf'] <= 20_000 or unit['dueMs'] != due_at(frozen['asOf'],'1h')
                    or unit['direction'] not in SIDES or not 0 < unit['lower'] < frozen['price'] < unit['upper'] < math.inf):
                return None
        elif view == 'backtest':
            frozen = _summary(data)
        else:
            raise ValueError
        encoded = storage.encode(frozen)
        if len(encoded.encode()) > 96*1024:
            raise ValueError('研究证据超出上限。')
        ref = secrets.token_hex(16)
        with self.lock:
            while len(self.items) >= 128:
                self.items.popitem(last=False)
            self.items[ref] = (view, now, encoded)
        return ref

    def load(self, ref, view, now):
        with self.lock:
            kind, issued, encoded = self.items.get(ref, (None, 0, None))
        if kind != view or not 0 <= now-issued <= (STEP if view=='snapshot' else 30*storage.MINUTE):
            raise ValueError('草稿已失效，请重新取数分析，不可回填历史预测。')
        return json.loads(encoded)


def _check(body):
    if (set(body) != {'snapshotId','backtestId','author',*TEXT} or body['author'] not in ('Codex','本地规则')
            or not isinstance(body['snapshotId'],str) or not REF.fullmatch(body['snapshotId'])
            or body['backtestId'] is not None and (not isinstance(body['backtestId'],str)
                                                   or not REF.fullmatch(body['backtestId']))):
        raise ValueError('发布只接受服务端快照编号、可选回测编号、来源及五项解读。')
    for key, limit in TEXT.items():
        v = body[key]
        if (not isinstance(v,str) or not v.strip() or len(v)>limit
                or re.search(r'[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff]',v)):
            raise ValueError(f'{key} 不能为空或含控制字符，限 {limit} 字。')


def publish(db, drafts, body, now):
    _check(body)
    ref = body['snapshotId']
    with db:
        db.execute('BEGIN IMMEDIATE')
        # A lost response may be retried even after a Web restart. No changed commentary is accepted.
        prior = db.execute('SELECT id,payload FROM ai_reports WHERE ref=?',(ref,)).fetchone()
        if prior:
            saved = json.loads(prior[1])
            if any(saved.get(k)!=v for k,v in body.items()):
                raise ValueError('同一快照已经发布，无法修改。')
            return dict(id=prior[0], duplicate=True)
        entry = drafts.load(ref,'snapshot',now)
        symbol, due = entry['symbol'], entry['due']
        if symbol not in storage.watchlist(db,now):
            raise ValueError('仅能发布当前关注币种。')
        if db.execute('SELECT 1 FROM ai_reports WHERE symbol=? AND due=?',(symbol,due)).fetchone():
            raise ValueError('该币种本期已有预测，请勿重复发布。')
        try:
            beat = storage.get(db,'','collector',now,30_000)
            offset = storage.get(db,'','clock',now,120_000)['offset']
            if (type(offset) is not int or abs(offset)>3000 or not -3000 <= now+offset-entry['asOf'] <= STEP
                    or any(beat.get('ingest',{}).get(k) for k in ('blocked','stalled'))):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError('快照过期、采集中断或交易所校时异常，请重新分析。') from None
        study = None
        if body['backtestId'] is not None:
            study = drafts.load(body['backtestId'],'backtest',now)
            if study['symbol'] != symbol or study['to']>entry['asOf'] or study['asOf']>entry['asOf']:
                raise ValueError('回测必须为同一币种且先于行情快照。')
        entry.update(body, publishedAt=now+offset, backtest=study)
        uid = db.execute('INSERT INTO ai_reports VALUES(NULL,?,?,?,?,?,?)',
                         (ref,symbol,entry['asOf'],due,entry['direction'],storage.encode(entry))).lastrowid
        db.execute('INSERT INTO ai_queue VALUES(?,?)',(uid,due))
    return dict(id=uid,duplicate=False)


def _ready(db):
    return db is not None and bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_reports'").fetchone())


def _close(db, symbol, due, remote=None):
    # A final WebSocket candle can be revised by REST. Wait for the collector's
    # confirmed watermark and reject conflicting higher-frame closes when present.
    row = db.execute("SELECT updated FROM latest WHERE symbol=? AND name='confirmed:5m'",(symbol,)).fetchone()
    if remote is None and (not row or row[0]<due):
        return None
    price = remote
    for frame in ('5m','15m','1h','4h','1d'):
        width = storage.WIDTH[frame]
        if due % width:
            continue
        rows = storage.bars_from(db,symbol,frame,due-width,due)
        if not rows:
            if frame=='5m' and remote is None:
                return None
            continue
        validate_bars(rows,width,due)
        value = float(rows[0][4])
        if price is not None and value!=price:
            return None
        price = value
    return price


def verify(db, now, fetch=None):
    """One bounded pass. Missing evidence stays in the queue without starving later reports."""
    if not _ready(db):
        return 0
    jobs = db.execute('''SELECT q.report,r.symbol,r.due FROM ai_queue q JOIN ai_reports r ON r.id=q.report
                         WHERE q.next_check<=? AND r.due<=? ORDER BY q.next_check,q.report LIMIT 24''',(now,now)).fetchall()
    count = 0
    fetched = False
    for uid,symbol,due in jobs:
        remote = None
        # A removed or expired subscription will not receive another 5m close.
        # Fetch at most one exact, closed public candle per pass, outside the write lock.
        if fetch and now>=due+storage.MINUTE and (now-due>=15*storage.MINUTE or symbol not in storage.watchlist(db, now)):
            try:
                if _close(db,symbol,due) is None:
                    # Keep the original place of reports still waiting for a REST
                    # turn. Otherwise one persistent gap can monopolize every retry.
                    if fetched:
                        continue
                    fetched = True
                    rows = fetch(symbol,'5m',due-STEP,due)
                    if len(rows)==1:
                        validate_bars(rows,STEP,due)
                        remote = float(rows[0][4])
            except (OSError, ValueError, KeyError, IndexError, TypeError, OverflowError):
                pass
        with db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT symbol,due,payload FROM ai_reports r JOIN ai_queue q ON q.report=r.id
                                 WHERE r.id=? AND q.next_check<=? AND r.due<=?''',(uid,now,now)).fetchone()
            if not row:
                continue
            symbol,due,payload = row
            try:
                price = _close(db,symbol,due,remote)
            except (ValueError, KeyError, IndexError, TypeError, OverflowError):
                price = None
            if price is None:
                wait = min(360, max(1, (now-due)//(10*storage.MINUTE))) * storage.MINUTE
                db.execute('UPDATE ai_queue SET next_check=? WHERE report=?',(now+wait,uid))
                continue
            result = classify(dict(json.loads(payload), dueMs=due),price)
            db.execute('INSERT INTO ai_results VALUES(?,?,?,?,?,?)',
                       (uid,now,price,result['actual'],result['correct'],
                        'binance-rest' if remote is not None else 'confirmed-5m'))
            db.execute('DELETE FROM ai_queue WHERE report=?',(uid,))
            count += 1
    return count


def _stats(correct,total):
    return dict(correct=correct,total=total,accuracyPct=round(100*correct/total,2) if total else None)


def _evaluation(db, symbol, now):
    counts = {key:[0,0] for key in SIDES}
    free = {}
    pending = unverified = total = correct = independent = hits = 0
    if _ready(db):
        where = 'WHERE r.symbol=?' if symbol else ''
        for pair,t,due,direction,ok in db.execute(f'''SELECT r.symbol,r.asof,r.due,r.direction,s.correct
                FROM ai_reports r LEFT JOIN ai_results s ON r.id=s.report AND s.verified<=?
                {where} ORDER BY r.symbol,r.due''', (now, symbol) if symbol else (now,)):
            if due>now:
                pending += 1
            elif ok is None:
                unverified += 1
            else:
                total += 1
                correct += ok
                counts[direction][0] += ok
                counts[direction][1] += 1
                if t>=free.get(pair,0):
                    free[pair] = due
                    independent += 1
                    hits += ok
    return dict(issued=pending+unverified+total,pending=pending,unverified=unverified,
                byDirection=[dict(direction=k,**_stats(*v)) for k,v in counts.items()],
                nonOverlapping=_stats(hits,independent),**_stats(correct,total))


def _report(row, now, *, detail=False):
    uid,raw,verified,price,actual,ok,source = row
    item = json.loads(raw)
    if not detail:
        # The larger original inputs are available on demand via ?id=.
        item.pop('analysis', None)
        item.pop('quality', None)
    result = dict(close=None,actual=None,verifiedAt=None,returnPct=None,
                  state='pending' if item['due']>now else 'unverified')
    if verified is not None and verified<=now and item['due']<=now:
        result.update(close=price,actual=actual,verifiedAt=verified,source=source,returnPct=100*(price/item['price']-1),
                      state='correct' if ok else 'wrong')
    return dict(item,id=uid,result=result)


def read(db, view, args, now):
    symbol = args.get('symbol')
    if symbol is not None and not storage.SYMBOL.fullmatch(symbol):
        raise ValueError('无效合约。')
    if view=='evaluation' and not set(args)-{'symbol'}:
        return _evaluation(db,symbol,now)
    if (view!='reports' or set(args)-{'symbol','before','limit','errors','id'}
            or 'id' in args and len(args)!=1 or args.get('errors','0') not in ('0','1')
            or any(not re.fullmatch('[1-9][0-9]{0,17}',args[k]) for k in ('before','limit','id') if k in args)):
        raise ValueError('报告查询参数无效。')
    limit = int(args.get('limit',20))
    if limit>50:
        raise ValueError('每页最多 50 份报告。')
    clauses, values = ['1'], []
    order = 's.report' if args.get('errors')=='1' and not symbol else 'r.id'
    for key, cond in [('id','r.id=?'),('symbol','r.symbol=?'),('before',order+'<?')]:
        if key in args:
            clauses.append(cond)
            values.append(args[key])
    if args.get('errors')=='1':
        clauses.append('s.correct=0 AND s.verified<=?')
        values.append(now)
    rows = []
    if _ready(db):
        rows = db.execute(f'''SELECT r.id,r.payload,s.verified,s.close,s.actual,s.correct,s.source FROM ai_reports r
            LEFT JOIN ai_results s ON s.report=r.id WHERE {' AND '.join(clauses)} ORDER BY {order} DESC LIMIT ?''',
                          (*values,limit+1)).fetchall()
    if 'id' in args:
        if not rows:
            raise FileNotFoundError
        return _report(rows[0],now,detail=True)
    return dict(items=[_report(r,now) for r in rows[:limit]],now=now,
                next=rows[limit-1][0] if len(rows)>limit else None)
