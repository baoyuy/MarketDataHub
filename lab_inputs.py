"""Bounded candle snapshots and conservative point-in-time selection for the lab."""

import json
from itertools import groupby
from typing import NamedTuple, Optional

from research import _number, _trade_flow
from storage import WIDTH


class Bar(NamedTuple):
    t: int
    open: float
    high: float
    low: float
    close: float
    quote: Optional[float]
    flow: Optional[float]


def _parse(t, raw, step):
    try:
        row = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if (type(t) is not int or t % step or not isinstance(row, list) or len(row) < 7 or
            type(row[0]) is not int or row[0] != t or type(row[6]) is not int or row[6] != t+step-1):
        return None
    op, high, low, close = map(_number, row[1:5])
    if not all((op, high, low, close)) or not low <= min(op, close) <= max(op, close) <= high:
        return None
    quote = _number(row[7]) if len(row) > 7 else None
    flow = _trade_flow(row)
    return Bar(t, op, high, low, close, quote, flow['net']/quote if flow and quote else None)


class CandleSet:
    def __init__(self, strict):
        self.current = {}
        self.versions = {} if strict else None

    @property
    def bars(self):
        return list(self.current.values())

    def known(self, t, cutoff):
        if self.versions is None:
            return None, self.current.get(t)
        for received, bar in reversed(self.versions.get(t, ())):
            if received < cutoff:
                return received, bar
        return None, None

    def at(self, t, cutoff):
        return self.known(t, cutoff)[1]


def _versions(t, chain, current, step):
    # The PREVIOUS payload sits on the *following* revision. Unknown writes
    # (e.g. after rolling back to an old writer) break proof for older values.
    versions = []
    last = None
    for index, (_, revision, received, source, _) in enumerate(chain):
        if type(revision) is not int or revision < 0 or index and revision != chain[index-1][1]+1:
            return []
        bar = _parse(t, chain[index+1][4], step) if index+1 < len(chain) else current
        if (source not in ('websocket', 'rest', 'rest-repair', 'daily') or
                type(received) is not int or received < t+step-1):
            versions.clear()
            continue
        if last is not None and received < last:
            return []
        last = received
        versions.append((received, bar))
    return versions


def load_bars(db, config, symbol, frame, digest):
    result = CandleSet(config['mode'] == 'asof')
    if db is None:
        return result
    step = WIDTH[frame.removeprefix('spot_')]
    bounds = symbol, frame, config['start'], config['end']
    expected = (config['end']-config['start'])//step
    digest.update(f'candles:{symbol}:{frame}\n'.encode())
    rows = db.execute('''SELECT opened, CASE WHEN length(CAST(payload AS BLOB))<=4096
        THEN CAST(payload AS BLOB) END FROM candles WHERE symbol=? AND frame=? AND opened>=? AND opened<?
        ORDER BY opened LIMIT ?''', (*bounds, expected+1))
    for index, (t, raw) in enumerate(rows):
        if index >= expected:
            raise ValueError('历史记录超出周期时间格，请先核查数据。')
        bar = _parse(t, raw, step)
        if bar is not None:
            result.current[t] = bar
            digest.update(f'latest:{bar}\n'.encode())
    if result.versions is None or not result.current or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candle_revisions'").fetchone():
        return result
    limit = expected*3+128
    changes = db.execute('''SELECT opened,revision,received,substr(source,1,32),
        CASE WHEN length(CAST(previous AS BLOB))<=4096 THEN CAST(previous AS BLOB) END
        FROM candle_revisions WHERE symbol=? AND frame=? AND opened>=? AND opened<?
        ORDER BY opened,revision LIMIT ?''', (*bounds, limit+1))
    total = 0
    for t, group in groupby(changes, key=lambda row: row[0]):
        chain = []
        for change in group:
            total += 1
            if total > limit or len(chain) >= 128:
                raise ValueError('修订版本过多，请缩短回测区间或核查数据。')
            chain.append(change)
        if t in result.current:
            versions = _versions(t, chain, result.current[t], step)
            # Commit to the usable chain after rejecting ambiguous history.
            # A legacy A→B→A rewrite leaves today's payload identical, but
            # invalidates the original proof. Hashing a prefix would miss it.
            digest.update(f'proof:{t}:{versions}\n'.encode())
            if versions:
                result.versions[t] = versions
    return result
