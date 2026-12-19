"""Read Binance public USDT perpetual data in one batch, locally or over SSH stdin."""

import json
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor


BASE = 'https://fapi.binance.com'
SPOT = 'https://api.binance.com'
ANNOUNCEMENTS = 'https://www.binance.com'
BTC = 'BTCUSDT'
INTERVALS = {'5m': 5, '15m': 15, '1h': 60, '4h': 240, '1d': 1440}
RATIOS = ('globalLongShortAccountRatio', 'topLongShortAccountRatio', 'topLongShortPositionRatio')


def markets(symbol):
    return {BTC: ('15m', '1h', '4h'), symbol: tuple(INTERVALS)}


def requests_for(symbol):
    jobs = {}
    for pair, intervals in markets(symbol).items():
        for interval in intervals:
            jobs[pair + '_' + interval] = ('/fapi/v1/klines', dict(symbol=pair, interval=interval, limit=400))
        jobs[pair + '_24h'] = ('/fapi/v1/ticker/24hr', dict(symbol=pair))
        jobs[pair + '_mark'] = ('/fapi/v1/premiumIndex', dict(symbol=pair))
    for name in ('openInterestHist', 'takerlongshortRatio', *RATIOS):
        jobs[name] = ('/futures/data/' + name, dict(symbol=symbol, period='5m', limit=300))
    for name, params in [('openInterest', {}), ('fundingRate', {'limit': 1000}),
                         ('depth', {'limit': 100}), ('ticker/bookTicker', {})]:
        jobs[name] = ('/fapi/v1/' + name, dict(symbol=symbol, **params))
    jobs['exchangeInfo'] = ('/fapi/v1/exchangeInfo', {})
    jobs['fundingInfo'] = ('/fapi/v1/fundingInfo', {})
    return jobs


def collect(symbol):
    def read(path, params):
        origin = SPOT if path.startswith('/api/') else BASE
        if path.startswith('/bapi/'):
            origin = ANNOUNCEMENTS
        url = origin + path + ('?' + urllib.parse.urlencode(params) if params else '')
        with urllib.request.urlopen(url, timeout=6 if origin == BASE else 2.5) as response:
            return json.load(response)

    snapshot = {'source': BASE, 'startedAt': read('/fapi/v1/time', {})['serverTime']}
    jobs = requests_for(symbol)
    jobs['fundingRate'][1]['startTime'] = snapshot['startedAt'] - 31*86400000
    jobs = {'announcements': ('/bapi/composite/v1/public/cms/article/list/query',
                             dict(type=1, pageNo=1, pageSize=10)), **jobs}
    jobs['spotInfo'] = ('/api/v3/exchangeInfo', dict(symbol=symbol))
    jobs['spot5m'] = ('/api/v3/klines', dict(symbol=symbol, interval='5m', limit=60))

    def fetch(name):
        try:
            payload = read(*jobs[name])
            if jobs[name][0].endswith('/klines'):
                width = INTERVALS[jobs[name][1]['interval']]*60_000
                if not payload or payload[-1][0] < snapshot['startedAt']//width*width:
                    raise ValueError('等待交易所发布下一根 K 线')
            if name == 'announcements':
                payload = [{field: article[field] for field in ('title', 'code', 'releaseDate')}
                           for catalog in payload['data']['catalogs'] for article in catalog['articles']]
            if name == 'spotInfo':
                pair = payload['symbols'][0]
                payload = {field: pair[field] for field in ('symbol', 'baseAsset', 'quoteAsset', 'status')}
            if name == 'exchangeInfo':
                payload = payload['symbols']
            if name in ('exchangeInfo', 'fundingInfo'):
                payload = [row for row in payload if row['symbol'] == symbol]
            return name, payload
        except (OSError, ValueError, TypeError, KeyError, IndexError) as error:
            return name, {'error': str(error)}

    with ThreadPoolExecutor(max_workers=6) as workers:
        snapshot.update(workers.map(fetch, jobs))
    snapshot['time'] = read('/fapi/v1/time', {})
    return snapshot


def historical(symbol, interval, start, end):
    width = {'1m': 60_000, '5m': 300_000}[interval]
    if not 0 < end-start <= 500*width:
        raise ValueError('历史请求窗口异常')
    params = dict(symbol=symbol, interval=interval, startTime=start, endTime=end, limit=501)
    with urllib.request.urlopen(BASE+'/fapi/v1/klines?'+urllib.parse.urlencode(params), timeout=6) as response:
        rows = json.load(response)
        if not rows or rows[-1][0] != end:
            raise ValueError('尚未确认历史 K 线收盘')
        return rows[:-1]


if __name__ == '__main__':
    snapshot = (collect(sys.argv[1]) if len(sys.argv) == 2 else
                historical(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])))
    print(json.dumps(snapshot, separators=(',', ':')))
