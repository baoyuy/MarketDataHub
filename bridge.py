"""One request per authenticated SSH command. No listening port or trading credentials."""

import gzip
import json
import os
import sys

from storage import DATA, DAY, database, encode, get, now_ms, snapshot, watchlist
from analyze import store
from hub_client import NAMES, SYMBOL, check_record, digest, manifest


def synchronize(folder, request):
    known = request['known']
    if any(not NAMES.fullmatch(name) for name in known):
        raise ValueError('非法清单')
    for name, payload in request['upload'].items():
        if not name.startswith('predictions/') or known.get(name) != digest(payload):
            raise ValueError('只接收校验一致的正式预测，不导入本地验证结果')
        check_record(folder.name, name, payload)
        store(folder/name, payload)
    catalog = manifest(folder)
    missing = [name for name in known if name.startswith('predictions/') and name not in catalog]
    files = {}
    for name, checksum in catalog.items():
        if known.get(name) == checksum:
            continue
        if name in known and not name.startswith('periods/'):
            raise ValueError(f'{name} 两端记录不一致，禁止覆盖')
        files[name] = json.loads((folder/name).read_bytes())
    return dict(files=files, missing=missing, forecasts=sum(name.startswith('predictions/') for name in catalog))


def dispatch(request):
    symbol = request['symbol']
    if not SYMBOL.fullmatch(symbol):
        raise ValueError('合约名错误')
    now = now_ms()
    if request['action'] == 'sync':
        response = synchronize(DATA/'klines'/symbol, request)
        heartbeat = DATA/'verification.json'
        status = json.loads(heartbeat.read_bytes()) if heartbeat.exists() else {}
        response['verifier'] = ('active' if -5000 <= now-status.get('time', 0) < 90000 and
                                symbol not in status.get('failed', []) else 'check service')
        return response
    if request['action'] != 'snapshot':
        raise ValueError('未知操作')
    db = database()
    get(db, '', 'collector', now, 30000)
    if symbol not in watchlist(db, now) and request.get('subscribe'):
        get(db, symbol, 'market', now, 900000)
        with db:
            db.execute('INSERT OR REPLACE INTO watch VALUES(?,?)', (symbol, now+DAY))
    db.execute('BEGIN')
    return dict(data=snapshot(db, symbol, now))


if __name__ == '__main__':
    os.umask(0o077)
    try:
        with gzip.GzipFile(fileobj=sys.stdin.buffer) as compressed:
            request = json.loads(compressed.read(16*1024*1024))
        result = dispatch(request)
    except (OSError, KeyError, TypeError, ValueError, IndexError) as error:
        result = dict(error=str(error))
    sys.stdout.buffer.write(gzip.compress(encode(result).encode(), compresslevel=1))
