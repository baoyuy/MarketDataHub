"""Explicit, idempotent lab snapshots. Never accept metrics from the client."""

import hashlib
import json
import re

import lab
from storage import DAY


LIMIT = 200
MAX_BYTES = 1024*1024


def read(db, args):
    if args and (set(args) != {'id'} or not re.fullmatch('[1-9][0-9]{0,9}', args['id'])):
        raise ValueError('实验编号无效。')
    if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lab_experiments'").fetchone():
        if args:
            raise ValueError('未找到实验。')
        return dict(items=[], limit=LIMIT)
    if args:
        row = db.execute('''SELECT id,saved_ms,result FROM lab_experiments
            WHERE id=? AND length(CAST(result AS BLOB))<=?''', (int(args['id']), MAX_BYTES)).fetchone()
        if row is None:
            raise ValueError('未找到实验。')
        return dict(id=row[0], savedMs=row[1], result=json.loads(row[2]))
    rows = db.execute('''SELECT id,saved_ms,symbol,frame,mode,test_net,fingerprint FROM lab_experiments
        ORDER BY id DESC LIMIT ?''', (LIMIT,))
    return dict(items=[dict(id=i, savedMs=t, symbol=s, frame=f, mode=m, netPct=n, fingerprint=h)
                       for i, t, s, f, m, n, h in rows], limit=LIMIT)


def verify(db, payload, now):
    if (set(payload) != {'args', 'asOf', 'fingerprint'} or type(payload['asOf']) is not int
            or not 0 <= now-payload['asOf'] <= DAY or not isinstance(payload['fingerprint'], str)
            or not re.fullmatch('[a-f0-9]{64}', payload['fingerprint'])):
        raise ValueError('实验参数有误或结果已超过 24 小时，请重新回测。')
    result = lab.query(db, payload['args'], payload['asOf'])
    if not result['bars']:
        raise ValueError('没有可保存的已收盘行情。')
    if result['fingerprint'] != payload['fingerprint']:
        raise ValueError('行情或回测方法已变化，请重新回测再保存。')
    encoded = json.dumps(result, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(encoded.encode()) > MAX_BYTES:
        raise ValueError('实验快照过大，请缩短回测区间。')
    return result, encoded


def save(db, verified, now):
    # Caller starts BEGIN IMMEDIATE only after the expensive read/compute phase.
    result, encoded = verified
    # A rolling day and an explicit UTC date may resolve to the very same
    # input data. Retain the actual request and deduplicate only its retries.
    fingerprint = result['fingerprint']
    key = hashlib.sha256(json.dumps([fingerprint, result['asOf'], result['args']], sort_keys=True).encode()).hexdigest()
    prior = db.execute('SELECT id FROM lab_experiments WHERE snapshot_key=?', (key,)).fetchone()
    if prior:
        return dict(id=prior[0])
    if db.execute('SELECT count(*) FROM lab_experiments').fetchone()[0] >= LIMIT:
        raise ValueError('实验快照已达 200 份上限，既有记录会保留。')
    row = db.execute('''INSERT INTO lab_experiments(saved_ms,fingerprint,snapshot_key,symbol,frame,mode,test_net,result)
        VALUES(?,?,?,?,?,?,?,?)''', (now, fingerprint, key, result['symbol'], result['frame'], result['mode'],
                                     result['test']['netPct'], encoded))
    return dict(id=row.lastrowid)
