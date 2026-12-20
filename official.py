"""Bounded, checksum-verified reads from Binance's public daily files only."""

import atexit
import hashlib
import io
import re
import shutil
import stat
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from bisect import bisect_left
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.error import HTTPError

from storage import DAY, MINUTE, SYMBOL


HOST = 'data.binance.vision'
MAX_DOWNLOAD = 512 * 1024**2
MAX_CSV = 2 * 1024**3
MAX_TRADES = 25_000_000
INDEX_ROWS = 1024
MAX_INDEX = 512 * 1024**2
MAX_ID = 2**63-1
RESERVE = 1024**3
NUMBER = re.compile(r'[0-9]{1,24}(?:\.[0-9]{1,24})?')
_lock = threading.Lock()
_cached = None


def _check(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError('已停止日包核对')


def _download(path, dest, limit, stop, root=None):
    # No redirects, environment proxies, arbitrary hosts or user-provided URLs.
    _check(stop)
    conn = HTTPSConnection(HOST, timeout=8)
    deadline = time.monotonic()+180
    digest = hashlib.sha256()
    size = 0
    try:
        conn.request('GET', path, headers={'User-Agent': 'MarketDataHub', 'Accept-Encoding': 'identity'})
        with conn.getresponse() as response:
            if response.status != 200:
                raise HTTPError('https://'+HOST+path, response.status, '日包尚未发布或服务不可用', response.headers, None)
            length = response.getheader('Content-Length')
            if length is not None and (not length.isdigit() or not 0 < int(length) <= limit):
                raise ValueError('日包下载大小超限')
            while True:
                _check(stop)
                if time.monotonic() > deadline:
                    raise TimeoutError('日包下载超时')
                block = response.read(min(256*1024, limit-size+1))
                if not block:
                    break
                size += len(block)
                if size > limit:
                    raise ValueError('日包下载大小超限')
                if root is not None and shutil.disk_usage(root).free < RESERVE+len(block):
                    raise OSError('采集盘余量不足，停止日包下载')
                digest.update(block)
                dest.write(block)
            if not size or length is not None and size != int(length):
                raise ValueError('日包下载不完整')
    except HTTPException as exc:
        raise OSError('日包响应异常') from exc
    finally:
        conn.close()
    return digest.hexdigest()


@atexit.register
def _clear():
    global _cached
    if _cached:
        _cached[1].close()
        _cached = None


@contextmanager
def _locked(stop):
    while not _lock.acquire(timeout=.25):
        _check(stop)
    try:
        _check(stop)
        yield
    finally:
        _lock.release()


class _TradeIndex:
    """One anonymous file of independently checked blocks; no persistent cache to trust on restart."""

    def __init__(self, root):
        self.root = root
        self.file = tempfile.TemporaryFile(dir=root)
        self.ends, self.blocks = [], []
        self.buffer = bytearray()
        self.total = 0

    def add(self, uid, line):
        if self.file.closed:
            return
        self.total += 1
        self.buffer.extend(line)
        self.end = uid
        if self.total % INDEX_ROWS == 0:
            self.flush()

    def flush(self):
        if not self.buffer:
            return
        packed = len(self.buffer) > 4096
        data = zlib.compress(self.buffer, 1) if packed else bytes(self.buffer)
        self.buffer.clear()
        offset = self.file.tell()
        if offset+len(data) > MAX_INDEX or shutil.disk_usage(self.root).free < RESERVE+len(data):
            # Fall back to the original single ZIP, not a partially indexed day.
            self.file.close()
            return
        self.file.write(data)
        self.ends.append(self.end)
        self.blocks.append((offset, len(data), packed, hashlib.sha256(data).digest()))

    def select(self, first, last, scale, spot, stop):
        rows = []
        for i in range(bisect_left(self.ends, first), len(self.blocks)):
            _check(stop)
            offset, size, packed, digest = self.blocks[i]
            self.file.seek(offset)
            data = self.file.read(size)
            if len(data) != size or hashlib.sha256(data).digest() != digest:
                raise ValueError('日包 ZIP 索引分块校验失败')
            # Only verified blocks enter the decoder. Each is bounded by INDEX_ROWS × 1024 bytes.
            if packed:
                data = zlib.decompress(data)
            for line in data.split(b'\n'):
                if not line:
                    continue
                uid = int(line.partition(b',')[0])
                if uid > last:
                    return rows
                if uid >= first:
                    rows.append(_trade(line.rstrip(b'\r').decode('ascii').split(','), scale, spot)[0])
            if self.ends[i] >= last:
                break
        return rows


def _integer(value):
    if not 1 <= len(value) <= 19 or not value.isdigit() or int(value) > MAX_ID:
        raise ValueError('日包整数无效')
    return int(value)


def _amount(value):
    if not NUMBER.fullmatch(value):
        raise ValueError('日包报价或数量无效')
    return Decimal(value)


def _bar(fields, scale):
    if len(fields) != 12:
        raise ValueError('日包 K 线列数无效')
    start, end = _integer(fields[0]), _integer(fields[6])
    if start % (MINUTE*scale) or end != start+MINUTE*scale-1:
        raise ValueError('日包 K 线时间无效')
    op, high, low, close, volume = map(_amount, fields[1:6])
    quote, buy, buy_quote, _ = map(_amount, (fields[7], *fields[9:]))
    if not (0 < low <= min(op, close) <= max(op, close) <= high and buy <= volume and buy_quote <= quote):
        raise ValueError('日包 K 线报价或成交量异常')
    fields[0], fields[6], fields[8] = start//scale, end//scale, _integer(fields[8])
    return fields


def _trade(fields, scale, spot):
    if len(fields) != (8 if spot else 7) or any(v.lower() not in ('true', 'false') for v in fields[6:]):
        raise ValueError('日包聚合成交字段无效')
    uid, first, last, t = map(_integer, (fields[0], *fields[3:6]))
    if first > last or not _amount(fields[1]) or not _amount(fields[2]):
        raise ValueError('日包聚合成交无效')
    result = dict(a=uid, p=fields[1], q=fields[2], f=first, l=last, T=t//scale, m=fields[6].lower() == 'true')
    if scale == 1000:
        result['T_us'] = t
    if spot:
        result['M'] = fields[7].lower() == 'true'
    return result, t


def _rows(stream, begin, scale, spot, trades, first, last, stop, indexer=None):
    previous, stamp, total, rows = -1, -1, 0, []
    limit = MAX_TRADES if trades else 1440
    for index in range(limit+2):  # allow for one header, then require EOF
        if not index % 1024:
            _check(stop)
        line = stream.readline(1025)
        if not line:
            break
        if len(line) > 1024:
            raise ValueError('日包记录过长')
        fields = line.rstrip(b'\r\n').decode('ascii').split(',')
        if not index and fields[0] == ('agg_trade_id' if trades else 'open_time'):
            prefix = ['price', 'quantity'] if trades else ['open', 'high', 'low', 'close', 'volume']
            if len(fields) != (7+int(spot) if trades else 12) or fields[1:1+len(prefix)] != prefix:
                raise ValueError('日包表头无效')
            continue
        total += 1
        if total > limit:
            raise ValueError('日包记录过多')
        if trades:
            row, raw_time = _trade(fields, scale, spot)
            uid, t = row['a'], row['T']
            if first <= uid <= last:
                rows.append(row)
        else:
            row = _bar(fields, scale)
            uid = t = raw_time = row[0]
            rows.append(row)
        if not begin <= t < begin+DAY or uid <= previous or raw_time < stamp:
            raise ValueError('日包日期或记录顺序异常')
        if indexer is not None:
            indexer.add(uid, line)
        previous, stamp = uid, raw_time
    if not total:
        raise ValueError('日包没有可核验记录')
    return rows, total


def _parse(f, name, *args):
    # Bound the central directory before ZipFile allocates any per-entry metadata.
    size = f.seek(0, 2)
    if size < 22:
        raise ValueError('日包 ZIP 不完整')
    f.seek(-22, 2)
    magic, disk, start, n, total, length, offset, comment = struct.unpack('<4s4H2IH', f.read(22))
    if (magic != b'PK\x05\x06' or disk or start or n != 1 or total != 1 or comment
            or length > 8192 or offset+length+22 != size):
        raise ValueError('日包必须是单文件 ZIP')
    try:
        with zipfile.ZipFile(f) as bundle:
            member, = bundle.infolist()
            if (member.orig_filename != name or member.flag_bits & 1 or member.header_offset != 0
                    or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or not 0 < member.file_size <= MAX_CSV or member.compress_size > MAX_DOWNLOAD
                    or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError('日包文件名、类型或大小异常')
            with bundle.open(member) as stream:
                return _rows(stream, *args)
    except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
        raise ValueError('日包 ZIP 校验失败') from exc


def _read(root, path, checksum, filename, args, cached_only):
    """Publish a new index only after SHA-256, ZIP CRC, and every CSV row have passed."""
    global _cached
    _, scale, spot, trades, first, last, stop = args
    key = root, path, checksum
    with _locked(stop):
        if trades and _cached and _cached[0] == key:
            _, existing, indexer = _cached
            try:
                if indexer is not None:
                    return indexer.select(first, last, scale, spot, stop), indexer.total
                if not cached_only:
                    return _parse(existing, filename, *args)
            except (OSError, ValueError):
                _clear()
                raise
        if cached_only:
            return None
        if trades:
            _clear()
        indexer = None
        f = tempfile.TemporaryFile(dir=root)
        try:
            if _download(path, f, MAX_DOWNLOAD, stop, root) != checksum:
                raise ValueError('日包 SHA-256 校验失败')
            if trades:
                indexer = _TradeIndex(root)
            result = _parse(f, filename, *args, indexer)
            _check(stop)
            if trades:
                indexer.flush()
                if indexer.file.closed:
                    _cached = (key, f, None)
                else:
                    indexer.file.flush()
                    _cached = (key, indexer.file, indexer)
            return result
        finally:
            if not _cached or f is not _cached[1]:
                f.close()
            if indexer is not None and (not _cached or indexer is not _cached[2]):
                indexer.file.close()


def load(root, market, symbol, day, kind, *, start_id=None, end_id=None, stop=None, cached_checksum=None):
    """With cached_checksum, only serve a verified trade index from the same burst; never download."""
    trades, spot = kind == 'aggTrade', market == 'spot'
    if (market not in ('spot', 'futures') or not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)
            or kind not in ('1m', 'aggTrade') or not isinstance(day, str)
            or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day)):
        raise ValueError('日包查询参数无效')
    if trades:
        if (type(start_id) is not int or type(end_id) is not int or not 0 <= start_id <= end_id <= MAX_ID
                or end_id-start_id >= 10000):
            raise ValueError('日包成交范围限 1–10000 个序号')
    elif start_id is not None or end_id is not None:
        raise ValueError('日包 K 线不接受成交序号')
    target = date.fromisoformat(day)
    if not date(2017, 1, 1) <= target < datetime.now(timezone.utc).date():
        raise ValueError('仅可核验过去的 UTC 日期')
    begin = (target-date(1970, 1, 1)).days*DAY
    scale = 1000 if spot and target >= date(2025, 1, 1) else 1
    name = f'{symbol}-{"aggTrades" if trades else "1m"}-{day}'
    group = f'aggTrades/{symbol}' if trades else f'klines/{symbol}/1m'
    path = f'/data/{"spot" if spot else "futures/um"}/daily/{group}/{name}.zip'
    checksum = cached_checksum
    if checksum is None:
        metadata = io.BytesIO()
        _download(path+'.CHECKSUM', metadata, 1024, stop)
        match = re.fullmatch(r'([0-9a-fA-F]{64})[ \t]+\*?'+re.escape(name+'.zip'), metadata.getvalue().decode('ascii').strip())
        if not match:
            raise ValueError('日包 CHECKSUM 文件异常')
        checksum = match[1].lower()
    args = begin, scale, spot, trades, start_id, end_id, stop
    result = _read(Path(root), path, checksum, name+'.csv', args, cached_checksum is not None)
    if result is None:
        return None
    rows, total = result
    _check(stop)
    return dict(checksum=checksum, rows=rows, total=total)
