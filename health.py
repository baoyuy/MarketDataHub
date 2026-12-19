"""Inspect only MarketDataHub public data and validate its most recent snapshots."""

import json

from storage import DATA, archive_status, configured_watchlist, database, get, now_ms, snapshot, watchlist
from analyze import summarize


def report():
    db = database()
    now = now_ms()
    data = dict(sizeMiB=round((DATA/'market.sqlite3').stat().st_size/1048576, 2),
                service=get(db, '', 'collector', now, 30000), archive=archive_status(db),
                permanentWatch=configured_watchlist(db), symbols={})
    heartbeat = DATA/'verification.json'
    if heartbeat.exists():
        status = json.loads(heartbeat.read_bytes())
        data['verifier'] = dict(status, ageSec=round((now-status['time'])/1000, 2))
    for symbol in watchlist(db, now):
        results = data['symbols'][symbol] = {}
        results['count'] = dict(db.execute('SELECT frame,count(*) FROM candles WHERE symbol=? GROUP BY frame', (symbol,)))
        results['series'] = dict(db.execute('SELECT name,count(*) FROM series WHERE symbol=? GROUP BY name', (symbol,)))
        results['streamAgeSec'] = {key[3:]: round((now-ts)/1000, 2) for key, ts in db.execute(
            "SELECT name,updated FROM latest WHERE symbol=? AND name LIKE 'ws:%'", (symbol,))}
        try:
            result = summarize(snapshot(db, symbol, now), symbol, now)
            results.update(status=result['status'], missing=result['missing'], spot=result['spot']['available'],
                           news=result['news']['available'], quote=result[symbol]['time'])
        except (KeyError, TypeError, ValueError, ArithmeticError, IndexError) as error:
            results.update(status='unavailable', reason=str(error))
    contracts = set(get(db, '', 'perpetuals', now, 1800000))
    recent = db.execute("SELECT symbol FROM latest WHERE name='market' AND updated>?", (now-900000,))
    data['marketSymbols'] = sum(symbol in contracts for (symbol,) in recent)
    return data


if __name__ == '__main__':
    print(json.dumps(report(), ensure_ascii=False))
