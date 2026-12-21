"""One revocable research credential on the Web-only volume, never in market snapshots."""

import hashlib
import json
import os
import re
import secrets
import stat
import threading

from atomic_file import write_atomic


TOKEN = re.compile(r'mdh_[A-Za-z0-9_-]{43}')


class Access:
    def __init__(self, sessions):
        self.sessions = sessions
        self.path = sessions.folder/'analyst.json'
        self.lock = threading.Lock()

    def _read(self, host):
        credentials = self.sessions.credentials()
        if not credentials or credentials[2]:
            return None
        try:
            if self.path.is_symlink():
                return None
            with self.path.open('rb') as fd:
                meta = os.fstat(fd.fileno())
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                        or meta.st_mode & 0o077 or meta.st_size > 1024):
                    return None
                item = json.load(fd)
            if (item['host'] == host and item['generation'] == credentials[0].hex()
                    and type(item['createdAt']) is int and re.fullmatch('[0-9a-f]{64}', item['digest'])):
                return item
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            return None

    def valid(self, host, authorization):
        token = authorization.removeprefix('Bearer ')
        if token == authorization or not TOKEN.fullmatch(token):
            return False
        with self.lock:
            record = self._read(host)
            return bool(record and secrets.compare_digest(record['digest'], hashlib.sha256(token.encode()).hexdigest()))

    def manage(self, host, now, body=None):
        with self.lock:
            if body is None:
                record = self._read(host)
                return dict(configured=bool(record), createdAt=record and record['createdAt'])
            if set(body) != {'action'} or body['action'] not in ('rotate', 'revoke'):
                raise ValueError('无效的研究凭据操作。')
            if body['action'] == 'revoke':
                write_atomic(self.path, '{}')
                return dict(configured=False, createdAt=None)
            credentials = self.sessions.credentials()
            if not credentials or credentials[2]:
                raise ValueError('请先配置管理员。')
            token = 'mdh_'+secrets.token_urlsafe(32)
            record = dict(generation=credentials[0].hex(), host=host, createdAt=now,
                          digest=hashlib.sha256(token.encode()).hexdigest())
            write_atomic(self.path, json.dumps(record))
            return dict(configured=True, createdAt=now, token=token)
