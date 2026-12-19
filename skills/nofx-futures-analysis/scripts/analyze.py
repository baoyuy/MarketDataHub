"""Public Binance perpetual analysis, frozen forecasts and local scorecards."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import futures_public as public
import hub_client
from analogs import analogs
from evaluation import CandleHistory, freeze_trial
from forecast import HORIZONS, PRIMARY, forecast
from indicators import MINUTE, change, closed, positioning, ratios, stamp, tape, technicals
from market import announcements, context, funding, spot
from risk import walk
from scorecard import statistics, update_ledger
from signals import decision, filters


ROOT = Path(__file__).resolve().parents[3]
CACHE = ROOT / 'data/klines'
MAX_AGE = 20_000
BAD_DATA = (KeyError, TypeError, IndexError, ValueError, ArithmeticError, AttributeError)
DEFAULTS = dict(feeBps=5, probeUSDT=1000, budget=None, holdHours=4, eventRisk=False)


def normalize(text):
    value = text.strip().upper().removeprefix('$')
    match = re.fullmatch(r'([A-Z0-9]{1,32}?)(?:[-/]?USDT)?', value)
    if not match or value == 'USDT':
        raise ValueError('请给出币安 USDT 永续币种，例如 CLO 或 CLOUSDT')
    return match.group(1) + 'USDT'


def remote(symbol, *history):
    command = ['ssh', '-F', str(ROOT / 'server-ssh.config'), '-o', 'BatchMode=yes',
               '-o', 'StrictHostKeyChecking=yes', 'herdr-kr', 'python3', '-', symbol, *map(str, history)]
    collector = Path(public.__file__).read_bytes()
    response = subprocess.run(command, input=collector, stdout=subprocess.PIPE,
                              check=True, timeout=24)
    return json.loads(response.stdout)


def fresh(timestamp, now, label):
    if not -5_000 <= now - timestamp <= MAX_AGE:
        raise ValueError(f'{label} 时间异常或超过 20 秒')


def quote(data, pair, now):
    ticker = data[pair+'_24h']
    mark = data[pair+'_mark']
    if ticker['symbol'] != pair or mark['symbol'] != pair:
        raise ValueError('报价合约不符')
    fresh(ticker['closeTime'], now, pair)
    fresh(mark['time'], now, pair)
    last, high, low = (float(ticker[key]) for key in ('lastPrice', 'highPrice', 'lowPrice'))
    if not (0 < low <= last <= high < math.inf and 0 < float(mark['indexPrice']) < math.inf and
            0 < float(mark['markPrice']) < math.inf and 0 <= float(ticker['quoteVolume']) < math.inf and
            math.isfinite(float(mark['lastFundingRate'])) and math.isfinite(float(ticker['priceChangePercent']))):
        raise ValueError('价格异常')
    return dict(time=stamp(ticker['closeTime']), last=last, low24h=low, high24h=high,
                pct24h=float(ticker['priceChangePercent']), usdt24h=float(ticker['quoteVolume']),
                fromHighPct=change(last, high), mark=float(mark['markPrice']), index=float(mark['indexPrice']),
                premiumPct=change(mark['markPrice'], mark['indexPrice']),
                fundingPct=100*float(mark['lastFundingRate']), nextFunding=stamp(mark['nextFundingTime']))


def book(data, now, symbol, probe):
    top = data['ticker/bookTicker']
    if top['symbol'] != symbol:
        raise ValueError('盘口合约不符')
    fresh(top['time'], now, '最优报价')
    depth = data['depth']
    fresh(depth['T'], now, '深度')
    bid, ask = float(top['bidPrice']), float(top['askPrice'])
    if not 0 < bid < ask < math.inf:
        raise ValueError('买卖价异常')
    result = dict(bid=bid, ask=ask, spreadBps=round((ask-bid)*10000/bid, 2))
    result['impact'] = walk(depth, probe/((float(depth['bids'][0][0])+float(depth['asks'][0][0]))/2))
    for side in ('bids', 'asks'):
        if not depth[side]:
            raise ValueError('深度为空')
        result[side+'Top10USDT'] = round(sum(float(price)*float(size) for price, size in depth[side][:10]), 2)
    return result


def crossed_close(data, now):
    end = data['time']['serverTime']
    start = data.get('startedAt', end)
    return not start // (5*MINUTE) == end // (5*MINUTE) == now // (5*MINUTE)


def build(data, symbol, now, settings, previous):
    snapshot_time = data['time']['serverTime']
    fresh(snapshot_time, now, '交易所快照')
    if crossed_close(data, now):
        raise ValueError('取数跨过收盘时间，请刷新')
    if data['source'] != public.BASE:
        raise ValueError('数据来源不符')
    contract = data['exchangeInfo']
    if not isinstance(contract, list):
        raise ValueError('交易所合约目录读取失败')
    if not contract or contract[0]['symbol'] != symbol:
        raise ValueError(f'未找到 {symbol}，请核实币安的完整合约名')
    if contract[0]['contractType'] != 'PERPETUAL' or contract[0]['status'] != 'TRADING':
        raise ValueError('该合约不在永续交易状态')
    missing = []
    result = dict(symbol=symbol, source=data['source'], beijing=stamp(snapshot_time), missing=missing)
    for key in public.requests_for(symbol):
        payload = data.get(key)
        if payload is None or isinstance(payload, dict) and 'error' in payload:
            missing.append(key)
    bars_by_pair = {}
    for pair, intervals in public.markets(symbol).items():
        bars_by_pair[pair] = {}
        result[pair] = quote(data, pair, now)
        for interval in intervals:
            key = pair + '_' + interval
            try:
                bars = closed(data[key], interval, snapshot_time)
                result[pair][interval] = technicals(bars)
                bars_by_pair[pair][interval] = bars
                if pair == symbol and interval == '5m':
                    result['flow'] = tape(bars)
                    five_minute = bars
                    if len(bars) < 289:
                        missing.append('5m 不满 24 小时')
            except BAD_DATA as error:
                missing.append(f'{key} {error}')
    if 'flow' not in result:
        raise ValueError('缺少有效的 5 分钟行情，' + '，'.join(missing))
    closes = {bar[6]: float(bar[4]) for bar in five_minute}
    for interval, series in bars_by_pair[symbol].items():
        if any(bar[6] in closes and closes[bar[6]] != float(bar[4]) for bar in series):
            missing.append(f'{interval} 与5分钟收盘价不一致')
    try:
        current = data['openInterest']
        if current['symbol'] != symbol:
            raise ValueError('持仓合约不符')
        fresh(current['time'], now, '持仓量')
        if not 0 < float(current['openInterest']) < math.inf:
            raise ValueError('当前持仓量异常')
        result['oiNow'] = dict(time=stamp(current['time']), value=float(current['openInterest']))
        result['aligned'] = positioning(data['openInterestHist'], five_minute, snapshot_time, symbol)
        if len(result['aligned']['changes']) < 7:
            missing.append('持仓量与价格未覆盖所有对齐窗口')
    except BAD_DATA as error:
        missing.append(f'持仓量 {error}')
    for key, calculate in [('ratios', lambda: ratios(data, snapshot_time, symbol)),
                           ('book', lambda: book(data, now, symbol, settings['probeUSDT'])),
                           ('funding', lambda: funding(data, symbol, snapshot_time))]:
        try:
            result[key] = calculate()
        except BAD_DATA as error:
            missing.append(f'{key} {error}')
    try:
        result['spot'] = spot(data, symbol, five_minute, snapshot_time)
    except BAD_DATA as error:
        result['spot'] = dict(available=False, reason=str(error))
    try:
        result['news'] = announcements(data, symbol, snapshot_time)
    except BAD_DATA:
        result['news'] = dict(available=False, recentMatches=[], risk=False)
    rules = filters(contract[0])
    frames = bars_by_pair[symbol]
    result['market'] = context(result, bars_by_pair, rules['tick'])
    if '15m' in frames:
        impact = result.get('book', {}).get('impact', {})
        buy, sell = impact.get('buyBps'), impact.get('sellBps')
        slip = None if None in (buy, sell) else (buy+sell)/2
        result['analogs'] = analogs(frames['15m'], settings['feeBps'], slip)
    result['status'] = 'partial' if missing else 'complete'
    result['assumptions'] = settings
    signal, journal = decision(result, data, frames, previous, settings, rules)
    return dict(decision=signal, **result), journal


def summarize(data, symbol, now):
    return build(data, symbol, now, DEFAULTS, {})[0]


def milliseconds():
    return time.time_ns() // 1_000_000


def store(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False, encoding='utf-8') as output:
        temp = Path(output.name)
        try:
            json.dump(payload, output, separators=(',', ':'), allow_nan=False, ensure_ascii=False)
            output.close()
            try:
                os.link(temp, path)
            except FileExistsError:
                if json.loads(path.read_bytes()) != payload:
                    raise ValueError('相同时间已有不同记录，未覆盖')
        finally:
            temp.unlink(missing_ok=True)


def inspect_snapshot(data, symbol, now, settings):
    timestamp = data['time']['serverTime']
    fresh(timestamp, now, '交易所快照')
    directory = CACHE / symbol / 'plans'
    path = directory / f'{timestamp:015d}.json'
    before = max((item for item in directory.glob('*.json') if item.name < path.name), default=None)
    previous = json.loads(before.read_bytes()) if before else {}
    if before and (previous['symbol'] != symbol or previous['snapshotMs'] >= timestamp or
                   before.stem != f"{previous['snapshotMs']:015d}"):
        raise ValueError('历史计划与合约或时间不符')
    report, journal = build(data, symbol, now, settings, previous)
    return report, journal, path


def finish(data, report, journal, plan_path, verify):
    symbol, now = report['symbol'], journal['snapshotMs']
    complete = report['status'] == 'complete'
    if not verify and complete:
        store(plan_path, journal)
    prediction = None if verify else forecast(report, now)
    if prediction:
        freeze_trial(prediction, report, journal)
    history = None
    if complete:
        bars = closed(data[symbol+'_5m'], '5m', now)
        history = CandleHistory(bars, now, lambda *args: remote(symbol, *args))
    prediction, results = update_ledger(CACHE/symbol, now, prediction, history, store)
    if verify:
        return dict(symbol=symbol, beijing=stamp(now), verificationOnly=True, trackRecord=results,
                    status=report['status'], missing=report['missing'])
    decision = report['decision']
    if prediction is None:
        report['forecastSkipped'] = '核心数据不完整或15分钟ATR为零，不新增正式预测'
    if decision['state'] == 'TRIGGERED' and (not prediction or prediction['mainPlan']['action'] != decision['action']):
        decision.update(action='观望', state='NO_TRADE', conflict='触发方向未得到已锁定主预测和风控共同确认')
    return dict(report, forecast=prediction, trackRecord=results)


def stats(symbol, **options):
    if symbol.upper() == 'ALL':
        folders = sorted(path.parent for path in CACHE.glob('*USDT/predictions') if path.is_dir())
    else:
        folders = [CACHE/normalize(symbol)]
    return statistics(folders, milliseconds(), **options)


def use_hub():
    return CACHE == ROOT/'data/klines' and hub_client.CONFIG.is_file()


def publish(result, symbol):
    if use_hub():
        try:
            result['serverSync'] = hub_client.sync(CACHE/symbol, store, result.get('forecast'))
        except (OSError, EOFError, subprocess.SubprocessError, *BAD_DATA) as error:
            result['serverSync'] = dict(state='pending', reason=str(error))
    return result


def run(symbol, refresh=False, *, replay=None, verify=False, draft=False, **options):
    symbol = normalize(symbol)
    settings = dict(DEFAULTS, **options)
    if (not 0 <= settings['feeBps'] < 10000 or not 0 < settings['probeUSDT'] < math.inf or
            not 0 < settings['holdHours'] <= 24*30 or
            settings['budget'] is not None and not 0 < settings['budget'] < math.inf):
        raise ValueError('请检查费率、盘口测试金额、持有时间与风险预算')
    if replay:
        data = json.loads(Path(replay).read_bytes())
        report, _, _ = inspect_snapshot(data, symbol, data['time']['serverTime'], settings)
        report['decision']['historicalOnly'] = True
        return dict(report, via='replay', file=str(replay), historicalEstimate=forecast(report, data['time']['serverTime']))
    directory = CACHE / symbol
    latest = None if refresh or draft else max(directory.glob('*Z.json'), default=None)
    if latest:
        try:
            data = json.loads(latest.read_bytes())
            report, journal, plan_path = inspect_snapshot(data, symbol, milliseconds(), settings)
        except (OSError, *BAD_DATA):
            pass
        else:
            if report['status'] == 'complete':
                result = finish(data, report, journal, plan_path, verify)
                return publish(dict(result, via='cache', file=str(latest)), symbol)
    fallback = None
    via = 'herdr-kr'
    if use_hub():
        try:
            request = dict(action='snapshot', symbol=symbol, subscribe=not (draft or verify))
            data = hub_client.rpc(request)['data']
            report, journal, plan_path = inspect_snapshot(data, symbol, milliseconds(), settings)
            if report['missing']:
                raise ValueError('；'.join(report['missing']))
            via = 'MarketDataHub'
        except (OSError, EOFError, subprocess.SubprocessError, *BAD_DATA) as error:
            fallback = str(error)
    if via != 'MarketDataHub':
        data = remote(symbol)
        if crossed_close(data, milliseconds()):
            data = remote(symbol)
        report, journal, plan_path = inspect_snapshot(data, symbol, milliseconds(), settings)
    if draft:
        return dict(report, via=via, draftOnly=True, fallback=fallback)
    timestamp = datetime.fromtimestamp(data['time']['serverTime']/1000, timezone.utc)
    path = directory / timestamp.strftime('%Y%m%dT%H%M%S%fZ.json')
    store(path, data)
    result = finish(data, report, journal, plan_path, verify)
    return publish(dict(result, via=via, file=str(path), fallback=fallback), symbol)


def compact(value):
    if isinstance(value, float):
        return float(f'{value:.8g}')
    if isinstance(value, dict):
        return {key: compact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('symbol')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--refresh', action='store_true', help='忽略缓存，强制重新取数')
    source.add_argument('--draft', action='store_true', help='收盘前预查行情，不写快照、计划或预测')
    source.add_argument('--replay', type=Path, help='只读历史快照，不联网或写入计划')
    source.add_argument('--verify', action='store_true', help='仅补验该币到期记录，不新增预测或计划')
    source.add_argument('--stats', action='store_true', help='只读本地成绩，币种可填 ALL')
    parser.add_argument('--horizon', choices=tuple(HORIZONS), default=PRIMARY, help='统计周期，默认1h')
    parser.add_argument('--min-confidence', type=float, default=0, help='只统计置信度不低于此百分数的预测')
    parser.add_argument('--limit', type=int, default=10, help='最近明细条数')
    parser.add_argument('--errors-only', action='store_true', help='明细只列错误预测，不改变准确率分母')
    parser.add_argument('--fee-bps', type=float, default=DEFAULTS['feeBps'], help='估算单边手续费，基点')
    parser.add_argument('--probe-usdt', type=float, default=DEFAULTS['probeUSDT'], help='盘口测试金额')
    parser.add_argument('--budget', type=float, help='单笔最大风险 USDT')
    parser.add_argument('--hold-hours', type=float, default=DEFAULTS['holdHours'], help='结算成本估算时长')
    parser.add_argument('--event-risk', action='store_true', help='已有事件风险，本次只观察')
    args = parser.parse_args()
    if not 0 <= args.min_confidence <= 100 or args.limit < 1:
        parser.error('置信度范围0至100，明细条数至少为1')
    if not args.stats and (args.errors_only or args.min_confidence or args.horizon != PRIMARY or args.limit != 10):
        parser.error('统计筛选参数需与 --stats 一起使用')
    start = time.monotonic()
    try:
        if args.stats:
            result = stats(args.symbol, unit=args.horizon, minimum=args.min_confidence,
                           limit=args.limit, errors_only=args.errors_only)
        else:
            result = run(args.symbol, args.refresh, replay=args.replay, verify=args.verify, draft=args.draft, feeBps=args.fee_bps,
                         probeUSDT=args.probe_usdt, budget=args.budget, holdHours=args.hold_hours,
                         eventRisk=args.event_risk)
        result['seconds'] = round(time.monotonic()-start, 3)
        print(json.dumps(compact(result), ensure_ascii=False, allow_nan=False))
    except (OSError, subprocess.SubprocessError, hub_client.HostError, *BAD_DATA) as error:
        sys.exit(f'行情或预测记录处理失败，未使用旧报价。{error}')


if __name__ == '__main__':
    main()
