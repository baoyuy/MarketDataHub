"""Small gzip/JSON protocol over a host-verified SSH connection."""

import gzip
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT/'server-ssh.config'
SYMBOL = re.compile(r'[A-Z0-9]{1,32}USDT')
NAMES = re.compile(r'(?:predictions/\d{15}|reports/(?:\d{15}\.(?:15m|1h|4h|plan)|summary-[a-zA-Z0-9._-]+-\d+)|periods/(?:daily|weekly)-\d{4}-\d{2}-\d{2})\.json')


class HostError(RuntimeError):
    pass


def rpc(payload):
    command = ['ssh', '-F', str(CONFIG), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
               '-o', 'ControlMaster=auto', '-o', 'ControlPersist=90', '-o', 'ControlPath=~/.ssh/mdh-%C',
               'herdr-kr', 'cd market-data-hub && if test -f compose.yaml; then '
               'exec docker compose exec -T collector python3 -B bridge.py; else exec python3 -B bridge.py; fi']
    body = gzip.compress(json.dumps(payload, separators=(',', ':')).encode(), compresslevel=1)
    reply = subprocess.run(command, input=body, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=9)
    if reply.returncode:
        reason = reply.stderr.decode(errors='replace').strip()
        if 'host key' in reason.lower() or 'identification has changed' in reason.lower():
            raise HostError('SSH 主机身份未通过验证，停止读取和同步')
        raise OSError(reason[-300:] or 'MarketDataHub SSH service unavailable')
    result = json.loads(gzip.decompress(reply.stdout))
    if 'error' in result:
        raise ValueError(result['error'])
    return result


def digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def manifest(folder):
    result = {}
    for group in ('predictions', 'reports', 'periods'):
        for path in (folder/group).glob('*.json'):
            name = f'{group}/{path.name}'
            if NAMES.fullmatch(name):
                result[name] = digest(json.loads(path.read_bytes()))
    return result


def check_record(symbol, name, payload):
    if not SYMBOL.fullmatch(symbol) or not NAMES.fullmatch(name) or payload['symbol'] != symbol:
        raise ValueError('不匹配的预测或验证文件')
    if name.startswith('predictions/'):
        if (name != f"predictions/{payload['snapshotMs']:015d}.json" or payload['primary'] != '1h' or
                set(payload['horizons']) != {'15m', '1h', '4h'} or not re.fullmatch('[a-zA-Z0-9._-]+', payload['version'])):
            raise ValueError('预测记录标识或版本不匹配')
        for item in payload['horizons'].values():
            if not (item['lower'] < payload['price'] < item['upper'] and item['dueMs'] > payload['snapshotMs']
                    and item['direction'] in ('上涨', '下跌', '震荡')):
                raise ValueError('预测边界或方向无效')


def sync(folder, save, current=None):
    symbol = folder.name
    known = manifest(folder)
    upload = {}
    if current:
        name = f"predictions/{current['snapshotMs']:015d}.json"
        if known.get(name) != digest(current):
            raise ValueError('本地预测与原始存档冲突')
        upload[name] = current
    for _ in range(2):
        response = rpc(dict(action='sync', symbol=symbol, known=known, upload=upload))
        if not response['missing']:
            break
        upload = {}
        for name in response['missing']:
            if name not in known or not name.startswith('predictions/'):
                raise ValueError('非法同步请求')
            upload[name] = json.loads((folder/name).read_bytes())
    if response['missing']:
        raise ValueError('正式预测仍待上传')
    for name, payload in response['files'].items():
        check_record(symbol, name, payload)
        path = folder/name
        if name.startswith('periods/'):
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8') as output:
                json.dump(payload, output, ensure_ascii=False, allow_nan=False)
            Path(output.name).replace(path)
        else:
            save(path, payload)
    return dict(state='synced', downloaded=len(response['files']), forecasts=response['forecasts'],
                verifier=response.get('verifier'))
