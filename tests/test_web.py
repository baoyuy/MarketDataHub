import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage
import web
from test_futures_analysis import END, NOW as ISSUE, SYMBOL as TEST_CONTRACT, sample
import analyze
import forecast
from evaluation import classify


NOW = 1_800_000_000_000
SYMBOL = 'BTCUSDT'


class WebTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.db = storage.database(self.data/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def test_live_overview_is_read_only_and_reports_services(self):
        storage.put(self.db, '', 'collector', NOW, {'failed': [], 'waiting': [], 'queued': 2})
        storage.put(self.db, SYMBOL, 'ticker', NOW, {'lastPrice': '101.5', 'highPrice': '104',
                    'lowPrice': '98', 'priceChangePercent': '1.5', 'quoteVolume': '1000'})
        storage.put(self.db, SYMBOL, 'mark', NOW, {'markPrice': '101.4'})
        self.db.commit()
        storage.atomic_json(self.data/'verification.json', {'time': NOW, 'symbols': [SYMBOL], 'failed': []})
        result = web.overview(self.data, NOW+1000)
        self.assertEqual(result['mode'], 'live')
        self.assertEqual(result['services']['collector']['status'], 'healthy')
        self.assertEqual(result['services']['verifier']['status'], 'healthy')
        self.assertEqual(result['symbols'][0]['quote']['lastPrice'], '101.5')
        connection = web.open_database(self.data)
        self.addCleanup(connection.close)
        with self.assertRaises(sqlite3.OperationalError):
            connection.execute('INSERT INTO watch VALUES(?,?)', ('ETHUSDT', NOW))

    def test_delayed_ticker_not_masked_by_fresh_mark_or_unrelated_jobs(self):
        storage.put(self.db, '', 'collector', NOW, dict(failed=[':announcements']))
        storage.put(self.db, SYMBOL, 'ticker', NOW-21000, dict(lastPrice='100'))
        storage.put(self.db, SYMBOL, 'mark', NOW, dict(markPrice='101'))
        storage.put(self.db, 'ABCUSDT', 'market', NOW, dict(lastPrice='10'))
        storage.put(self.db, SYMBOL, 'depth', NOW, dict(bids=[[99, 1]], asks=[[100, 3]]))
        self.db.commit()
        overview = web.overview(self.data, NOW)
        self.assertEqual(overview['services']['collector']['status'], 'degraded')
        self.assertEqual([item['symbol'] for item in overview['symbols']], [SYMBOL])
        quote = overview['symbols'][0]['quote']
        self.assertFalse(quote['fresh'])
        self.assertEqual(quote['ageSec'], 21)
        self.assertEqual(web.symbol_detail(SYMBOL, self.data, NOW)['depth']['bids'], [[99, 1]])
        storage.put(self.db, SYMBOL, 'ticker', NOW, dict(lastPrice='100'))
        self.db.commit()
        self.assertTrue(web.overview(self.data, NOW)['symbols'][0]['quote']['fresh'])
        self.assertIsNone(web.symbol_detail(SYMBOL, self.data, NOW+21000)['depth'])
        self.assertEqual(web.overview(self.data, NOW+31000)['mode'], 'delayed')

    def test_ledger_score_does_not_use_a_single_day_as_all_time(self):
        data = self.data/'archive'
        folder = data/'klines'/TEST_CONTRACT
        report = analyze.summarize(sample(), TEST_CONTRACT, ISSUE)
        for timestamp in (ISSUE-storage.DAY, ISSUE):
            prediction = forecast.forecast(report, timestamp)
            storage.atomic_json(folder/'predictions'/f'{timestamp:015d}.json', prediction)
            item = prediction['horizons']['1h']
            result = classify(item, float(prediction['price']))
            storage.atomic_json(folder/'reports'/f'{timestamp:015d}.1h.json',
                                dict(symbol=TEST_CONTRACT, snapshotMs=timestamp, unit='1h', result=result))
        storage.atomic_json(folder/'periods/daily-2026-01-01.json', {'horizons': {'1h': {'issued': 1}}})
        detail = web.symbol_detail(TEST_CONTRACT, data, END + storage.DAY)
        self.assertEqual(detail['accuracy']['total'], 2)
        self.assertIsNone(detail['scorecard']['auxiliary']['15m']['accuracyPct'])
        self.assertEqual(detail['latestResults']['1h'], result)
        self.assertEqual([row['snapshotMs'] for row in detail['recentPredictions']], [ISSUE, ISSUE-storage.DAY])
        self.assertFalse((folder/'summary.json').exists())
        self.assertEqual(len(list((folder/'reports').glob('*.json'))), 2)

    def test_empty_volume_is_not_initialized_by_the_dashboard(self):
        empty = self.data/'unmounted'
        self.assertEqual(web.overview(empty, NOW)['symbols'], [])
        with self.assertRaises(FileNotFoundError):
            web.symbol_detail(SYMBOL, empty, NOW)
        self.assertFalse(empty.exists())

    def test_offline_snapshot_and_prediction_are_available(self):
        self.db.close()
        (self.data/'market.sqlite3').unlink()
        folder = self.data/'klines'/SYMBOL
        snapshot = {'time': {'serverTime': NOW}, SYMBOL+'_24h': {'lastPrice': '100', 'highPrice': '102',
                    'lowPrice': '97', 'priceChangePercent': '-1', 'quoteVolume': '50'},
                    SYMBOL+'_mark': {'markPrice': '99.9'}, SYMBOL+'_5m': [[NOW-300000, 1, 2, 1, 2, 5, NOW-1]]}
        snapshot[SYMBOL+'_5m'].append([NOW, 2, 10, 1, 10, 3, NOW+299999])
        storage.atomic_json(folder/'20270115T000000Z.json', snapshot)
        prediction = {'symbol': SYMBOL, 'snapshotMs': NOW, 'horizons': {'1h': {'direction': '上涨'}}}
        storage.atomic_json(folder/'predictions'/f'{NOW:015d}.json', prediction)
        result = web.overview(self.data, NOW+2000, include_coverage=True)
        self.assertEqual(result['mode'], 'offline')
        self.assertEqual(result['symbols'][0]['predictionCount'], 1)
        self.assertEqual(result['symbols'][0]['quote']['source'], 'snapshot')
        self.assertEqual(result['symbols'][0]['coverage']['5m']['count'], 1)
        self.assertEqual(result['symbols'][0]['trend'], [2])
        candles = web.candle_rows(SYMBOL, '5m', 120, self.data)
        self.assertEqual(len(candles['candles']), 1)
        self.assertEqual(candles['candles'][0]['close'], 2)

    def test_invalid_symbols_and_frames_are_rejected(self):
        with self.assertRaises(ValueError):
            web.symbol_detail('../BTCUSDT', self.data, NOW)
        with self.assertRaises(ValueError):
            web.candle_rows(SYMBOL, '2m', 20, self.data)

    def test_watchlist_management_validates_contracts_and_is_persistent(self):
        storage.put(self.db, '', 'perpetuals', NOW, [SYMBOL, 'ADAUSDT'])
        self.db.commit()
        result = web.update_watch(self.data, 'ADAUSDT', now=NOW)
        self.assertTrue(result['changed'])
        self.assertIn('ADAUSDT', [row['symbol'] for row in result['symbols']])
        with self.assertRaisesRegex(ValueError, '不是正在交易'):
            web.update_watch(self.data, 'FAKEUSDT', now=NOW)
        result = web.update_watch(self.data, 'ADAUSDT', remove=True)
        self.assertTrue(result['changed'])
        self.assertNotIn('ADAUSDT', [row['symbol'] for row in result['symbols']])


if __name__ == '__main__':
    unittest.main()
