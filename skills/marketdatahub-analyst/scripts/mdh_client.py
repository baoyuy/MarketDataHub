"""Small non-browser client. Never follow redirects or use an administrator session."""

import getpass
import http.client
import json
import os
import re
import stat
import tempfile
import warnings
from pathlib import Path
from urllib.parse import urlencode, urlsplit


VIEWS = {'market', 'snapshot', 'candles', 'history', 'quality', 'orderflow', 'depth', 'derivatives',
         'features', 'backtest', 'reports', 'evaluation', 'manifest', 'part'}
LOOPBACK = {'localhost', '127.0.0.1', '::1'}


def origin(text):
    if not isinstance(text, str) or not re.fullmatch(r'https?://(?:[a-zA-Z0-9.-]{1,253}|\[::1\])(?::[0-9]{1,5})?/?', text):
        raise ValueError('只填 HTTPS 来源（如 https://hub.example），不含路径、凭据或参数。')
    url = urlsplit(text)
    if not url.hostname or url.port == 0 or url.scheme != 'https' and url.hostname not in LOOPBACK:
        raise ValueError('只允许 HTTPS，HTTP 仅限本机回环地址。')
    default = 443 if url.scheme == 'https' else 80
    host = '[::1]' if url.hostname == '::1' else url.hostname
    return url.scheme+'://'+host+(f':{url.port}' if url.port and url.port != default else '')


def private(path, limit=1024):
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as fd:
        meta = os.fstat(fd.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid() or meta.st_mode & 0o077
                or meta.st_size > limit):
            raise ValueError('本机文件需为当前用户私有的普通文件（权限 0600），且未超出大小限制。')
        data = fd.read(limit+1)
    if len(data) > limit:
        raise ValueError('本机文件过大。')
    return json.loads(data)


def save(path, data, *, replace=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise ValueError('请使用本人所有、他人不可写的独立目录。')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fd:
        try:
            fd.write(json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
            fd.flush()
            os.fsync(fd.fileno())
            if replace:
                os.replace(fd.name, path)
            else:
                os.link(fd.name, path)
        finally:
            Path(fd.name).unlink(missing_ok=True)


def config_path():
    return Path(os.environ.get('MDH_ANALYST_CONFIG', '~/.config/marketdatahub/analyst.json')).expanduser()


def configure(address):
    address = origin(address)
    path = config_path()
    if os.path.lexists(path):
        load()  # Don't replace unrelated files or write through a link.
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            token = getpass.getpass('粘贴研究凭据（输入不可见）：').strip()
        except (getpass.GetPassWarning, EOFError):
            raise ValueError('请本人在交互式终端执行配置，不要把凭据写入命令或对话。') from None
    client = Client(address, token)
    client.get('evaluation')
    save(path, dict(origin=address, token=token), replace=True)
    return dict(configured=True, origin=address)


def load():
    try:
        conf = private(config_path())
    except FileNotFoundError:
        raise ValueError('尚未绑定，在本机终端执行 mdh.py configure https://你的域名。') from None
    if not isinstance(conf, dict) or conf.keys() != {'origin', 'token'}:
        raise ValueError('本机配置格式错误。')
    return Client(conf['origin'], conf['token'])


class Client:
    def __init__(self, address, token):
        self.origin = origin(address)
        if not isinstance(token, str) or not re.fullmatch('mdh_[A-Za-z0-9_-]{43}', token):
            raise ValueError('研究凭据格式不正确。')
        self._token = token

    def get(self, view, params=None, *, binary=False):
        if view not in VIEWS or binary != (view == 'part'):
            raise ValueError('不支持的查询。')
        return self._request(view+('?' + urlencode(params) if params else ''), binary=binary)

    def publish(self, draft):
        return self._request('reports', body=json.dumps(draft, ensure_ascii=False, allow_nan=False).encode())

    def _request(self, path, *, binary=False, body=None):
        url = urlsplit(self.origin)
        connection = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
        conn = connection(url.hostname, url.port, timeout=45)
        mime = 'application/octet-stream' if binary else 'application/json'
        headers = {'Authorization': 'Bearer '+self._token, 'Accept': mime}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        try:
            conn.request('GET' if body is None else 'POST', '/api/ai/'+path, body, headers)
            with conn.getresponse() as res:
                if res.status != 200:
                    message = {401: '凭据无效或已撤销，请重新绑定。', 403: '请核对配置的域名和权限。',
                               404: '研究接口、报告或分片不存在，请确认服务端已更新。',
                               503: '研究服务暂不可用，请稍后重试。'}.get(res.status, '请求被拒绝，不跟随跳转。')
                    if res.status == 400 and res.headers.get_content_type() == 'application/json':
                        error = json.loads(res.read(2048)).get('error')
                        if (isinstance(error, str) and error.isprintable() and len(error) <= 256
                                and self._token not in error):
                            message = error
                    raise ValueError(f'HTTP {res.status}：{message}')
                maximum = (24 if binary else 8)*1024**2
                if res.headers.get_content_type() != mime:
                    raise ValueError('响应类型错误，请核对服务地址。')
                data = res.read(maximum+1)
                if len(data)>maximum or res.getheader('Content-Length') not in (None, str(len(data))):
                    raise ValueError('响应不完整或过大。')
                if binary:
                    return data
                result = json.loads(data)
                if not isinstance(result,dict):
                    raise ValueError('研究接口未返回对象。')
                return result
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeError):
            raise ValueError('研究服务连接或响应异常，若发布中断可重试同一草稿。') from None
        finally:
            conn.close()
