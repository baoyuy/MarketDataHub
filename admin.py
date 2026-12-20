"""Single administrator for the dashboard. Only the local CLI can provision an account."""

import argparse
import getpass
import hashlib
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections import deque
from pathlib import Path

from atomic_file import write_atomic


COOKIE = '__Host-mdh-admin'
LIFETIME = 12 * 3600
INITIAL_LIFETIME = 24 * 3600
ROUNDS = 600_000
RECORD = re.compile(rf'pbkdf2-sha256\${ROUNDS}\$([0-9a-f]{{32}})\$([0-9a-f]{{64}})\$([0-9]{{1,12}})\n?')


def admin_dir():
    return Path(os.environ.get('MDH_ADMIN_DIR', Path(__file__).resolve().parent/'.mdh-admin'))


def derive(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, ROUNDS)


def parse_record(text):
    match = RECORD.fullmatch(text)
    if not match:
        raise ValueError('管理员密码记录格式无效。')
    salt, digest, deadline = match.groups()
    return bytes.fromhex(salt), bytes.fromhex(digest), int(deadline)


def save_record(folder, record, *, create_only=False):
    parse_record(record)
    folder.mkdir(mode=0o700, exist_ok=True)
    try:
        write_atomic(folder/'password', record, create_only=create_only)
    except FileExistsError:
        raise ValueError('已配置管理员，不能重复初始化或覆盖导入。') from None


def set_password(folder, password, *, initial=False, allow_short=False):
    minimum = 8 if allow_short and not initial else 12
    if not minimum <= len(password) <= 128 or not password.strip() or '\n' in password or '\r' in password:
        raise ValueError(f'管理员密码须为 {minimum} 至 128 个字符，且不能全为空格或含换行。')
    if initial and not re.fullmatch(r'[A-Za-z0-9_-]{32}', password):
        raise ValueError('首次登录码须为随机生成的 32 个 URL 安全字符。')
    salt = secrets.token_bytes(16)
    deadline = int(time.time()) + INITIAL_LIFETIME if initial else 0
    record = f'pbkdf2-sha256${ROUNDS}${salt.hex()}${derive(password, salt).hex()}${deadline}\n'
    save_record(folder, record, create_only=initial)
    return salt


class Sessions:
    """Memory-only sessions, bound to the originating host and password generation."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.username = os.environ.get('MDH_ADMIN_USER', 'admin')
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', self.username):
            raise ValueError('管理员账号须为 1 至 64 位字母、数字、点、下划线或短横线。')
        self.active = {}
        self.failures = deque()
        self.lock = threading.Lock()
        self.verifying = threading.Lock()

    def credentials(self):
        # Check the same file descriptor we read. A password reset replaces the
        # file atomically and invalidates every session on its next request.
        try:
            with (self.folder/'password').open(encoding='ascii') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
                    return None
                return parse_record(source.read(256))
        except (OSError, ValueError):
            return None

    def login(self, username, password, new_password=None, *, host=''):
        if not self.verifying.acquire(blocking=False):
            return 429, None
        try:
            now = time.monotonic()
            while self.failures and now - self.failures[0] >= 60:
                self.failures.popleft()
            if len(self.failures) >= 6:
                return 429, None
            credentials = self.credentials()
            if not credentials:
                return 503, None
            salt, expected, deadline = credentials
            if deadline and time.time() >= deadline:
                return 410, None
            if bool(deadline) != (new_password is not None):
                return 400, None
            if not secrets.compare_digest(derive(password, salt), expected) or username != self.username:
                self.failures.append(now)
                return 401, None
            if deadline:
                if not isinstance(new_password, str) or new_password.strip() == password:
                    raise ValueError
                salt = set_password(self.folder, new_password)
            self.failures.clear()
            session = secrets.token_urlsafe(32)
            with self.lock:
                if len(self.active) >= 8:
                    self.active.pop(next(iter(self.active)))
                self.active[session] = (now + LIFETIME, salt, host)
            return 200, session
        finally:
            self.verifying.release()

    def valid(self, session, logout=False, *, host=''):
        with self.lock:
            record = self.active.get(session)
            if not record or record[2] != host:
                return False
            expires, salt, _ = record
            credentials = self.credentials()
            valid = bool(credentials and not credentials[2] and credentials[0] == salt and time.monotonic() < expires)
            if logout or not valid:
                del self.active[session]
            return valid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    reset = commands.add_parser('set-password')
    reset.add_argument('--allow-short-password', action='store_true',
                       help='Allow 8–11 characters for this local reset only; 12 or more recommended')
    commands.add_parser('init', help='Read a new, random 32-character activation code from stdin once')
    commands.add_parser('import-hash', help='Migrate an existing private password record from stdin once')
    args = parser.parse_args()
    folder = admin_dir()
    if args.command == 'import-hash':
        if sys.stdin.isatty():
            parser.error('请通过标准输入重定向原密码记录文件。')
        save_record(folder, sys.stdin.read(256), create_only=True)
        print('已导入管理员密码记录。')
    elif args.command == 'init':
        if sys.stdin.isatty():
            parser.error('请通过标准输入提供 24 个随机字节的 URL 安全 Base64 编码。')
        set_password(folder, sys.stdin.read(36).rstrip('\r\n'), initial=True)
        print('首次登录须设置密码，首次登录码 24 小时内有效。')
    else:
        if sys.stdin.isatty():
            password = getpass.getpass('新的管理员密码：')
            if password != getpass.getpass('再次输入：'):
                parser.error('两次密码不一致。')
        else:
            password = sys.stdin.read(132).rstrip('\r\n')
        set_password(folder, password, allow_short=args.allow_short_password)
        print('已设置唯一管理员的密码。')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
    except (ValueError, OSError) as error:
        sys.exit(str(error))
