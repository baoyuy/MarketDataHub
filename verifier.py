"""Independently verify published forecasts, never generate or trade them."""

import logging
import os
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta

import alerts
import ai_reports
from storage import (DATA, MINUTE, WIDTH, atomic_json, bars_from, database, encode, get, now_ms,
                     public, tail)
from analyze import store
from evaluation import CandleHistory
from indicators import BEIJING, closed
from scorecard import accuracy, plan_stats, read_ledger, update_ledger


def verified_history(db, symbol, now):
    def fetch(frame, start, end):
        rows = bars_from(db, symbol, frame, start, end)
        if len(rows)*WIDTH[frame] != end-start:
            return public.historical(symbol, frame, start, end)
        return rows

    bars = tail(db, symbol, '5m', now, 400)
    if bars and bars[-1][6]+1 == now//WIDTH['5m']*WIDTH['5m']:
        bars = closed(bars, '5m', now)
        closes = {row[6]: float(row[4]) for row in bars}
        for frame in ('15m', '1h', '4h', '1d'):
            check = closed(tail(db, symbol, frame, now, 400), frame, now)
            if any(row[6] in closes and closes[row[6]] != float(row[4]) for row in check):
                raise ValueError('跨周期收盘不一致，暂停结算')
    elif not bars or now-bars[-1][6] > 10*MINUTE:
        bars = []
    else:
        raise ValueError('等待最新已收盘K线入库')
    return CandleHistory(bars, now, fetch)


def period_reports(folder, now):
    rows, trials = read_ledger(folder, now)
    for name, duration in [('daily', 1), ('weekly', 7)]:
        periods = {}
        for unit, group in dict(rows, plans=trials).items():
            for row in group:
                start = datetime.fromtimestamp(row['snapshotMs']/1000, BEIJING).date()
                if duration == 7:
                    start -= timedelta(days=start.weekday())
                if start not in periods:
                    periods[start] = {key: [] for key in (*rows, 'plans')}
                periods[start][unit].append(row)
        for start, selected in periods.items():
            report = dict(symbol=folder.name, period=name, start=start.isoformat(),
                          endExclusive=(start+timedelta(days=duration)).isoformat(), timezone='Asia/Shanghai',
                          horizons={unit: accuracy(selected[unit]) for unit in rows}, plans=plan_stats(selected['plans']))
            path = folder/'periods'/f"{name}-{start}.json"
            if not path.exists() or path.read_text(encoding='utf-8') != encode(report):
                atomic_json(path, report)


def verify(db, folder, now):
    history = verified_history(db, folder.name, now)
    _, result = update_ledger(folder, now, None, history, store)
    if history.warning or result['recordErrors']:
        logging.warning('%s: %s %s', folder.name, history.warning, result['recordErrors'])
    period_reports(folder, now)
    atomic_json(folder/'summary.json', result)
    return result


def watch_collector():
    # Forecast verification may wait for REST or a fresh exchange clock. Keep
    # this local heartbeat observer independent of both, with its own connection.
    while True:
        try:
            with closing(database()) as db:
                while True:
                    alerts.heartbeat(db, now_ms())
                    time.sleep(10)
        except Exception:
            logging.exception('collector heartbeat monitor unavailable')
            time.sleep(10)


def serve():
    db = database()
    threading.Thread(target=watch_collector, daemon=True, name='collector-watch').start()
    completed = {}
    failed = set()
    while True:
        now = now_ms()
        try:
            offset = get(db, '', 'clock', now, 120000)['offset']
            if abs(offset) > 3000:
                raise ValueError('交易所时钟未对齐')
            now += offset
            try:
                ai_reports.verify(db, now, fetch=public.historical)
            except Exception:
                db.rollback()
                logging.exception('research report verification delayed')
            for directory in (DATA/'klines').glob('*USDT/predictions'):
                folder = directory.parent
                key = (now//(5*MINUTE), directory.stat().st_mtime_ns)
                if completed.get(folder) == key or now % (5*MINUTE) < 5000:
                    continue
                try:
                    summary = verify(db, folder, now)
                    completed[folder] = key
                    failed.discard(folder.name)
                    if summary.get('warning') or summary['recordErrors']:
                        failed.add(folder.name)
                    logging.info('%s issued=%d checked=%d pending=%d unresolved=%d', folder.name,
                                 summary['stats']['issued'], summary['stats']['all']['total'],
                                 summary['stats']['pending'], summary['stats']['unverified'])
                except Exception:
                    failed.add(folder.name)
                    logging.exception('cannot verify %s', folder.name)
            atomic_json(DATA/'verification.json', dict(time=now, symbols=[path.name for path in completed],
                                                       failed=sorted(failed)))
        except Exception:
            logging.exception('verification cycle unavailable')
        time.sleep(10)


if __name__ == '__main__':
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    serve()
