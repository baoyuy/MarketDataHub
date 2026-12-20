"""Bounded operator telemetry and collector-owned backup work. Web never opens the backup disk."""

import json
import logging
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import archive_metrics
import backup
import capacity
import pressure
import cold_storage
import scrub
import storage
from storage import DATA, database, now_ms, put


MODES = (*backup.MODES, 'manual')
LABEL = dict(full='全量备份', incremental='增量备份', verify='校验快照', drill='恢复演练', manual='仅手动')


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS ops_log(
            id INTEGER PRIMARY KEY, service TEXT, level TEXT, updated INTEGER, message TEXT);
        CREATE TABLE IF NOT EXISTS backup_jobs(
            id INTEGER PRIMARY KEY, operation TEXT, snapshot TEXT, state TEXT, updated INTEGER, message TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS active_backup ON backup_jobs((1)) WHERE state IN ('pending','running');
        CREATE INDEX IF NOT EXISTS checked_backup ON backup_jobs(operation,id DESC) WHERE state='done';
    ''')


def _ready(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='ops_log'").fetchone()


def log(db, service, level, stamp, message):
    # Only fixed descriptions and counts, never exchange responses, paths,
    # environment values, arbitrary exception text or host / Docker logs.
    db.execute('INSERT INTO ops_log VALUES(NULL,?,?,?,?)', (service, level, stamp, message))
    db.execute('DELETE FROM ops_log WHERE id<=(SELECT max(id)-500 FROM ops_log)')


def _latest(db, name):
    row = db.execute("SELECT updated,payload FROM latest WHERE symbol='' AND name=?", (name,)).fetchone()
    return (row[0],json.loads(row[1])) if row else (None,{})


def _mode(db, default):
    row = db.execute("SELECT value FROM settings WHERE key='backup_mode'").fetchone()
    return row[0] if row else default


def inventory(db, root, directory, now):
    """Only called by the collector. Publish a path-free inventory to the Web reader."""
    snapshots, configured = [], False
    if directory:
        try:
            parent = backup._backup_dir(root, directory)
            if os.access(parent, os.W_OK | os.X_OK):
                snapshots = backup.list_snapshots(parent)
                configured = True
        except (ValueError, OSError):
            pass
    default = os.environ.get('MDH_BACKUP_MODE', 'full') if directory else 'manual'
    with db:
        put(db, '', 'backup_inventory', now, dict(configured=configured, snapshots=snapshots, default=default
                                                 if default in MODES else 'manual'))


def _backup(db, now):
    updated, info = _latest(db, 'backup_inventory')
    configured = bool(info.get('configured') and -5000 <= now-updated < 90_000)
    jobs = [dict(id=i, operation=op, snapshot=s, state=state, updated=t, message=m) for i,op,s,state,t,m in
            db.execute('SELECT * FROM backup_jobs ORDER BY id DESC LIMIT 20')]
    return dict(configured=configured, mode=_mode(db, info.get('default','manual')),
                snapshots=info.get('snapshots',[]), jobs=jobs)


def backup_summary(db, root, now=None):
    """Separate publication, coverage and successful independent checks.

    Rechecking an old snapshot does not protect any newer data. The daily
    scheduler can also finish *recognizing* an interrupted job after a newer
    manual backup, so compare recovery boundaries independently of completion.
    """
    now = now_ms() if now is None else now
    saved = backup.status(root, now)

    def valid_cutoff(cutoff, finished):
        if type(cutoff) is int and type(finished) is int and 0 < cutoff <= finished <= now:
            return cutoff

    cutoff = valid_cutoff(saved.get('cutoff'), saved.get('lastSuccess'))
    name = saved.get('scheduledDay') if cutoff else None
    saved.update(lastVerified=None, lastDrill=None, verifiedSnapshot=None, drillSnapshot=None)
    guidance = []
    if saved['state'] == 'error':
        guidance.append('定时备份异常，请核对备份盘、剩余空间和任务日志。')
    if _ready(db):
        stamp, manual = _latest(db, 'manual_backup')
        if stamp and stamp > (saved.get('lastSuccess') or 0):
            saved.update(lastSuccess=stamp, manual=True)
        alternate = valid_cutoff(manual.get('cutoff'), stamp)
        if alternate and alternate > (cutoff or 0):
            cutoff, name = alternate, manual.get('name')
        for action, time_key, name_key in (('verify','lastVerified','verifiedSnapshot'),
                                          ('drill','lastDrill','drillSnapshot')):
            row = db.execute("""SELECT updated,snapshot FROM backup_jobs WHERE state='done' AND operation=?
                                ORDER BY id DESC LIMIT 1""", (action,)).fetchone()
            if row:
                saved[time_key], saved[name_key] = row
        last = db.execute("""SELECT state,operation FROM backup_jobs WHERE state IN ('done','error')
                             ORDER BY id DESC LIMIT 1""").fetchone()
        if last and last[0] == 'error':
            guidance.append(f'最近一次{LABEL[last[1]]}未完成，请保留原件，核查快照、空间和采集器日志后重试。')
        active = db.execute("SELECT operation FROM backup_jobs WHERE state IN ('pending','running')").fetchone()
        if active:
            saved['activeJob'] = LABEL[active[0]]
    if not cutoff:
        guidance.append('暂无可证明的数据截止时间，请创建并核验新快照。')
    elif now-cutoff > 2*storage.DAY:
        guidance.append('距快照数据截止已超过 48 小时，建议先补做备份。')
    saved.update(cutoff=cutoff, recoverySnapshot=name, unprotectedMs=now-cutoff if cutoff else None,
                 guidance=''.join(guidance))
    return saved


def change(db, args, now):
    """Caller holds BEGIN IMMEDIATE, serializing mode changes and double clicks."""
    if not isinstance(args, dict) or not _ready(db):
        raise ValueError('备份请求无效。')
    if args == {'action':'scrub'}:
        scrub.request(db, now)
        log(db,'归档巡检','info',now,'已申请巡检在线分片')
        return {'ok':True}
    info = _backup(db, now)
    if not info['configured']:
        raise ValueError('请检查采集器与独立备份目录。')
    if any(j['state'] in ('pending','running') for j in info['jobs']):
        raise ValueError('已有任务在执行，请稍后重试。')
    action, name = args.get('action'), args.get('snapshot')
    if action == 'schedule' and set(args) == {'action','mode'} and args['mode'] in MODES:
        db.execute("INSERT OR REPLACE INTO settings VALUES('backup_mode',?)", (args['mode'],))
        log(db,'备份','info',now,'切换计划：'+LABEL[args['mode']])
    elif ((action in backup.MODES and set(args) == {'action'}) or
          (action in ('verify','drill') and set(args) == {'action','snapshot'} and isinstance(name,str)
           and backup.SNAPSHOT_NAME.fullmatch(name) and any(s['name']==name for s in info['snapshots']))):
        db.execute("INSERT INTO backup_jobs VALUES(NULL,?,?,'pending',?,'')", (action, name, now))
        log(db,'备份','info',now,LABEL[action]+'已排队')
    else:
        raise ValueError('请选择可用的快照和操作。')
    return {'ok':True}


def recover(db, now):
    # A snapshot can itself contain the job creating it. Restoring a volume
    # must never replay a command from a different machine or a previous boot.
    with db:
        if db.execute("""UPDATE backup_jobs SET state='error',updated=?,message='采集器重启，结果待核对'
                         WHERE state IN ('pending','running')""", (now,)).rowcount:
            log(db,'备份','warn',now,'任务中断，请先核对快照再重试')
        db.execute("DELETE FROM latest WHERE symbol='' AND name='backup_inventory'")


def _commit(db, stop, write):
    # The file operation may already have published a snapshot. On contention
    # retry only the short bookkeeping transaction, never the disk operation.
    while True:
        try:
            with db:
                write()
            return
        except sqlite3.OperationalError:
            db.rollback()
            logging.exception('backup status transaction delayed')
            if stop.wait(1):
                return


def execute_one(db, root, directory, stop):
    row = db.execute("SELECT id,operation,snapshot FROM backup_jobs WHERE state='pending'").fetchone()
    if not row:
        return False
    job, action, name = row
    with db:
        if not db.execute("UPDATE backup_jobs SET state='running',updated=? WHERE id=? AND state='pending'",
                          (now_ms(),job)).rowcount:
            return False
    try:
        result = backup.execute(root,directory,action,name,stop)
        state, name, message = 'done', result['name'], '已核验归档 %d 条' % result['rows']
    except Exception:
        logging.exception('manual backup job failed')
        state, message = 'error', '未完成，请检查快照、空间和采集器日志'
    now = now_ms()
    def finish():
        db.execute('UPDATE backup_jobs SET state=?,snapshot=?,updated=?,message=? WHERE id=?',
                   (state,name,now,message,job))
        if state == 'done' and action in backup.MODES:
            put(db, '', 'manual_backup', now, dict(name=name, cutoff=result.get('cutoff')))
        log(db, '备份', 'info' if state=='done' else 'error', now, LABEL[action]+'：'+message)
    _commit(db, stop, finish)
    return True


def run(stop):
    directory = os.environ.get('MDH_BACKUP_DIR')
    with closing(database()) as db:
        _commit(db, stop, lambda: recover(db, now_ms()))
        refreshed = 0

        def poll():
            nonlocal refreshed
            # Serialize manual actions and the daily scheduler. No SQL lock is
            # held while walking, copying or verifying the backup disk.
            if execute_one(db,DATA,directory,stop) or now_ms()-refreshed >= 30_000:
                inventory(db,DATA,directory,now_ms())
                refreshed = now_ms()
            return _mode(db, os.environ.get('MDH_BACKUP_MODE','full'))

        backup.run(stop, mode_provider=poll)


def _services(db, root, now):
    result = []

    def service(name, stamp, ttl, detail, state='ok'):
        if not stamp:
            state, detail = 'idle', '暂无记录'
        elif not -5000 <= now-stamp <= ttl*1000:
            state, detail = 'error', '心跳过期，检查服务状态'
        result.append(dict(name=name, state=state, updated=stamp, detail=detail))

    stamp, collector = _latest(db, 'collector')
    protected = stamp and -5000 <= now-stamp <= 30_000 and collector.get('diskLevel') == 3
    pulse = collector.get('ingest',{})
    failures, pause = len(collector.get('failed',[])), collector.get('restBackoff',0)
    service('采集调度', stamp, 30, f'失败 {failures} 项 · 限流等待 {pause} 秒', 'warn' if failures or pause else 'ok')
    service('REST 时钟', _latest(db,'clock')[0], 90, '最近一次交易所校时')
    if pulse.get('enabled'):
        service('实时接收', pulse.get('read') or stamp, 20,
                f"缓冲 {pulse.get('waiting',0)} 条 · 重启 {pulse.get('restarts',0)} 次",
                'error' if pulse.get('stalled') else 'warn' if pulse.get('blocked') else 'ok')
    else:
        service('实时接收', None, 20, '')
    stamp, data = _latest(db,'archive')
    service('队列归档',stamp,30, '写入受阻' if data.get('error') else f"上批写入 {data.get('lastBatchRows',0)} 条",
            'error' if data.get('error') else 'ok')
    stamp, data = _latest(db,'compaction')
    state = data.get('state')
    service('分片合并',stamp,180, {'working':'合并或核对中','waiting':'等待维护锁','blocked':'合并受阻',
            'disabled':'已停用'}.get(state,'等待候选分片'), 'error' if state=='blocked' else 'ok' if state=='working' else 'idle')
    stamp, data = _latest(db,'integrity')
    opened = data.get('streams',{}).get('open',0)
    service('连接巡检',stamp,90,f'未恢复连接 {opened} 条','warn' if opened else 'ok')
    unresolved = db.execute("SELECT count(*) FROM trade_gaps WHERE state='unavailable'").fetchone()[0]
    if protected:
        service('成交修补',_latest(db,'collector')[0],30,'磁盘保护暂停 · 空间恢复后继续','warn')
    else:
        service('成交修补',_latest(db,'recent_repair')[0],90,f'待复核区段 {unresolved} 个','warn' if unresolved else 'ok')
    try:
        verifier = json.loads((root/'verification.json').read_bytes())
        stamp, failures = verifier.get('time'), len(verifier.get('failed',[]))
        if type(stamp) is not int:
            stamp = None
    except (OSError,ValueError,TypeError,AttributeError):
        stamp, failures = None, 0
    service('预测核验',stamp,90,f'失败 {failures} 项','warn' if failures else 'ok')
    return result


def sample(db, root, now):
    """Take rates from a consistent queue + live manifest count. Merges don't change row totals."""
    stamp, prior = _latest(db, 'ops_sample')
    archive = storage.archive_status(db)
    pending, archived = archive['pendingRows'], archive['archivedRows']
    flow = dict(inRate=None, outRate=None, drainSeconds=None)
    if stamp and 1000 <= now-stamp <= 90_000:
        elapsed = (now-stamp)/1000
        written = archived-prior['archived']
        received = written+pending-prior['pending']
        if written >= 0 and received >= 0:
            flow.update(inRate=round(received/elapsed,2), outRate=round(written/elapsed,2))
            if written > received:
                flow['drainSeconds'] = math.ceil(pending*elapsed/(written-received))
    services = _services(db,root,now)
    states = {item['name']:item['state'] for item in services}
    saved = backup.status(root)
    last = db.execute('SELECT id,state FROM official_jobs ORDER BY updated DESC,id DESC LIMIT 1').fetchone()
    signature = list(last) if last else None
    pulse = _latest(db,'collector')[1].get('ingest',{})
    restarts = pulse.get('restarts',0)
    recovered = int(db.execute("SELECT value FROM settings WHERE key='trade_recovered'").fetchone()[0])
    with db:
        for item in services:
            state = item['state']
            before = prior.get('states',{}).get(item['name'])
            if before != state and (state in ('warn','error') or before in ('warn','error')):
                log(db,item['name'],state if state in ('warn','error') else 'info',now,
                    ('已恢复 · ' if state=='ok' else '')+item['detail'])
        if restarts > prior.get('restarts',0):
            log(db,'实时接收','warn',now,'管道重启，进程内累计 %d 次' % restarts)
        if saved['state'] != prior.get('daily','disabled'):
            text = dict(disabled='定时备份停用',working='定时备份开始',verified='定时备份已校验',error='定时备份异常')
            log(db,'备份','error' if saved['state']=='error' else 'info',now,text.get(saved['state'],'状态待核对'))
        if signature and signature != prior.get('official') and last[1] in ('done','error'):
            log(db,'日包核对','info' if last[1]=='done' else 'error',now,
                f'任务 #{last[0]} '+('已完成' if last[1]=='done' else '核对失败'))
        if recovered > prior.get('recovered',recovered):
            log(db,'成交修补','info',now,'补入聚合成交 %d 条' % (recovered-prior['recovered']))
        put(db,'','ops_sample',now,dict(archived=archived,pending=pending,flow=flow,states=states,
                                       restarts=restarts,daily=saved['state'],official=signature,recovered=recovered))


def status(db, root, now):
    root = Path(root)

    def size(name):
        try:
            return (root/name).stat().st_size
        except OSError:
            return 0

    files = dict(db=size(backup.DB), wal=size(backup.DB+'-wal'),
                 spool=size('stream-spool.sqlite3')+size('stream-spool.sqlite3-wal'))
    result = dict(updated=now, services=[], tiers=archive_metrics.tiers(db,now), files=files,
                  capacity=capacity.status(db,root,now), cold=cold_storage.status(db), scrub=scrub.status(db),
                  flow=dict(pending=0,inRate=None,outRate=None,drainSeconds=None),
                  backup=dict(configured=False,mode='manual',snapshots=[],jobs=[]), logs=[])
    beat, collector = _latest(db,'collector') if _ready(db) else (None,{})
    stats = result['capacity']
    stats['pressure'] = pressure.summary(stats['totalBytes'], stats['freeBytes'],
        collector.get('diskLevel') if beat and -5000 <= now-beat <= 30_000 else None)
    if not _ready(db):
        return result
    info = _backup(db,now)
    info['recovery'] = backup_summary(db,root,now)
    info['scheduledBusy'] = info['recovery']['state']=='working'
    result.update(backup=info,services=_services(db,root,now))
    result['logs'] = [dict(id=i,service=s,level=l,updated=t,message=m) for i,s,l,t,m in
                      db.execute('SELECT * FROM ops_log ORDER BY id DESC LIMIT 200')]
    stamp, prior = _latest(db,'ops_sample')
    pending = storage.archive_status(db)['pendingRows']
    if stamp and 0 <= now-stamp <= 60_000:
        result['flow'].update(prior['flow'])
        if prior['pending'] != pending and prior['pending'] and prior['flow']['drainSeconds']:
            result['flow']['drainSeconds'] = math.ceil(prior['flow']['drainSeconds']*pending/prior['pending'])
    result['flow']['pending'] = pending
    return result
