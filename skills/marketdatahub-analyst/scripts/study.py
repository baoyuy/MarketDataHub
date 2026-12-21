"""Small, reproducible local hypothesis checks. No model, trading or publishing API."""

import hashlib
import json
import math
import os
import re
import stat
import tempfile
from pathlib import Path
from statistics import median


METHOD = 'mdh-local-study/1'
STEPS = {'5m': 300_000, '15m': 900_000, '1h': 3_600_000, '4h': 14_400_000}
RULES = {'breakout': '收盘突破前 20 根最高/最低，且成交额至少为前 20 根中位数的 1.5 倍，顺势。',
         'flow': '连续 3 根主动净额占比均 ≥10% 且区间上涨做多；均 ≤−10% 且区间下跌做空。'}
DEFAULTS = dict(rule='breakout', frame='15m', bars=1000, hold=4, oos=30, fee=4., slippage=2.)
LIMIT = 1024*1024


def add_commands(subparsers):
    parser = subparsers.add_parser('study', help='本地验证固定假设，或从保存的输入离线复算')
    parser.add_argument('symbol')
    parser.add_argument('--rule', choices=tuple(RULES))
    parser.add_argument('--frame', choices=tuple(STEPS))
    parser.add_argument('--bars', type=int, help='200–1,000 个时间格，默认 1,000')
    parser.add_argument('--hold', type=int, help='持有 1–24 根，默认 4')
    parser.add_argument('--oos', type=int, choices=(20, 30, 40, 50), help='样本外百分比，默认 30')
    parser.add_argument('--fee', type=float, help='单边手续费，默认 4 bps')
    parser.add_argument('--slippage', type=float, help='单边滑点，默认 2 bps')
    parser.add_argument('--at', type=int, help='固定历史截止时间，UTC 毫秒')
    parser.add_argument('--save', type=Path, help='将规则参数和 K 线另存到新文件')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--mirror', type=Path, metavar='ROOT', help='仅从本地镜像取数，须指定 --at')
    source.add_argument('--replay', type=Path, help='完全离线复算，不允许同时更改参数或另存')


def _number(x):
    return type(x) in (int, float) and -1e50 <= x <= 1e50


def _options(config):
    if (not isinstance(config, dict) or config.keys() != DEFAULTS.keys()
            or not all(type(config[k]) is int for k in ('bars', 'hold', 'oos'))
            or not 200 <= config['bars'] <= 1000 or not 1 <= config['hold'] <= 24
            or config['oos'] not in (20, 30, 40, 50) or config['rule'] not in tuple(RULES)
            or config['frame'] not in tuple(STEPS)
            or not all(_number(config[k]) and 0 <= config[k] <= 100 for k in ('fee', 'slippage'))):
        raise ValueError('检查研究规则、周期、格数 200–1000、持有 1–24 根和单边成本 0–100 bps。')
    return config


def _candles(data, symbol, config, cutoff):
    step = STEPS[config['frame']]
    at = data.get('asOf') if isinstance(data, dict) else None
    if (type(at) is not int or not 1_483_228_800_000 <= at < 10**13 or cutoff is not None and cutoff != at
            or data.get('symbol') != symbol or data.get('mode') != 'asof' or data.get('frame') != config['frame']
            or type(data.get('step')) is not int or data['step'] != step
            or data.get('end') != at-at%step or type(data.get('end')) is not int
            or type(data.get('start')) is not int or data['start'] != data['end']-config['bars']*step
            or not isinstance(data.get('rows'), list) or len(data['rows']) > config['bars']
            or not isinstance(data.get('warnings'), list) or len(data['warnings']) > 16
            or not all(isinstance(w, str) and len(w) <= 512 for w in data['warnings'])):
        raise ValueError('K 线来源、时点、周期或窗口与请求不一致。')
    bars = {}
    for row in data['rows']:
        if not isinstance(row, dict) or set(row) != {'t', 'received', 'open', 'high', 'low', 'close', 'quote', 'flow'}:
            raise ValueError('K 线缺少必要字段。')
        t, received = row['t'], row['received']
        if (type(t) is not int or t % step or t in bars or not data['start'] <= t < data['end']
                or type(received) is not int or not t+step-1 <= received < at
                or not all(_number(row[k]) for k in ('low', 'high', 'open', 'close'))
                or not 1e-50 <= row['low'] <= min(row['open'], row['close']) <= max(row['open'], row['close']) <= row['high']
                or row['quote'] is not None and (not _number(row['quote']) or row['quote'] < 0)
                or row['flow'] is not None and (not _number(row['flow']) or not -1 <= row['flow'] <= 1)):
            raise ValueError('K 线重复、价格错误、接收时间无效或越过研究截止点。')
        bars[t] = row
    return bars


def _signal(rule, window):
    last = window[-1]['close']
    if rule == 'flow':
        flows = [b['flow'] for b in window]
        if None in flows:
            return None
        if min(flows) >= .1 and last > window[0]['open']:
            return 1
        if max(flows) <= -.1 and last < window[0]['open']:
            return -1
        return 0
    prior = window[:-1]
    if any(b['quote'] is None for b in window):
        return None
    normal = median(b['quote'] for b in prior)
    if not normal:
        return None
    if window[-1]['quote'] < 1.5*normal:
        return 0
    return int(last > max(b['high'] for b in prior))-int(last < min(b['low'] for b in prior))


class _Account:
    """Compound a strategy independently; a wipeout never halts another account."""

    def __init__(self):
        self.equity = self.peak = 1.
        self.drawdown = 0.
        self.count = self.wins = 0

    def book(self, net):
        if not self.equity:
            return
        self.count += 1
        self.wins += net > 0
        self.equity *= max(0., 1+net)
        if self.equity > 1e280:
            raise ValueError('累计收益超出计算范围，检查原始价格。')
        self.peak = max(self.peak, self.equity)
        self.drawdown = max(self.drawdown, (self.peak-self.equity)/self.peak)

    def summary(self):
        return dict(count=self.count, equity=self.equity, stopped=not self.equity,
                    winPct=100*self.wins/self.count if self.count else None,
                    netPct=100*(self.equity-1) if self.count else None,
                    drawdownPct=100*self.drawdown if self.count else None)


def _sample(config, bars, start, end):
    step, hold = STEPS[config['frame']], config['hold']
    n = 21 if config['rule'] == 'breakout' else 3
    cost = (config['fee']+config['slippage'])/10000
    combined = _Account()
    sides = {'long': _Account(), 'short': _Account()}
    trades = []
    skips = dict(missingInput=0, lateRevision=0, missingFeature=0, noTrigger=0, missingOutcome=0, stopped=0)
    # Anchor the grid before examining rows. A missing bar cannot shift future
    # entries, and neither the lookback nor an outcome may cross the split.
    slots = range(start+(n+1)*step, end-hold*step+1, hold*step)
    for entry in slots:
        # Keep evaluating the same clock grid for the independent long/short
        # accounts even if the combined strategy has already stopped. The
        # skip breakdown, like recent trades, belongs to the combined account.
        active = int(combined.equity > 0)
        skips['stopped'] += 1-active
        window = [bars.get(t) for t in range(entry-(n+1)*step, entry-step, step)]
        if None in window or entry-step not in bars:
            skips['missingInput'] += active
            continue
        receipt = max(row['received'] for row in window)
        if receipt >= entry:  # Only the global cutoff's version is available locally.
            skips['lateRevision'] += active
            continue
        direction = _signal(config['rule'], window)
        if not direction:
            skips['missingFeature' if direction is None else 'noTrigger'] += active
            continue
        exit_at = entry+hold*step
        path = [bars.get(t) for t in range(entry, exit_at, step)]
        if None in path:
            skips['missingOutcome'] += active
            continue
        ratio = path[-1]['close']/path[0]['open']
        gross = direction*(ratio-1)
        net = gross-cost*(1+ratio)
        if math.isclose(gross, cost*(1+ratio), rel_tol=1e-12, abs_tol=1e-15):
            net = 0.
        side = 'long' if direction > 0 else 'short'
        sides[side].book(net)
        if active:
            combined.book(net)
            trades.append(dict(signalEnd=entry-step, knownMs=receipt, entryMs=entry, endMs=exit_at,
                               side=side, grossPct=100*gross, netPct=100*net))
    return dict(start=start, end=end, slots=len(slots), skipped=skips, **combined.summary(), recent=trades[-10:],
                bySide={key: account.summary() for key, account in sides.items()})


def _encode(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':')).encode('ascii')


def _save(path, payload):
    raw = _encode(payload)
    if len(raw) > LIMIT:
        raise ValueError('输入文件超过 1 MiB。')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
            os.link(temp.name, path)  # Never overwrite an existing study or follow an existing destination link.
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _load(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('只允许读取普通研究输入文件。')
    with open(path, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as source:
        raw = source.read(LIMIT+1)
    if len(raw) > LIMIT:
        raise ValueError('输入文件超过 1 MiB。')
    try:
        payload = json.loads(raw)
        if (not isinstance(payload, dict) or set(payload) != {'method', 'config', 'data', 'fingerprint'}
                or payload['method'] != METHOD):
            raise ValueError
        expected = payload.pop('fingerprint')
        if expected != hashlib.sha256(_encode(payload)).hexdigest():
            raise ValueError
        return payload
    except (ValueError, RecursionError):
        raise ValueError('研究输入指纹、格式或版本不匹配。') from None


def run(args, client):
    symbol = args.symbol.upper()
    if not symbol.endswith('USDT'):
        symbol += 'USDT'
    if not re.fullmatch('[A-Z0-9]{1,32}USDT', symbol):
        raise ValueError('请使用 BTC 或 BTCUSDT 等合约名。')
    overrides = {k: getattr(args, k) for k in DEFAULTS if getattr(args, k) is not None}
    if args.replay:
        if overrides or args.at is not None or args.save or args.mirror:
            raise ValueError('离线复算不允许覆盖原始研究参数。')
        payload = _load(args.replay.expanduser())
        config, data = _options(payload['config']), payload['data']
    else:
        config = _options(dict(DEFAULTS, **overrides))
        if args.at is not None and not 1_483_228_800_000 <= args.at < 10**13:
            raise ValueError('截止点应为 2017 年之后的 UTC 毫秒。')
        if args.mirror:
            if args.at is None:
                raise ValueError('本地镜像研究必须指定 --at 截止毫秒。')
            import local_bars
            data = local_bars.load(args.mirror.expanduser(), symbol, config, args.at)
        else:
            query = dict(symbol=symbol, frame=config['frame'], limit=str(config['bars']))
            if args.at is not None:
                query['at'] = str(args.at)
            data = client.get('candles', query)
    bars = _candles(data, symbol, config, args.at)
    start, end, step = data['start'], data['end'], data['step']
    split = start+config['bars']*(100-config['oos'])//100*step
    train, test = _sample(config, bars, start, split), _sample(config, bars, split, end)
    frozen = {k: data[k] for k in ('symbol', 'frame', 'mode', 'step', 'asOf', 'start', 'end', 'rows', 'warnings')}
    payload = dict(method=METHOD, config=config, data=frozen)
    fingerprint = hashlib.sha256(_encode(payload)).hexdigest()
    if args.save:
        _save(args.save.expanduser(), dict(payload, fingerprint=fingerprint))
    warnings = data['warnings']+['未计资金费、冲击与清算，仅模拟固定规则；样本外结果不保证未来收益。']
    if len(bars) < config['bars']:
        warnings.append('存在缺口；不跨缺口模拟。')
    if min(train['count'], test['count']) < 30:
        warnings.append('至少一段不足 30 笔，统计不稳定或无法估计。')
    if train['skipped']['lateRevision'] or test['skipped']['lateRevision']:
        warnings.append('仅有统一截止时刻的版本；入场前未收到该版本的窗口已排除。')
    return dict(method=METHOD, fingerprint=fingerprint, symbol=symbol, asOf=data['asOf'], config=config,
                rule=RULES[config['rule']], split=split, train=train, test=test, fundingIncluded=False,
                coverage=dict(expected=config['bars'], observed=len(bars), missing=config['bars']-len(bars),
                              pct=100*len(bars)/config['bars']), warnings=warnings,
                model='信号收盘后隔一根按开盘入场；按持有根数固定网格，1 倍复利，双边按各自成交额扣手续费和滑点。')
