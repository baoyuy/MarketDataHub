"""Descriptive scores over verified, frozen forecasts. Never refit or resettle them."""

import math
from collections import defaultdict

from storage import DAY
from scorecard import accuracy, counts, plan_stats


def select(rows, now, days, minimum):
    return [r for r in rows if r['confidence'] >= minimum and (not days or r['snapshotMs'] >= now-days*DAY)]


def disjoint(rows):
    # Input is chronological and restricted to one symbol and one horizon. Use
    # the locked due time (rounded to a 5m boundary), not issue time + horizon.
    end = 0
    for row in rows:
        if row['snapshotMs'] >= end:
            yield row
            end = row['dueMs']


def interval(stats):
    """Wilson 95% interval. A sample-size aid, not a forecast guarantee."""
    n = stats['total']
    if not n:
        return None
    p, z = stats['correct']/n, 1.95996398454
    mid = p+z*z/(2*n)
    half = z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))
    return [round(100*max(0, min(1, x/(1+z*z/n))), 2) for x in (mid-half, mid+half)]


def factor_scores(rows):
    # Evaluate the signed evidence as it was issued, even if a newer rule uses
    # different weights. An absent/neutral signal cannot be a directional hit.
    samples = defaultdict(list)
    for row in rows:
        if not isinstance(row['factors'], dict) or not isinstance(row['weights'], dict):
            continue
        for name, score in row['factors'].items():
            weight = row['weights'].get(name)
            if not all(type(v) in (int, float) and math.isfinite(v) for v in (score, weight)):
                continue
            signed = score*weight
            if not signed or not math.isfinite(signed):
                continue
            actual = row['actual']
            samples[name].append(None if actual == '震荡' else (signed > 0) == (actual == '上涨'))
    results = []
    for name, values in sorted(samples.items()):
        aligned, opposed = values.count(True), values.count(False)
        n = aligned+opposed
        results.append(dict(name=name, signals=len(values), flat=len(values)-n, aligned=aligned, opposed=opposed,
                            directionalPct=round(100*aligned/n, 2) if n else None))
    return results


def report(rows, trials):
    summary = accuracy(rows)
    verified = [r for r in rows if r['status'] == 'VERIFIED']
    independent = list(disjoint(verified))
    summary['nonOverlapping']['interval'] = interval(summary['nonOverlapping'])
    versions = defaultdict(list)
    for row in rows:
        versions[row['version']].append(row)
    versions_report = []
    for name, group in versions.items():
        resolved = [r for r in group if r['status'] == 'VERIFIED']
        reduced = counts(list(disjoint(resolved)))
        versions_report.append(dict(version=name, first=group[0]['snapshotMs'], last=group[-1]['snapshotMs'],
                                    issued=len(group), all=counts(resolved), disjoint=reduced, interval=interval(reduced)))
    # Stage and direction counts are descriptive; the full overlap indicator
    # from the source ledger may include out-of-scope records after filtering.
    return dict(issued=summary['issued'], pending=summary['pending'], unverified=summary['unverified'],
                all=summary['all'], recent=summary['recent'], independent=summary['nonOverlapping'],
                streak=summary['consecutiveCorrect'], directions=summary['byDirection'], stages=summary['byStage'],
                calibration=summary['calibration'], versions=versions_report, factors=factor_scores(independent),
                plans=plan_stats(trials) if trials is not None else None)
