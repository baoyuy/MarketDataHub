"""Local synthesis and explicit, retryable report submission. No API keys in drafts."""

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mdh_client import private, save


BEIJING = timezone(timedelta(hours=8))
TEXT = {'headline': 100, 'thesis': 2000, 'counter': 1000, 'invalidation': 1000, 'risk': 1000}


def symbol(text):
    name = re.sub(r'[-/]USDT$', 'USDT', text.upper())
    if not name.endswith('USDT'):
        name += 'USDT'
    if not re.fullmatch('[A-Z0-9]{1,32}USDT', name):
        raise ValueError('请输入 BTC、BTCUSDT 等 USDT 合约。')
    return name


def stamp(ms):
    return datetime.fromtimestamp(ms/1000, BEIJING).strftime('%Y-%m-%d %H:%M:%S')


def scan(client, key):
    data = client.get('market')
    rows = data['rows']
    ranked = sorted((r for r in rows if r[key] is not None), key=lambda r: -r[key])
    return dict(data, beijing=stamp(data['asOf']), rankedBy=key, available=len(ranked),
                rows=ranked+[r for r in rows if r[key] is None],
                note='观察池按选定指标降序，缺测列在最后；净主动额为 USDT，OI 仅反映持仓量变化。')


def _reading(n, suffix):
    return f'{n:+,.2f}{suffix}' if n is not None else '缺测'


def _rule(snapshot):
    fact, view = snapshot['evidence'], snapshot['forecast']
    primary = view['horizons']['1h']
    direction = primary['direction']
    bull, bear = ('；'.join(fact[k]) or '暂无明确证据' for k in ('bull','bear'))
    support, counter = {'上涨': (bull, bear), '下跌': (bear, bull),
                        '震荡': ('观察区间内的多空平衡', f'偏多：{bull}。偏空：{bear}')}[direction]
    low, high = primary['lower'], primary['upper']
    invalid = {'上涨': f'收盘未高于 {high}', '下跌': f'收盘未低于 {low}',
               '震荡': f'收盘低于 {low} 或高于 {high}'}[direction]
    plan = view['mainPlan']
    warnings = list(dict.fromkeys(fact['warnings']+plan.get('veto', [])))
    return dict(headline=f"{snapshot['symbol']} · {fact['stage']} · 1h {direction}",
                thesis=f"{support}。近 1h 主动净买额 {_reading(fact['net1h'], ' USDT')}，"
                       f"持仓量变化 {_reading(fact['oiChange1h'], '%')}。规则支持度 {primary['confidence']}%，未校准。",
                counter=counter,
                invalidation=f"北京时间 {stamp(primary['dueMs'])} 若{invalid}，主方向不成立。盘中触及不计。",
                risk=('规则计划：'+plan['action']+'。仅作研究，不等于盈利概率。'+'；'.join(warnings))[:1000])


def _folder(client, pair):
    root = Path(os.environ.get('MDH_ANALYST_HOME', '~/.local/share/marketdatahub')).expanduser()
    return root/'drafts'/hashlib.sha256(client.origin.encode()).hexdigest()[:24]/symbol(pair)


def _ref(value):
    if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{32}',value):
        raise ValueError('没有可发布的快照，请先重新分析。')
    return value


def analyze(client, pair, options=None):
    folder = _folder(client, pair)
    # Even if a network request fails, the next implicit publish must not pick
    # an earlier draft. Explicit retries by snapshot id still work.
    save(folder/'latest.json', dict(snapshotId=None), replace=True)
    # Finish any study first. Neither a later backtest nor a different symbol may be attached.
    run = client.get('backtest', dict(options, symbol=pair)) if options is not None else None
    recent = client.get('reports', dict(symbol=pair, limit=1))['items']
    stats = client.get('evaluation', dict(symbol=pair))
    snap = client.get('snapshot', dict(symbol=pair))
    if snap['symbol'] != pair or run and run['symbol'] != pair:
        raise ValueError('返回的币种不一致，已停止分析。')
    ref = snap['snapshotId']
    output = dict(snap, beijing=stamp(snap['asOf']), previous=recent[0] if recent else None,
                  evaluation=stats, draft=None, backtest=None)
    if run:
        output['backtest'] = {k:run[k] for k in ('backtestId','strategy','frame','start','split','end','mode',
                                                  'fee','slippage','hold','oos','funding','warnings','fingerprint')}
        for key in ('train', 'test'):
            output['backtest'][key] = {k:run[key][k] for k in ('count','skipped','winPct','netPct','drawdownPct')}
    if ref is not None:
        _ref(ref)
        if not snap['forecast'] or snap['analysis']['status'] != 'complete':
            raise ValueError('预测不可用。')
        output['draft'] = dict(snapshotId=ref, backtestId=_ref(run['backtestId']) if run else None,
                               author='本地规则', **_rule(snap))
        save(folder/(ref+'.json'), dict(origin=client.origin, snapshot=snap, study=run, draft=output['draft']))
        save(folder/'latest.json', dict(snapshotId=ref), replace=True)
    return output


def _notes(source):
    if source == '-':
        raw = sys.stdin.buffer.read(32769)
    else:
        with Path(source).expanduser().open('rb') as stream:
            raw = stream.read(32769)
    if len(raw)>32768:
        raise ValueError('解读文件最多 32 KiB。')
    item = json.loads(raw)
    if not isinstance(item, dict) or set(item) != {'snapshotId', *TEXT}:
        raise ValueError('解读须包含 snapshotId、headline、thesis、counter、invalidation、risk 六项。')
    for key, limit in TEXT.items():
        value = item[key]
        if (not isinstance(value,str) or not value.strip() or len(value)>limit
                or re.search(r'[\x00-\x09\x0b-\x1f\x7f\ud800-\udfff]',value)):
            raise ValueError(f'{key} 不能为空或含控制字符，限 {limit} 字。')
    return item


def publish(client, pair, ref=None, notes=None):
    folder = _folder(client, pair)
    custom = _notes(notes) if notes else None
    if custom:
        if ref is not None and ref != custom['snapshotId']:
            raise ValueError('解读和指定快照不一致。')
        ref = _ref(custom['snapshotId'])
    if ref is None:
        ref = private(folder/'latest.json')['snapshotId']
    ref = _ref(ref)
    record = private(folder/(ref+'.json'), 10*1024**2)
    draft = record['draft']
    if (record['origin'] != client.origin or record['snapshot']['symbol'] != pair
            or record['snapshot']['snapshotId'] != ref or draft['snapshotId'] != ref):
        raise ValueError('草稿来源、币种或快照不匹配。')
    if custom:
        draft.update(custom, author='Codex')
    # Remember the actual text before HTTP dispatch, so a lost acknowledgement can
    # be retried by id even if Codex supplied the original notes over stdin.
    attempt = folder/(ref+'.request.json')
    try:
        save(attempt, draft)
    except FileExistsError:
        sent = private(attempt, 65536)
        if sent['snapshotId'] != ref or custom and sent != draft:
            raise ValueError('之前已提交不同解读，不可更改。请核对原报告。')
        draft = sent
    result = client.publish(draft)
    if type(result.get('id')) is not int or type(result.get('duplicate')) is not bool:
        raise ValueError('服务器未返回有效回执，请核对后按原编号重试。')
    receipt = dict(result, snapshotId=ref, symbol=pair, author=draft['author'])
    save(folder/(ref+'.receipt.json'), receipt, replace=True)
    return receipt
