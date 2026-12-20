"""Append-only per-contract records and reproducible performance summaries."""

import json
from collections import Counter, defaultdict

from evaluation import classify, settle, settle_trial
from forecast import HORIZONS, PRIMARY, SIDES, due_at


def counts(rows):
    right = sum(row['correct'] for row in rows)
    return dict(total=len(rows), correct=right, wrong=len(rows)-right,
                accuracyPct=round(100*right/len(rows), 2) if rows else None)


def group_counts(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return {name: counts(group) for name, group in groups.items()}


def calibration(rows):
    result = {}
    for lower, upper in ((0, 50), (50, 60), (60, 70), (70, 101)):
        group = [row for row in rows if lower <= row['confidence'] < upper]
        if group:
            mean = sum(row['confidence'] for row in group)/len(group)
            result[f'{lower}-{upper-1}'] = dict(counts(group), meanEstimatePct=round(mean, 2))
    return result


def accuracy(rows):
    verified = [row for row in rows if row['status'] == 'VERIFIED']
    independent = []
    last_end = {}
    for row in verified:
        if row['snapshotMs'] >= last_end.get(row['symbol'], 0):
            independent.append(row)
            last_end[row['symbol']] = row['dueMs']
    streak = 0
    for row in reversed(verified):
        if not row['correct']:
            break
        streak += 1
    return dict(issued=len(rows), pending=sum(row['status'] == 'PENDING' for row in rows),
                unverified=sum(row['status'] == 'UNVERIFIED' for row in rows),
                all=counts(verified), recent={str(size): counts(verified[-size:]) for size in (10, 30, 100)},
                byDirection={name: counts([row for row in verified if row['direction'] == name]) for name in SIDES},
                byVersion=group_counts(verified, 'version'), byStage=group_counts(verified, 'stage'),
                calibration=calibration(verified), consecutiveCorrect=streak,
                overlapCount=sum(row['overlap'] for row in rows), nonOverlapping=counts(independent))


def plan_stats(trials):
    outcomes = Counter(trial['state'] for trial in trials)
    decided = outcomes['TARGET']+outcomes['STOP']
    priced = [trial for trial in trials if 'netR' in trial]
    return dict(total=len(trials), outcomes=dict(outcomes), decided=decided,
                winPct=round(100*outcomes['TARGET']/decided, 2) if decided else None,
                priced=len(priced), meanNetR=sum(trial['netR'] for trial in priced)/len(priced) if priced else None,
                meanNetPct=sum(trial['netPct'] for trial in priced)/len(priced) if priced else None)


def explanation(record, unit, result):
    item = record['horizons'][unit]
    if result['actual'] == '震荡':
        return '收盘未越过锁定阈值，复核是否高估趋势强度'
    sign = 1 if result['actual'] == '上涨' else -1
    support = {key: sign*(value or 0)*record['weights'][key] for key, value in item['factors'].items()}
    driver = max(support, key=support.get)
    if support[driver] > 0:
        return f'复核原有反向证据 {driver}；仅为线索，不是已证实原因'
    return '原有因子没有提示实际方向，需复核当时的量价及后续事件'


def settled(path, record, unit, history, save):
    if unit != 'plan':
        due = record['horizons'][unit]['dueMs']
        if type(due) is not int or due != due_at(record['snapshotMs'], unit):
            return dict(error='到期时间与预测周期不一致，未计分')
    if path.exists():
        stored = json.loads(path.read_bytes())
        if (stored['symbol'], stored['snapshotMs'], stored['unit']) != (record['symbol'], record['snapshotMs'], unit):
            raise ValueError('验证记录与原始预测不符')
        result = stored['result']
        if unit != 'plan':
            try:
                expected = classify(record['horizons'][unit], result.get('close'))
            except (ValueError, AttributeError):
                return dict(error='存档缺少有效收盘价，未计分')
            if result != expected or type(result['correct']) is not bool:
                return dict(error='存档结果与原预测边界或验证时间不符，未计分')
        return result
    if history is None:
        return None
    result = settle_trial(record, history) if unit == 'plan' else settle(record['horizons'][unit], history)
    if result is not None:
        save(path, dict(symbol=record['symbol'], snapshotMs=record['snapshotMs'], unit=unit, result=result))
    return result


def read_ledger(folder, now, history=None, save=None, *, evidence_for=None):
    rows = {unit: [] for unit in HORIZONS}
    trials = {}
    reports = folder/'reports'
    for path in sorted((folder/'predictions').glob('*.json')):
        record = json.loads(path.read_bytes())
        issued = record['snapshotMs']
        if record['symbol'] != folder.name or path.stem != f'{issued:015d}':
            raise ValueError('预测记录与合约或时间不符')
        if issued > now:
            continue
        for unit, item in record['horizons'].items():
            series = rows[unit]
            row = {key: record[key] for key in ('symbol', 'snapshotMs', 'issued', 'version', 'price', 'stage')}
            row.update({key: item[key] for key in ('dueMs', 'due', 'lower', 'upper', 'direction', 'confidence')})
            row.update(overlap=bool(series and series[-1]['dueMs'] > issued), status='PENDING')
            if type(item['dueMs']) is not int or item['dueMs'] != due_at(issued, unit):
                row.update(status='UNVERIFIED', recordError=True, reason='到期时间与预测周期不一致，未计分')
            elif item['dueMs'] <= now:
                result = settled(reports/f'{path.stem}.{unit}.json', record, unit, history, save)
                if result is None or 'error' in result:
                    row.update(status='UNVERIFIED', recordError=result is not None,
                               reason=result['error'] if result else '缺少已核实的到期收盘')
                else:
                    row.update(result, status='VERIFIED')
                    if unit == evidence_for:
                        # Opt-in read model; do not change summaries or stored forecasts.
                        row['factors'] = item.get('factors', {})
                        row['weights'] = record.get('weights', {})
                    if not result['correct']:
                        row['review'] = explanation(record, unit, result)
            series.append(row)
        trial = record.get('trial')
        if trial and trial['key'] not in trials:
            result = settled(reports/f'{path.stem}.plan.json', record, 'plan', history, save)
            state = 'UNVERIFIED' if now >= trial['endMs'] else 'PENDING'
            trials[trial['key']] = dict(result or {'state': state}, symbol=folder.name, snapshotMs=issued,
                                        confidence=record['horizons'][PRIMARY]['confidence'], signal=trial['key'])
    return rows, list(trials.values())


def milestones(folder, series, save):
    versions = defaultdict(list)
    created = []
    for row in series:
        if row['status'] != 'VERIFIED':
            continue
        group = versions[row['version']]
        group.append(row)
        if len(group) % 30 and len(group) != 100:
            continue
        path = folder/'reports'/f"summary-{row['version']}-{len(group)}.json"
        if not path.exists():
            save(path, dict(symbol=folder.name, version=row['version'], horizon=PRIMARY, stats=accuracy(group),
                            samples=[item['snapshotMs'] for item in group]))
            created.append(str(path))
    return created


def update_ledger(folder, now, forecast, history, save):
    if forecast:
        path = folder/'predictions'/f'{now:015d}.json'
        if path.exists():
            forecast = json.loads(path.read_bytes())
        else:
            save(path, forecast)
    rows, trials = read_ledger(folder, now, history, save)
    primary = rows[PRIMARY]
    previous = [row for row in primary if row['snapshotMs'] < now]
    resolved = [row for row in previous if row['status'] == 'VERIFIED']
    recent = accuracy(primary)
    summary = dict(primary=PRIMARY, stats=recent, plans=plan_stats(trials),
                   previous=previous[-1] if previous else None, lastVerified=resolved[-1] if resolved else None,
                   latestTrials=trials[-3:], milestones=milestones(folder, primary, save),
                   auxiliary={unit: counts([row for row in series if row['status'] == 'VERIFIED'])
                              for unit, series in rows.items() if unit != PRIMARY})
    if history is None:
        summary['warning'] = '数据不完整或跨周期收盘冲突，暂缓本轮判分和计划更新'
    elif history.warning:
        summary['warning'] = history.warning
    summary['recordErrors'] = [row for series in rows.values() for row in series if row.get('recordError')][-5:]
    return forecast, summary


def statistics(folders, now, unit=PRIMARY, minimum=0, limit=10, errors_only=False):
    combined, plans, symbols = [], [], {}
    for folder in folders:
        rows, trials = read_ledger(folder, now)
        selected = [row for row in rows[unit] if row['confidence'] >= minimum]
        symbols[folder.name] = accuracy(selected)
        combined.extend(selected)
        plans.extend(trial for trial in trials if trial['confidence'] >= minimum)
    combined.sort(key=lambda row: (row['snapshotMs'], row['symbol']))
    details = [row for row in combined if row['status'] == 'VERIFIED' and (not errors_only or not row['correct'])]
    return dict(horizon=unit, minConfidence=minimum, bySymbol=symbols, overall=accuracy(combined),
                recentRecords=details[-limit:][::-1], primaryPlans=plan_stats(plans) if unit == PRIMARY else None,
                outstanding=[row for row in combined if row['status'] != 'VERIFIED'][-limit:][::-1],
                source='本地已存档结果；不联网、不新增预测，缺失的到期记录需用 --verify 补查')
