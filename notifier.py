"""Opt-in text notifications. Only the collector can access the mounted secrets."""

import http.client
import json
import os
import re
import stat
from pathlib import Path


CONFIG = Path('/run/secrets/mdh-notifications.json')
PROVIDERS = ('telegram', 'wecom', 'feishu')
UUID = r'[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}'


def _valid(name, item):
    if not isinstance(item, dict) or not all(isinstance(v, str) for v in item.values()):
        return False
    if name == 'telegram':
        return (set(item) == {'token', 'chat_id'} and re.fullmatch(r'\d{5,16}:[a-zA-Z0-9_-]{20,80}', item['token'], re.ASCII)
                and re.fullmatch(r'-?[1-9][0-9]{0,19}', item['chat_id']))
    return set(item) == {'key'} and re.fullmatch(UUID, item['key'])


def load():
    """Return public states separately from private configuration. Never report file contents."""
    states = dict.fromkeys(PROVIDERS, 'off')
    try:
        raw = os.environ.get('MDH_NOTIFY_JSON')
        if raw is None:
            with open(CONFIG, 'rb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
                meta = os.fstat(source.fileno())
                if (not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o037 or meta.st_uid not in (0, os.geteuid())):
                    raise ValueError
                raw = source.read(4097)
        if len(raw) > 4096:
            raise ValueError
        config = json.loads(raw)
        if not isinstance(config, dict) or set(config)-set(PROVIDERS):
            raise ValueError
    except FileNotFoundError:
        return states, {}
    except (OSError, ValueError, RecursionError):
        return dict.fromkeys(PROVIDERS, 'invalid'), {}
    private = {}
    for name, item in config.items():
        if _valid(name, item):
            states[name] = 'ready'
            private[name] = item
        else:
            states[name] = 'invalid'
    return states, private


def _post(name, item, text):
    if name == 'telegram':
        host, path = 'api.telegram.org', '/bot'+item['token']+'/sendMessage'
        body = {'chat_id': item['chat_id'], 'text': text}
    elif name == 'wecom':
        host, path = 'qyapi.weixin.qq.com', '/cgi-bin/webhook/send?key='+item['key']
        body = {'msgtype': 'text', 'text': {'content': text}}
    else:
        host, path = 'open.feishu.cn', '/open-apis/bot/v2/hook/'+item['key']
        body = {'msg_type': 'text', 'content': {'text': text}}
    # HTTPSConnection does not follow redirects. Never include a response,
    # exception or request URL in logs: the path itself contains the key.
    client = http.client.HTTPSConnection(host, timeout=4)
    try:
        client.request('POST', path, json.dumps(body, ensure_ascii=False).encode('utf-8'),
                       {'Content-Type': 'application/json; charset=utf-8'})
        with client.getresponse() as response:
            if response.status != 200:
                return False
            raw = response.read(16385)
            if len(raw) > 16384:
                return False
            result = json.loads(raw)
            if name == 'telegram':
                return result.get('ok') is True
            code = result.get('errcode' if name == 'wecom' else 'code')
            return type(code) is int and code == 0
    finally:
        client.close()


def deliver(private, text):
    if not private:
        return 'off'
    sent = 0
    for name, item in private.items():
        try:
            if name in PROVIDERS and _valid(name, item) and _post(name, item, text):
                sent += 1
        except Exception:
            # Intentionally sanitize all transport, protocol and parsing errors.
            continue
    return 'sent' if sent == len(private) else 'partial' if sent else 'failed'
