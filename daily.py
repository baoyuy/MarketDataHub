"""Immutable UTC research notes. Only the collector builds snapshots or sends notifications."""

import csv
import hashlib
import io
import json
import logging
import math
from contextlib import closing
from statistics import median

import capacity
import lab
import lab_factors
import notifier
import pressure
import storage
import warehouse
from history import _midnight
from lab_inputs import load_bars
from storage import DAY, MINUTE, event_day


METHOD = 'mdh-daily/2.0.0'
STEP = storage.WIDTH['5m']
SLOTS = DAY//STEP
MAX_DAYS = 90
MAX_PENDING = 8
MAX_BYTES = 256*1024
GRACE = 15*MINUTE
RETRY = 30*MINUTE


def initialize(db):
    # Keep mutable queue and delivery state out of the signed-off report.
    db.executescript('''
        CREATE TABLE IF NOT EXISTS daily_reports(
            day TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS daily_keep BEFORE INSERT ON daily_reports
            WHEN EXISTS(SELECT 1 FROM daily_reports WHERE day=NEW.day) BEGIN
            SELECT RAISE(ABORT, 'daily report already exists'); END;
        CREATE TRIGGER IF NOT EXISTS daily_readonly BEFORE UPDATE ON daily_reports BEGIN
            SELECT RAISE(ABORT, 'immutable daily report'); END;
        CREATE TRIGGER IF NOT EXISTS daily_permanent BEFORE DELETE ON daily_reports BEGIN
            SELECT RAISE(ABORT, 'immutable daily report'); END;
        CREATE TABLE IF NOT EXISTS daily_jobs(
            day TEXT PRIMARY KEY, automatic INTEGER NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL,
            due INTEGER NOT NULL, message TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS daily_delivery(
            day TEXT PRIMARY KEY, state TEXT NOT NULL, updated INTEGER NOT NULL) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS daily_outbox ON daily_delivery(state,day)
            WHERE state IN ('queued','sending');
    ''')


def _ready(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_delivery'").fetchone() is not None


def _enabled(db):
    return db.execute("SELECT value FROM settings WHERE key='daily_notify'").fetchone() == ('1',)


def _date(day, now, *, manual=False):
    earliest = event_day(now-MAX_DAYS*DAY) if manual else '2017-01-01'
    if not isinstance(day,str) or not earliest <= day < event_day(now):
        raise ValueError('只能补报最近 90 个完整 UTC 日。' if manual else '请选择已结束的 UTC 日期。')
    return _midnight(day)


def change(db, payload, now):
    """Web already holds a short writer transaction. Never compute or send here."""
    if not _ready(db) or not isinstance(payload,dict):
        raise ValueError('日报服务尚未就绪。')
    if set(payload) == {'action','enabled'} and payload['action'] == 'notify' and type(payload['enabled']) is bool:
        db.execute("INSERT OR REPLACE INTO settings VALUES('daily_notify',?)", (str(int(payload['enabled'])),))
        if not payload['enabled']:
            db.execute("UPDATE daily_delivery SET state='off',updated=? WHERE state IN ('queued','sending') AND state='queued'",(now,))
    elif set(payload) == {'action','day'} and payload['action'] == 'generate':
        day = payload['day']
        _date(day,now,manual=True)
        if db.execute('SELECT 1 FROM daily_reports WHERE day=?',(day,)).fetchone():
            raise ValueError('该日报已永久保存，不会覆盖。')
        if db.execute("SELECT 1 FROM daily_jobs WHERE day=? AND state='pending'",(day,)).fetchone():
            raise ValueError('该日已在生成队列中。')
        if db.execute("SELECT count(*) FROM daily_jobs WHERE state='pending'").fetchone()[0] >= MAX_PENDING:
            raise ValueError('日报任务已满，请等待现有任务完成。')
        db.execute("INSERT OR REPLACE INTO daily_jobs VALUES(?,0,'pending',0,?,'等待采集器生成')",(day,now))
    else:
        raise ValueError('日报操作参数无效。')
    return {'ok': True}


def _read(db, day):
    row = db.execute('''SELECT fingerprint, CASE WHEN length(CAST(payload AS BLOB))<=? THEN payload END
                        FROM daily_reports WHERE day=?''',(MAX_BYTES,day)).fetchone()
    if not row:
        return None
    key, raw = row
    if not isinstance(raw,str) or hashlib.sha256(raw.encode()).hexdigest() != key:
        raise ValueError('日报指纹校验失败，请检查备份。')
    data = json.loads(raw)
    if data.get('day') != day:
        raise ValueError('日报日期校验失败，请检查备份。')
    return dict(data, fingerprint=key)


def _csv(report):
    if not report:
        raise ValueError('所选日期尚未生成日报。')
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    meta = ('day','cutoff','method','fingerprint')
    fields = ('symbol','changePct','rangePct','turnover','oiPct','fundingPct','fundingTime','netFlow','largeNet',
              'longUsd','shortUsd','tradeMinutes','conflicts','bars')
    writer.writerow((*meta,*fields,'risk'))
    for row in report['rows']:
        writer.writerow([*(report[k] for k in meta),*(row[k] for k in fields),' / '.join(row['risk'])])
    return 'MarketDataHub-daily-'+report['day']+'.csv', 'text/csv; charset=utf-8', buf.getvalue().encode('utf-8-sig')


def query(db, args, now):
    if set(args)-{'day','format'} or args.get('format','json') not in ('json','csv'):
        raise ValueError('日报查询参数无效。')
    if 'day' in args:
        _date(args['day'],now)
    result = dict(ready=_ready(db),notify=False,channels=dict.fromkeys(notifier.PROVIDERS,'off'),
                  yesterday=event_day(now-DAY),earliest=event_day(now-MAX_DAYS*DAY),days=[],jobs=[],
                  delivery=None,report=None,official=None,paused=False)
    if result['ready']:
        result['days'] = [r[0] for r in db.execute('SELECT day FROM daily_reports WHERE day<=? ORDER BY day DESC LIMIT 90',
                                                  (result['yesterday'],))]
        day = args.get('day') or next(iter(result['days']),None)
        if day:
            result['report'] = _read(db,day)
            if result['report'] and args.get('format') != 'csv':
                # A 00:15 UTC snapshot normally predates the official daily
                # file. Keep current evidence outside the immutable payload.
                live = _official(db,day,result['report']['rows'],live=True)
                enabled = db.execute("SELECT value FROM settings WHERE key='official_auto'").fetchone() != ('0',)
                live.update(asOf=now,automatic=enabled)
                result['official'] = live
            state = db.execute('SELECT state FROM daily_delivery WHERE day=?',(day,)).fetchone()
            result['delivery'] = state[0] if state else None
        result['notify'] = _enabled(db)
        result['jobs'] = [dict(day=d,state=state,message=msg) for d,state,msg in db.execute(
            'SELECT day,state,message FROM daily_jobs ORDER BY day DESC LIMIT 91')]
        # The Web process only sees sanitized channel states published by alerts.evaluate.
        for name in ('alerts','collector'):
            try:
                info = storage.get(db,'',name,now,90_000)
            except (ValueError,TypeError):
                continue
            if not isinstance(info,dict):
                continue
            if name == 'alerts':
                for key in result['channels']:
                    if info.get(key) in ('off','invalid','ready'):
                        result['channels'][key] = info[key]
            else:
                result['paused'] = info.get('diskLevel') in (2,3)
    return _csv(result['report']) if args.get('format') == 'csv' else result


def _derivatives(db, symbol, start, end):
    fields = '''SELECT observed, CASE WHEN length(CAST(payload AS BLOB))<=4096 THEN CAST(payload AS BLOB) END
                FROM series WHERE symbol=? AND name=? AND '''
    oi = {t:lab_factors._decode(raw,symbol,lab_factors.OI,t,STEP) for t,raw in db.execute(
        fields+'observed IN (?,?)',(symbol,lab_factors.OI,start,end-STEP))}
    a,b = oi.get(start),oi.get(end-STEP)
    change = 100*(b-a)/a if a and b is not None else None
    rates = []
    settlements = db.execute(fields+'observed>=? AND observed<? ORDER BY observed LIMIT 97',
                             (symbol,lab_factors.FUNDING,start,end))
    for i,(t,raw) in enumerate(settlements):
        if i >= 96:
            return change,None,None  # Don't name an extreme from a truncated day.
        rate = lab_factors._decode(raw,symbol,lab_factors.FUNDING,t,STEP)
        if rate is not None:
            rates.append((100*rate,t))
    rate,stamp = max(rates,key=lambda r:(abs(r[0]),r[1]),default=(None,None))
    return change,rate,stamp


def _row(db, symbol, start, end, pairs):
    config = dict(start=start,end=end,mode='latest')
    bars = load_bars(db,config,symbol,'5m',hashlib.sha256()).bars
    # A signal has seven consecutive bars and one *subsequent* open-to-close
    # result; no window straddles a gap, symbol boundary or UTC midnight.
    for segment in lab._segments(bars,STEP):
        for i in range(lab.LOOKBACK+1,len(segment)):
            future = segment[i]
            move = (future.close-future.open)/future.open
            for samples,x in zip(pairs,lab._features(segment[i-lab.LOOKBACK-1:i])):
                if x is not None:
                    samples.append((x,move))
    change = turnover = spread = None
    if bars and bars[0].t == start and bars[-1].t == end-STEP:
        change = 100*(bars[-1].close-bars[0].open)/bars[0].open
    if len(bars) == SLOTS:
        spread = 100*(max(b.high for b in bars)-min(b.low for b in bars))/bars[0].open
        if all(b.quote is not None for b in bars):
            turnover = math.fsum(b.quote for b in bars)
    oi,rate,stamp = _derivatives(db,symbol,start,end)
    data = warehouse.features(db,symbol,start,end,DAY).get(start,{})
    large = data['largeBuys']-data['largeSells'] if data.get('tradeMinutes') else None
    risk = []
    if spread is not None and spread >= 10:
        risk.append('高振幅')
    if rate is not None and abs(rate) >= .05:
        risk.append('高费率')
    if oi is not None and abs(oi) >= 10:
        risk.append('持仓异动')
    if oi is not None and abs(oi) >= 2 and change is not None and oi*change < 0:
        risk.append('价仓背离')
    if data.get('conflicts'):
        risk.append('成交冲突')
    if len(bars) != SLOTS:
        risk.append('K 线缺口')
    return dict(symbol=symbol,changePct=change,turnover=turnover,rangePct=spread,oiPct=oi,fundingPct=rate,
                fundingTime=stamp,netFlow=data.get('cvd'),largeNet=large,longUsd=data.get('longUsd'),
                shortUsd=data.get('shortUsd'),tradeMinutes=data.get('tradeMinutes'),conflicts=data.get('conflicts'),
                bars=len(bars),risk=risk)


def _summary(rows):
    changes = [r['changePct'] for r in rows if r['changePct'] is not None]

    def total(*keys):
        values = [r[k] for r in rows for k in keys if r[k] is not None]
        return math.fsum(values) if values else None

    return dict(symbols=len(rows),valid=len(changes),up=sum(x>0 for x in changes) if changes else None,
                down=sum(x<0 for x in changes) if changes else None,flat=changes.count(0) if changes else None,
                medianPct=median(changes) if changes else None,turnover=total('turnover'),netFlow=total('netFlow'),
                largeNet=total('largeNet'),liquidations=total('longUsd','shortUsd'),
                turnoverSymbols=sum(r['turnover'] is not None for r in rows),
                tradeSymbols=sum(r['netFlow'] is not None for r in rows),
                forceSymbols=sum(r['longUsd'] is not None for r in rows))


def _official(db, day, rows, *, live=False):
    # Latest successful futures minute-file audit per symbol, not the sum of
    # repeated checks of the same official file. No audit is not "zero errors".
    audits = []
    for item in rows:
        job = db.execute('''SELECT j.checked,j.inserted,j.different,p.compared,p.matched,j.updated FROM official_jobs j
                            LEFT JOIN official_provenance p ON p.job=j.id AND p.realtime+p.backfill+p.unknown=j.checked
                            WHERE j.day=? AND j.symbol=?
                            AND j.market='futures' AND j.state='done' ORDER BY j.id DESC LIMIT 1''',
                         (day,item['symbol'])).fetchone()
        if job:
            audits.append(job)
    keys = ('checked','inserted','different','compared','matched')
    result = dict(officialSymbols=len(audits))
    for i,key in enumerate(keys):
        values = [job[i] for job in audits]
        result[key] = sum(values) if values and None not in values else None
    if live:
        result['updated'] = max((job[5] for job in audits if type(job[5]) is int),default=None)
        result['evidenceSymbols'] = sum(job[3] is not None for job in audits)
    return result


def _quality(db, day, start, now, rows):
    intake = capacity.intake(db,now,{'day':day})
    readings = [db.execute('''SELECT stamp,total,used FROM capacity_samples WHERE stamp BETWEEN ? AND ?
                              ORDER BY stamp DESC LIMIT 1''',(t-2*capacity.STEP,t)).fetchone() for t in (start,start+DAY)]
    a,b = readings
    delta = b[2]-a[2] if a and b and a[1] == b[1] else None
    bars = sum(r['bars'] for r in rows)
    expected = len(rows)*SLOTS
    index = warehouse.status(db,now)
    return dict(expected=expected,bars=bars,coveragePct=100*bars/expected if expected else None,
                **_official(db,day,rows),
                archiveRows=intake['rows'],archiveBytes=intake['bytes'],lateRows=intake['lateRows'],diskDelta=delta,
                diskStart=a[0] if a else None,diskEnd=b[0] if b else None,warehouse=index['state'],invalid=index['invalid'])


def _snapshot(db, day, cutoff):
    start = _date(day,cutoff)
    symbols = sorted(s for s in storage.watchlist(db,cutoff) if storage.SYMBOL.fullmatch(s))
    pairs = [[] for _ in lab.FACTOR_NAMES]
    rows = [_row(db,s,start,start+DAY,pairs) for s in symbols]
    if not any(r['bars'] or r['tradeMinutes'] or r['fundingPct'] is not None or r['oiPct'] is not None
               or r['longUsd'] is not None for r in rows):
        return None
    rows.sort(key=lambda r:(r['changePct'] is None,-(r['changePct'] or 0),r['symbol']))
    quality = _quality(db,day,start,cutoff,rows)
    warnings = []
    if quality['bars'] != quality['expected']:
        warnings.append('5 分钟 K 线不完整：涨跌需首尾齐全，振幅和成交额需全天完整。')
    if quality['warehouse'] != 'idle' or quality['invalid'] or any(r['tradeMinutes'] != 1440 for r in rows):
        warnings.append('成交与强平仅汇总入仓观测，建仓进度、未成交分钟或采集缺口均可能影响覆盖。')
    if any(r['conflicts'] for r in rows):
        warnings.append('同一成交 ID 存在来源冲突；净流取首次入仓版本，请在研究仓库复核。')
    try:
        prior = _read(db,event_day(start-DAY))
    except ValueError:
        prior = None
        warnings.append('前一日报校验失败；已停用跨日因子对照，请核查备份。')
    previous = {}
    if prior and prior['method'] == METHOD and sorted(r['symbol'] for r in prior['rows']) == symbols:
        previous = {f['name']:f['ic'] for f in prior['factors']}
    factors = []
    for name,samples in zip(lab.FACTOR_NAMES,pairs):
        ic,old = lab._factor(name,samples)['ic'],previous.get(name)
        factors.append(dict(name=name,n=len(samples),ic=ic,previousIc=old,deltaIc=ic-old if None not in (ic,old) else None))
    return dict(day=day,cutoff=cutoff,method=METHOD,summary=_summary(rows),rows=rows,factors=factors,
                quality=quality,warnings=warnings)


def _schedule(db, now):
    yesterday = event_day(now-DAY)
    if now % DAY < GRACE or db.execute('''SELECT 1 FROM daily_reports WHERE day=?1 UNION ALL
                                          SELECT 1 FROM daily_jobs WHERE day=?1 LIMIT 1''',(yesterday,)).fetchone():
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM daily_jobs WHERE day<?',(event_day(now-MAX_DAYS*DAY),))
        db.execute('''INSERT OR IGNORE INTO daily_jobs SELECT ?1,1,'pending',0,?2,'等待生成昨日日报'
                      WHERE NOT EXISTS(SELECT 1 FROM daily_reports WHERE day=?1)''',(yesterday,now))


def _defer(db, day, now, message, *, retry):
    with db:
        db.execute('''UPDATE daily_jobs SET state=?,attempts=attempts+1,due=?,message=?
                      WHERE day=? AND state='pending' ''', ('pending' if retry else 'error',now+RETRY,message,day))


def step(db, root, now=None):
    """Build at most one report. No network or table scans while holding a writer lock."""
    fixed_clock = now is not None
    now = now if fixed_clock else storage.now_ms()
    if pressure.level(root) >= 2 or db.execute('SELECT rows FROM queue_totals WHERE id=1').fetchone()[0] >= 50_000:
        return False
    _schedule(db,now)
    job = db.execute('''SELECT day,automatic,attempts FROM daily_jobs WHERE state='pending' AND due<=? AND day<?
                        ORDER BY automatic DESC,due,day LIMIT 1''',(now,event_day(now))).fetchone()
    if not job:
        return False
    day,automatic,attempts = job
    try:
        with db:
            db.execute('BEGIN')
            # Pin one consistent WAL view. Reading the prior job here also
            # rejects stale work claimed by another collector during restart.
            if not db.execute("SELECT 1 FROM daily_jobs WHERE day=? AND state='pending' AND attempts=?",
                              (day,attempts)).fetchone():
                return False
            cutoff = now if fixed_clock else storage.now_ms()
            start = _midnight(day)
            # Let the previous partition drain before freezing an automatic
            # report. Never wait on today's constantly moving high-water mark.
            pending = automatic and attempts < 12 and db.execute('''SELECT 1 FROM warehouse_groups
                WHERE day=? AND market='futures' AND kind IN ('aggTrade','forceOrder') AND through<horizon
                UNION ALL SELECT 1 FROM raw_events WHERE event_time>=? AND event_time<?
                  AND market='futures' AND kind IN ('aggTrade','forceOrder')
                UNION ALL SELECT 1 FROM warehouse_state WHERE seed IS NOT NULL AND EXISTS(
                  SELECT 1 FROM archive_parts WHERE day=? AND market='futures' AND kind IN ('aggTrade','forceOrder'))
                LIMIT 1''',(day,start,start+DAY,day)).fetchone()
            report = None if pending else _snapshot(db,day,cutoff)
        if not report:
            retry = bool(automatic and attempts < 12)
            reason = '等待昨日成交与强平入仓' if pending else '当天没有可用观测'
            _defer(db,day,now,reason+('，30 分钟后重试' if retry else '，请检查数据后补报'),retry=retry)
            return False
        raw = storage.encode(report)
        if len(raw.encode()) > MAX_BYTES:
            raise ValueError('日报过大。')
        key = hashlib.sha256(raw.encode()).hexdigest()
        with db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute("DELETE FROM daily_jobs WHERE day=? AND state='pending' AND attempts=?",(day,attempts)).rowcount:
                return False
            db.execute('INSERT INTO daily_reports VALUES(?,?,?)',(day,key,raw))
            send = automatic and _enabled(db) and day == event_day(cutoff-DAY)
            db.execute('INSERT INTO daily_delivery VALUES(?,?,?)',(day,'queued' if send else 'web',cutoff))
        return True
    except Exception:
        retry = attempts < 2
        _defer(db,day,now,'生成失败，稍后自动重试' if retry else '生成失败，请核查数据后补报',retry=retry)
        logging.exception('daily report deferred for %s',day)
        return False


def _text(report):
    summary, quality = report['summary'],report['quality']

    def fmt(value):
        return f'{value:,.2f}' if value is not None else '—'

    top = [f"{r['symbol']} {r['changePct']:+.2f}%" for r in report['rows'] if r['changePct'] is not None]
    return (f"MarketDataHub · {report['day']} UTC 日报\n"
            f"涨/平/跌 {summary['up'] if top else '—'} / {summary['flat'] if top else '—'} / {summary['down'] if top else '—'}"
            f" · 涨跌中位 {fmt(summary['medianPct'])}%\n"
            f"涨跌两端：{' / '.join([top[0],top[-1]] if len(top)>1 else top) or '—'}\n"
            f"已观测净流 {fmt(summary['netFlow'])} · 强平快照 {fmt(summary['liquidations'])} USDT\n"
            f"5 分钟覆盖 {fmt(quality['coveragePct'])}% · 详情与缺口请在研究日报中核对。")


def dispatch_one(db, now):
    """At most one attempt. The provider request runs outside every SQLite transaction."""
    row = db.execute('''SELECT day FROM daily_delivery WHERE state IN ('queued','sending')
                        AND (state='queued' OR updated<?) ORDER BY day LIMIT 1''',(now-5*MINUTE,)).fetchone()
    if not row:
        return
    day = row[0]
    with db:
        db.execute('BEGIN IMMEDIATE')
        state,updated = db.execute('SELECT state,updated FROM daily_delivery WHERE day=?',row).fetchone()
        if state == 'sending' and updated < now-5*MINUTE:
            db.execute("UPDATE daily_delivery SET state='failed',updated=? WHERE day=?",(now,day))
            return
        if state != 'queued':
            return
        active = _enabled(db) and day == event_day(now-DAY) and 0 <= now-updated < 60*MINUTE
        db.execute('UPDATE daily_delivery SET state=?,updated=? WHERE day=?',('sending' if active else 'off',now,day))
    if not active:
        return
    try:
        text = _text(_read(db,day))
        result = notifier.deliver(notifier.load()[1],text)
    except Exception:
        # Transport errors can include secrets. Never log them or persist a response body.
        result = 'failed'
    with db:
        db.execute("UPDATE daily_delivery SET state=?,updated=? WHERE day=? AND state='sending'",(result,now,day))


def run(stop):
    with closing(storage.database()) as db:
        while not stop.is_set():
            delay = 15
            try:
                if pressure.level(storage.DATA):
                    delay = 60
                step(db,storage.DATA)
                dispatch_one(db,storage.now_ms())
            except Exception:
                db.rollback()
                logging.error('daily worker delayed')
            stop.wait(delay)
