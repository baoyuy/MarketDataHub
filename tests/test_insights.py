from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import insights
import performance
import json
import storage
from test_futures_analysis import END, NOW, STEP, SYMBOL, candles, sample
import analyze
import forecast
from evaluation import classify


class InsightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def quote(self, symbol, updated=NOW, last='110', amount='5400000'):
        storage.put(self.db, symbol, 'market', updated,
                    dict(lastPrice=last, quoteVolume=amount, priceChangePercent='-2.1'))

    def test_radar_filters_inactive_inconsistent_and_outdated_quotes(self):
        storage.put(self.db, '', 'perpetuals', NOW, [SYMBOL, 'ETHUSDT', 'XUSDT', 'CUSDT', 'YUSDT', 'ALTBTC'])
        self.quote(SYMBOL)
        self.quote('ETHUSDT', NOW-STEP)
        self.quote('XUSDT', NOW+5001)
        self.quote('CUSDT', last='NaN')
        self.quote('YUSDT', amount='-1')
        self.quote('ALTBTC')
        self.quote('OLDUSDT')  # A previously listed contract, still in the cache.
        storage.put(self.db, '', 'announcements', NOW,
                    [None, {}, *[dict(title=str(n), releaseDate=NOW-n, code='a') for n in range(11)]])
        result = insights.radar(self.db, NOW)
        self.assertFalse(result['delayed'])
        self.assertEqual(result['updated'], NOW)
        self.assertEqual([item['symbol'] for item in result['rows']], [SYMBOL])
        self.assertEqual(len(result['announcements']), 10)
        self.assertEqual(result['announcements'][0], dict(title='0', t=NOW))
        self.assertTrue(insights.radar(self.db, NOW+8*storage.MINUTE)['delayed'])
        self.assertEqual(insights.radar(None, NOW)['rows'], [])
        self.assertTrue(insights.radar(None, NOW)['delayed'])

    def test_radar_includes_exchange_wide_names_without_offering_unsupported_subscriptions(self):
        storage.put(self.db, '', 'perpetuals', NOW, [SYMBOL, '中文USDT'])
        self.quote(SYMBOL)
        self.quote('中文USDT')
        rows = insights.radar(self.db, NOW)['rows']
        self.assertEqual({row['symbol']: row['watchable'] for row in rows}, {SYMBOL: True, '中文USDT': False})

    def test_radar_uses_matching_five_minute_baselines_never_adjacent_buckets(self):
        storage.put(self.db, '', 'perpetuals', NOW, [SYMBOL])
        self.quote(SYMBOL, END-100)  # closeTime can precede the sampling bucket
        for offset, value in [(12, 88), (11, 90), (2, 95), (0, 110)]:
            storage.sample(self.db, SYMBOL, 'market5m', END-offset*STEP, [str(value), '2', '60000'])
        row = insights.radar(self.db, NOW)['rows'][0]
        self.assertEqual((row['last'], row['volume'], row['change']), (110, 5400000, -2.1))
        self.assertIsNone(row['m5'])
        self.assertEqual(row['h1'], 25)
        self.assertEqual(row['trend'][-3:], [95, None, 110])
        storage.sample(self.db, SYMBOL, 'market5m', END-STEP, ['100', '2', '60000'])
        self.assertEqual(insights.radar(self.db, NOW)['rows'][0]['m5'], 10)
        self.quote(SYMBOL, NOW, last='111')  # latest price is not represented in series yet
        row = insights.radar(self.db, NOW)['rows'][0]
        self.assertIsNone(row['m5'])
        self.assertIsNone(row['h1'])

    def test_quality_separates_delay_missing_event_and_closed_window_gaps(self):
        self.assertFalse(insights.quality(None, NOW))
        pair = storage.CORE[0]
        stamp = END+65_000
        storage.put(self.db, pair, 'ws:ticker', stamp-1500, stamp-1500)
        storage.put(self.db, pair, 'ws:markPrice', stamp-21000, {})
        storage.put(self.db, pair, 'ws:kline_5m', stamp, {})
        storage.put(self.db, pair, 'ws:spot_ticker', stamp-25000, {})
        bars = candles('5m', 12)
        storage.save_bars(self.db, pair, '5m', bars[:5], stamp)
        storage.save_bars(self.db, pair, '5m', bars[6:], stamp)
        for i in range(12):
            storage.sample(self.db, pair, 'takerlongshortRatio', END-(i+1)*STEP, {})
            storage.sample(self.db, pair, 'openInterestHist', END-i*STEP, {})
        sources = insights.quality(self.db, stamp)
        self.assertEqual([entry['symbol'] for entry in sources], list(storage.DEFAULT_WATCH))
        feeds = {item['name']: item for item in sources[0]['feeds']}
        self.assertEqual((feeds['24h 行情']['age'], feeds['24h 行情']['state']), (1.5, 'ok'))
        self.assertEqual(feeds['现货行情']['state'], 'ok')
        self.assertEqual(feeds['强平快照']['state'], 'event')
        self.assertEqual(feeds['标记价格']['state'], 'late')
        self.assertEqual(feeds['盘口']['state'], 'missing')
        self.assertEqual(feeds['5m 推送']['state'], 'ok')
        self.assertEqual(feeds['5m 收盘']['state'], 'gap')
        self.assertEqual((feeds['5m 收盘']['have'], feeds['5m 收盘']['expected']), (11, 12))
        self.assertEqual(feeds['1m 收盘']['expected'], 60)
        for key in ('历史持仓', '主动买卖比'):
            self.assertEqual((feeds[key]['time'], feeds[key]['have'], feeds[key]['state']), (END, 12, 'ok'))

    def test_older_database_does_not_infer_socket_or_archive_from_merged_quotes(self):
        pair = storage.CORE[0]
        for table in ('stream_archive', 'stream_interruptions', 'stream_watch'):
            self.db.execute('DROP TABLE '+table)
        storage.put(self.db, pair, 'depth', NOW, {})
        storage.put(self.db, pair, 'ws:depth20', NOW-120000, NOW-120000)
        storage.put(self.db, pair, 'ticker', NOW, {})
        feeds = {item['name']: item for item in insights.quality(self.db, NOW)[0]['feeds']}
        self.assertEqual(feeds['24h 行情']['state'], 'missing')
        self.assertEqual(feeds['盘口']['state'], 'late')
        for key in ('archiveAt', 'archiveThrough', 'restTime', 'wsReceived'):
            self.assertIsNone(feeds['盘口'][key])

    def test_quality_excludes_a_just_closed_bar_during_reconciliation_grace(self):
        pair = storage.CORE[0]
        bars = candles('5m', 13)
        storage.save_bars(self.db, pair, '5m', bars[:-1], NOW)

        def state(now):
            return next(row['state'] for row in insights.quality(self.db, now)[0]['feeds']
                        if row['name'] == '5m 收盘')

        self.assertEqual(state(END+8000), 'ok')
        self.assertEqual(state(END+11000), 'late')
        storage.save_bars(self.db, pair, '5m', bars[-1:], NOW)
        self.assertEqual(state(END+11000), 'ok')


class ReviewTests(unittest.TestCase):
    # Local Monday midnight, still Sunday in UTC. Group by issue day, not settlement day.
    MONDAY = int(datetime(2026, 1, 4, 16, tzinfo=timezone.utc).timestamp()*1000)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)/SYMBOL
        self.report = analyze.summarize(sample(), SYMBOL, NOW)

    def issue(self, ts, hit=None, unit='1h', corrupt=False):
        record = forecast.forecast(self.report, ts)
        storage.atomic_json(self.folder/'predictions'/f'{ts:015d}.json', record)
        if hit is not None:
            item = record['horizons'][unit]
            candidates = [item['upper']+1, item['lower']-1, record['price']]
            result = next(value for price in candidates if (value := classify(item, price))['correct'] == hit)
            if corrupt:
                result['correct'] = not hit
            storage.atomic_json(self.folder/'reports'/f'{ts:015d}.{unit}.json',
                                dict(symbol=SYMBOL, snapshotMs=ts, unit=unit, result=result))

    def test_review_uses_verified_records_and_beijing_issue_periods(self):
        now = self.MONDAY+storage.DAY
        self.issue(self.MONDAY-STEP, True)
        self.issue(self.MONDAY, False)
        self.issue(self.MONDAY+STEP)  # overdue with no evidence
        self.issue(now-1000)  # pending
        self.issue(now+1000)  # future
        before = set(self.folder.rglob('*'))
        result = insights.review(self.folder, now, '1h')
        self.assertEqual(result['total'], 2)
        self.assertEqual([item['accuracy'] for item in result['points']], [100, 50])
        self.assertEqual([item['start'] for item in result['weekly']], ['2026-01-05', '2025-12-29'])
        self.assertEqual([item['issued'] for item in result['daily']], [3, 1])
        self.assertEqual(result['daily'][0]['total'], 1)
        self.assertEqual(result['daily'][0]['accuracyPct'], 0)
        self.assertEqual(len(result['errors']), 1)
        error = result['errors'][0]
        self.assertEqual(error['snapshotMs'], self.MONDAY)
        self.assertNotEqual(error['direction'], error['actual'])
        self.assertTrue(error['review'])
        self.assertEqual(insights.review(self.folder, now, '15m')['total'], 0)
        self.assertEqual(set(self.folder.rglob('*')), before)

    def test_review_bad_records_are_not_successes_or_misses(self):
        now = self.MONDAY+storage.DAY
        self.assertFalse(insights.review(self.folder, now, '1h')['points'])
        self.assertFalse(self.folder.exists())
        self.issue(self.MONDAY, True, '4h', corrupt=True)
        self.issue(self.MONDAY+STEP, True, '4h')
        review = insights.review(self.folder, now, '4h')
        self.assertTrue(review['warning'])
        self.assertEqual(review['total'], 1)
        self.assertEqual(review['daily'][0]['accuracyPct'], 100)
        self.assertFalse(review['errors'])
        storage.atomic_json(self.folder/'predictions'/'broken.json', {})
        incomplete = insights.review(self.folder, now, '4h')
        self.assertTrue(incomplete['warning'])
        self.assertFalse(incomplete['points'])
        with self.assertRaises(ValueError):
            insights.review(self.folder, now, '1d')

    def test_review_filters_and_comparison_keep_original_ledger_untouched(self):
        start = self.MONDAY+1
        now = start+2*storage.DAY
        for i, (ts, hit) in enumerate([(start-9*storage.DAY, False),(start, True),
                                       (start+12*STEP, False), (self.MONDAY+13*STEP, True)]):
            self.issue(ts, hit)
            path = self.folder/'predictions'/f'{ts:015d}.json'
            row = json.loads(path.read_text())
            row['version'] = 'v1' if i < 2 else 'v2'
            row['horizons']['1h']['confidence'] = 45 if i == 2 else 63
            storage.atomic_json(path, row)
        before = [p.read_bytes() for p in sorted(self.folder.rglob('*.json'))]
        result = insights.review(self.folder, now, '1h', days=7)
        stats = result['performance']
        self.assertEqual(stats['all'], dict(total=3, correct=2, wrong=1, accuracyPct=66.67))
        self.assertEqual((stats['independent']['total'],stats['independent']['correct']), (2, 2))
        self.assertEqual(stats['independent']['interval'], [34.24,100])
        self.assertEqual([v['version'] for v in stats['versions']], ['v1','v2'])
        self.assertEqual(stats['versions'][1]['all']['total'], 2)
        self.assertEqual(stats['versions'][1]['disjoint']['total'], 1)
        self.assertEqual(stats['calibration']['60-69']['total'], 2)
        self.assertEqual(stats['recent']['10']['total'], 3)
        self.assertEqual(stats['streak'], 1)
        limited = insights.review(self.folder, now, '1h', days=7, minimum=50)
        self.assertEqual(limited['points'][-1]['accuracy'], 100)
        self.assertFalse(limited['errors'])
        self.assertIsNone(insights.review(self.folder,now,'4h')['performance']['plans'])
        self.assertEqual(before, [p.read_bytes() for p in sorted(self.folder.rglob('*.json'))])
        for days, minimum in [(-1,0),(8,0),(7,101),(7,41)]:
            with self.assertRaises(ValueError):
                insights.review(self.folder, now, '1h', days=days, minimum=minimum)

    def test_factors_use_only_locked_nonzero_signed_evidence(self):
        def item(score, actual, weight=10):
            return dict(actual=actual, weights={'flow':weight}, factors={'flow':score, 'unknown':1})
        records = [item(1, '上涨'),item(-1, '上涨'),item(0, '上涨'),item(None, '下跌'),
                   item(-1, '震荡'),item(1, '上涨', 0),item(-1,'下跌')]
        self.assertEqual(performance.factor_scores(records), [dict(name='flow', signals=4, flat=1, aligned=2,
                                                                  opposed=1, directionalPct=66.67)])
        self.assertIsNone(performance.interval({'total':0}))


if __name__ == '__main__':
    unittest.main()
