import hashlib
import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import official


T = 1735689600000  # 2025-01-01 UTC
DAY = '2025-01-01'
COIN = 'BTCUSDT'


def bar(t=T, scale=1):
    return f'{t*scale},2.00,3,1.0,2.1,10,{(t+60000)*scale-1},21.000,5,4,9.123456789012345678,0'


def trade(uid=10, t=T, scale=1):
    return f'{uid},2.000,3.0,100,103,{t*scale},False'


def archive(name, lines, *, extra=False, kind=zipfile.ZIP_DEFLATED):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=kind) as z:
        z.writestr(name, '\r\n'.join(lines)+'\r\n')
        if extra:
            z.writestr('extra.csv', 'foo')
    return data.getvalue()


class Response(io.BytesIO):
    def __init__(self, content, status=200, length=True):
        super().__init__(content)
        self.status = status
        self.headers = {'Content-Length': str(len(content))} if length else {}

    def getheader(self, key):
        return self.headers.get(key)


class OfficialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(official._clear)
        client = patch.object(official, 'HTTPSConnection')
        self.client = client.start()
        self.addCleanup(client.stop)
        self.http = self.client.return_value
        # The test runner may use a 32 MiB tmpfs; the live volume is separate.
        disk = patch.object(official.shutil, 'disk_usage', return_value=SimpleNamespace(free=10**12))
        self.disk = disk.start()
        self.addCleanup(disk.stop)

    def setup_file(self, lines, trades=False, *, name=None, checksum=None, day=DAY, content=None, **kwargs):
        self.stem = f'{COIN}-{"aggTrades" if trades else "1m"}-{day}'
        data = content if content is not None else archive(name or self.stem+'.csv', lines, **kwargs)
        self.digest = hashlib.sha256(data).hexdigest()
        self.meta = f'{checksum or self.digest}  {self.stem}.zip\n'.encode()
        self.http.getresponse.side_effect = [Response(self.meta), Response(data)]

    def load(self, kind='1m', market='futures', day=DAY, **kwargs):
        return official.load(self.root, market, COIN, day, kind, **kwargs)

    def test_um_candles_header_partial_day_preserves_decimal_and_no_extraction(self):
        self.setup_file(['open_time,open,high,low,close,volume,close_time,quote_volume,count,'
                         'taker_buy_volume,taker_buy_quote_volume,ignore',
                         bar(), bar(T+120000)])
        result = self.load()
        self.assertEqual(result['checksum'], self.digest)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['rows'][0], [T, '2.00', '3', '1.0', '2.1', '10', T+59999, '21.000', 5, '4',
                                              '9.123456789012345678', '0'])
        self.assertEqual(result['rows'][1][0], T+120000)
        self.assertFalse(list(self.root.iterdir()))
        path = '/data/futures/um/daily/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01-01.zip'
        self.assertEqual([call.args[1] for call in self.http.request.call_args_list], [path+'.CHECKSUM', path])
        self.assertTrue(all(call.args[0] == 'data.binance.vision' for call in self.client.call_args_list))

    def test_spot_microseconds_and_prior_year_milliseconds(self):
        self.setup_file([bar(scale=1000)])
        row = self.load(market='spot')['rows'][0]
        self.assertEqual((row[0],row[6]), (T,T+59999))
        self.setup_file([bar(T-60000)], day='2024-12-31')
        self.assertEqual(self.load(market='spot', day='2024-12-31')['rows'][0][6], T-1)
        self.setup_file([bar()])
        with self.assertRaises(ValueError):
            self.load(market='spot')

    def test_spot_trades_have_two_boolean_flags_and_microsecond_ordering(self):
        self.setup_file([trade(scale=1000).replace(str(T*1000),str(T*1000+999))+',true'], trades=True)
        result = self.load('aggTrade', 'spot', start_id=10, end_id=10)
        self.assertEqual(result['rows'], [dict(a=10,p='2.000',q='3.0',f=100,l=103,T=T,T_us=T*1000+999,m=False,M=True)])
        self.assertEqual(self.http.request.call_args.args[1],
                         '/data/spot/daily/aggTrades/BTCUSDT/BTCUSDT-aggTrades-2025-01-01.zip')

    def test_futures_range_inclusive_cache_and_replacement(self):
        self.setup_file(['agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker',
                         trade(1),trade(3),trade(4),trade(5)], trades=True)
        result = self.load('aggTrade', start_id=2, end_id=4)
        self.assertEqual([r['a'] for r in result['rows']], [3,4])
        self.assertEqual(result['total'], 4)
        self.assertNotIn('M', result['rows'][0])
        self.http.getresponse.side_effect = [Response(self.meta)]
        self.assertEqual(self.load('aggTrade', start_id=2, end_id=2)['rows'], [])
        self.assertEqual(self.http.request.call_count, 3)
        self.setup_file([trade(2)], trades=True)
        self.assertEqual(self.load('aggTrade', start_id=2, end_id=2)['rows'][0]['a'], 2)
        self.assertEqual(self.http.request.call_count, 5)

    def test_reject_malformed_bars_and_duplicates(self):
        for lines in (['open_time', bar()], [bar(),bar()], [bar(T+60000),bar()], [bar(T-60000)], [bar(T+1)],
                      [bar().replace('2.00','5.00')], [bar().replace('2.00','NaN')],
                      [bar().replace('2.00','1e2')], [bar().replace('59999', '59998')], ['x'*1025]):
            self.setup_file(lines)
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                self.load()

    def test_cached_crc_failure_evicts_zip_before_next_retry(self):
        self.setup_file([trade()], trades=True, kind=zipfile.ZIP_STORED)
        self.load('aggTrade', start_id=1, end_id=2)
        f = official._cached[1]
        f.seek(0)
        f.seek(f.read().index(trade().encode()))
        f.write(b'9')
        self.http.getresponse.side_effect = [Response(self.meta)]
        with self.assertRaisesRegex(ValueError, 'ZIP'):
            self.load('aggTrade', start_id=1, end_id=2)
        self.assertIsNone(official._cached)
        self.assertTrue(f.closed)

    def test_index_validates_day_once_then_reads_only_the_requested_blocks(self):
        ids = range(2, 6600, 2)
        self.setup_file([trade(uid) for uid in ids], trades=True)
        with patch.object(official, '_parse', wraps=official._parse) as parse:
            packet = self.load('aggTrade', start_id=0, end_id=3)
            self.assertEqual(packet['total'], len(ids))
            self.assertEqual([r['a'] for r in packet['rows']], [2])
            self.http.getresponse.side_effect = [Response(self.meta)]
            for first, last, digest in ((2048, 4100, self.digest), (2053, 2053, self.digest),
                                        (6499, 6800, None), (6599, 7000, self.digest)):
                packet = self.load('aggTrade', start_id=first, end_id=last, cached_checksum=digest)
                self.assertEqual([r['a'] for r in packet['rows']], [i for i in ids if first <= i <= last])
                self.assertEqual(packet['total'], len(ids))
            self.assertIsNone(self.load('aggTrade', start_id=10, end_id=10, cached_checksum='0'*64))
            self.assertIsNone(self.load('aggTrade', 'spot', start_id=10, end_id=10, cached_checksum=self.digest))
            self.assertEqual(parse.call_count, 1)
        self.assertEqual(self.http.request.call_count, 3)
        self.assertFalse(list(self.root.iterdir()))

    def test_small_index_budget_keeps_verified_zip_and_never_serves_partial_index(self):
        self.setup_file([trade(i) for i in range(1, 1281)], trades=True)
        with patch.object(official, 'MAX_INDEX', 1):
            self.assertEqual(self.load('aggTrade', start_id=1280, end_id=1280)['total'], 1280)
            self.assertIsNone(self.load('aggTrade', start_id=1, end_id=1, cached_checksum=self.digest))
            self.http.getresponse.side_effect = [Response(self.meta)]
            self.assertEqual(self.load('aggTrade', start_id=33, end_id=33)['rows'][0]['a'], 33)
        self.assertEqual(self.http.request.call_count, 3)

    def test_corrupt_trailer_or_stop_discards_all_earlier_blocks(self):
        lines = [trade(i) for i in range(1, 1200)]
        self.setup_file(lines + [trade(1200,T-1)], trades=True)
        with self.assertRaises(ValueError):
            self.load('aggTrade', start_id=1, end_id=2)
        self.assertIsNone(official._cached)
        self.setup_file(lines, trades=True)
        stop = threading.Event()
        original = official._TradeIndex.flush

        def cancel(index):
            original(index)
            stop.set()

        with patch.object(official._TradeIndex, 'flush', cancel), self.assertRaises(InterruptedError):
            self.load('aggTrade', start_id=1, end_id=2, stop=stop)
        self.assertIsNone(official._cached)
        self.assertFalse(list(self.root.iterdir()))

    def test_malformed_trades_anywhere_in_file_are_not_silently_accepted(self):
        for line in [trade(1),trade(2,T-1),trade(2,T+86400000),trade(2).replace('False','1'),
                     trade(2).replace('2.000','0'),trade(2).replace('103,','99,'),trade(2)+',true']:
            self.setup_file([trade(1),line], trades=True)
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.load('aggTrade', start_id=1, end_id=1)
        with patch.object(official, 'MAX_TRADES', 1), self.assertRaisesRegex(ValueError, '过多'):
            self.setup_file([trade(1),trade(2)], trades=True)
            self.load('aggTrade', start_id=1, end_id=2)

    def test_reject_invalid_queries_before_network(self):
        for changes in [dict(symbol='../BTCUSDT'),dict(market='x'),dict(kind='15m'),dict(day='2025-02-29'),
                        dict(day='20250101'),dict(day='2100-01-01'),dict(start_id=1),dict(kind='aggTrade'),
                        dict(kind='aggTrade',start_id=0,end_id=10000),dict(kind='aggTrade',start_id=True,end_id=1)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                official.load(self.root, **dict(dict(market='spot', symbol=COIN, kind='1m', day=DAY), **changes))
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            self.load(stop=stop)
        self.client.assert_not_called()

    def test_checksum_redirect_and_resource_limits(self):
        for status in (302,404,429):
            self.http.getresponse.side_effect = [Response(b'', status)]
            with self.subTest(status=status), self.assertRaises(HTTPError) as cm:
                self.load()
            self.assertEqual(cm.exception.code,status)
        self.http.getresponse.side_effect = [Response(b'0'*64+b'  other.zip')]
        with self.assertRaisesRegex(ValueError, 'CHECKSUM'):
            self.load()
        self.setup_file([bar()], checksum='0'*64)
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.load()
        for config in [dict(name='../other.csv'),dict(extra=True),dict(content=b'bad'),dict(kind=zipfile.ZIP_BZIP2)]:
            self.setup_file([bar()], **config)
            with self.subTest(config=config), self.assertRaises(ValueError):
                self.load()
        for key in ('MAX_DOWNLOAD','MAX_CSV'):
            self.setup_file([bar()])
            with patch.object(official,key,8), self.assertRaises(ValueError):
                self.load()
        self.http.getresponse.side_effect = [Response(b'0'*1025, length=False)]
        with self.assertRaises(ValueError):
            self.load()
        self.disk.return_value.free = 100
        self.setup_file([bar()])
        with self.assertRaisesRegex(OSError,'余量'):
            self.load()
        self.assertFalse(list(self.root.iterdir()))
