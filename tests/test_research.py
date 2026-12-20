import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import collector
import research
import storage


SYMBOL = 'BTCUSDT'
STEP = research.STEP
END = 20000*storage.DAY
NOW = END+30_000


def candle(ts, close=100, qty=10, quote=1000, buy_qty=7, buy_quote=720):
    return [ts, 100, 120, 80, close, qty, ts+STEP-1, quote, 42, buy_qty, buy_quote, 0]


def book(ts, size=2):
    return dict(kind='depth20', symbol=SYMBOL, data=dict(
        E=ts, s=SYMBOL, u=ts, b=[[100-i, size] for i in range(20)], a=[[101+i, 1] for i in range(20)]))


def forced(ts, side, qty='3', symbol=SYMBOL):
    order = dict(s=symbol, S=side, T=ts, ap='101.5', p='80', q='50', z=qty, X='PARTIALLY_FILLED')
    return dict(kind='forceOrder', symbol=symbol, data=dict(E=ts+1, o=order))


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.reader = sqlite3.connect((self.root/'market.sqlite3').as_uri()+'?mode=ro', uri=True)
        self.addCleanup(self.reader.close)
        self.reader.execute('PRAGMA query_only=ON')

    def query(self, view, hours=1, now=NOW):
        self.db.commit()
        self.reader.execute('BEGIN')
        try:
            result = research.query(self.reader, self.root, SYMBOL, view, hours, now)
            json.dumps(result, allow_nan=False)
            return result
        finally:
            self.reader.rollback()

    def test_empty_and_offline_modes_never_synthesize_observations(self):
        for view in research.VIEWS:
            for result in [self.query(view), research.query(None, self.root, SYMBOL, view, 24, NOW)]:
                self.assertFalse(result['points'])
                self.assertTrue(result['warnings'])
                self.assertIsNone(result['updated'])
        for symbol, name, hours in [(SYMBOL, 'all', 1), ('../BTCUSDT', 'flow', 1), (SYMBOL, 'flow', 96)]:
            with self.assertRaises(ValueError):
                research.query(None, self.root, symbol, name, hours, NOW)

    def test_interest_changes_skip_holes_and_funding_is_actual_settlement(self):
        for offset in (-12, -11, -9, 0, 1):
            storage.sample(self.db, SYMBOL, 'openInterestHist', END+offset*STEP,
                           dict(sumOpenInterest=str(112+offset), sumOpenInterestValue='10843'))
        for offset in (-31, -5, -1, 1):
            storage.sample(self.db, SYMBOL, 'fundingRate', END+offset*storage.DAY, dict(fundingRate='-0.0001'))
        storage.put(self.db, SYMBOL, 'mark', NOW, dict(markPrice='103', indexPrice='102.5',
                    nextFundingTime=NOW+STEP, lastFundingRate='0.0002'))
        storage.put(self.db, SYMBOL, 'openInterest', NOW, dict(openInterest='123.45'))
        result = self.query('derivatives')
        self.assertEqual([p['oi'] for p in result['points']], [101, 103, 112])
        self.assertEqual(result['points'][0]['value'], 10843)
        self.assertEqual(result['points'][0]['changePct'], 1)
        self.assertIsNone(result['points'][1]['change'])
        self.assertEqual(result['oi'], 123.45)
        self.assertEqual([row['ratePct'] for row in result['funding']], [-.01, -.01])
        self.assertEqual([result[key] for key in ('mark', 'index', 'fundingPct', 'nextFunding')],
                         [103, 102.5, .02, NOW+STEP])
        stale = self.query('derivatives', now=NOW+20001)
        self.assertIsNone(stale['mark'])
        self.assertIsNone(stale['oi'])
        self.assertIsNone(stale['nextFunding'])

    def test_ratios_are_aligned_by_timestamp_not_row_position(self):
        for name, at, value in [('globalLongShortAccountRatio', END, '2.15'),
                                ('topLongShortAccountRatio', END-STEP, '1.25'),
                                ('topLongShortPositionRatio', END, '0.91'),
                                ('topLongShortAccountRatio', END, 'NaN')]:
            storage.sample(self.db, SYMBOL, name, at, dict(longShortRatio=value))
        data = self.query('ratios')
        self.assertEqual(data['points'], [
            {'t': END-STEP, 'global': None, 'account': 1.25, 'position': None},
            {'t': END, 'global': 2.15, 'account': None, 'position': .91}])
        self.assertTrue(data['warnings'])

    def test_flow_uses_confirmed_quote_volume_resets_at_gaps_and_handles_zero(self):
        storage.save_bars(self.db, SYMBOL, '5m', [candle(END-5*STEP), candle(END-4*STEP)], NOW)
        storage.save_bars(self.db, SYMBOL, '5m', [candle(END-2*STEP, buy_quote=300),
                          candle(END-STEP, qty=0, quote=0, buy_qty=0, buy_quote=0)], NOW)
        storage.put(self.db, SYMBOL, 'kline_5m', NOW, candle(END))
        result = self.query('flow')
        first = result['points'][0]
        self.assertEqual((first['buy'], first['sell'], first['net'], first['buyPct']), (720, 280, 440, 72))
        self.assertEqual((first['buyQty'], first['sellQty'], first['ratio'], first['vwap']), (7, 3, 7/3, 100))
        self.assertEqual([row['cvd'] for row in result['points']], [440, 880, -400, -400])
        self.assertEqual([row['cvdQty'] for row in result['points']], [4, 8, 4, 4])
        self.assertIsNone(result['points'][-1]['vwap'])
        self.assertIsNone(result['points'][-1]['ratio'])
        self.assertEqual(result['updated'], END)
        self.assertIn('CVD', ''.join(result['warnings']))

    def test_basis_joins_only_same_close_in_both_markets(self):
        storage.save_bars(self.db, SYMBOL, '5m', [candle(END-2*STEP), candle(END-STEP, close=105)], NOW)
        self.assertFalse(self.query('basis')['points'])
        storage.save_bars(self.db, SYMBOL, 'spot_5m', [candle(END-STEP, buy_quote=200)], NOW)
        self.assertEqual(self.query('basis')['points'], [dict(t=END, spot=100, futures=105, basis=5,
                         basisPct=5, spotNet=-600, futuresNet=440)])

    def test_depth_reuses_real_book_without_duplicate_archiving_or_gap_fill(self):
        for ts, size in [(NOW-120000, 1), (NOW-119999, 3), (NOW-1000, 2)]:
            collector.stream_event(self.db, book(ts, size), ts)
        collector.stream_event(self.db, dict(book(NOW, 4), kind='spot_depth20'), NOW)
        result = self.query('depth')
        self.assertEqual(len(result['bids']), 20)
        self.assertEqual(result['bid'], 1910)
        self.assertEqual(result['ask'], 1055)
        self.assertAlmostEqual(result['pressurePct'], 100*1910/(1910+1055))
        self.assertEqual([x['bid'] for x in result['points']], [955, 1910])
        self.assertEqual([(x['t'], x['bids'][0]) for x in result['heat']], [(NOW-120000, [100, 1]), (NOW-1000, [100, 2])])
        self.assertEqual(self.db.execute("SELECT count(*) FROM raw_events WHERE kind LIKE 'heat%'").fetchone()[0], 0)
        self.assertFalse(self.query('depth', now=NOW+21000)['bids'])
        later = NOW+research.HEAT_STEP*research.HEAT_SLOTS
        collector.stream_event(self.db, book(later, 3), later)
        self.assertEqual(len(self.query('depth', 24, later)['heat']), 1)

    def test_heat_cache_is_bounded_and_recovers_after_reconnect(self):
        for i in range(140, -1, -1):
            ts = NOW-i*research.HEAT_STEP
            collector.stream_event(self.db, book(ts, i+1), ts)
        collector.stream_event(self.db, book(NOW-20000, 500), NOW)
        self.assertEqual(self.db.execute("SELECT count(*) FROM latest WHERE name GLOB 'heat20:*'").fetchone()[0],
                         research.HEAT_SLOTS)
        self.assertEqual(self.query('depth')['heat'][-1]['bids'][0], [100, 1])

    def test_liquidations_invert_order_side_use_filled_not_requested_sizes(self):
        for event in [forced(NOW-10, 'SELL'), forced(NOW-10, 'SELL'), forced(END-10, 'BUY', '1'),
                      forced(NOW-4, 'SELL', '0'), forced(NOW-3, 'SELL', 'NaN'),
                      forced(NOW-5, 'BUY', symbol='ETHUSDT'), forced(NOW-3_600_100, 'BUY')]:
            collector.stream_event(self.db, event, event['data']['E'])
        result = self.query('liquidations')
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['events'][0], dict(t=NOW-10, price=101.5, qty=3, side='long', value=304.5))
        self.assertEqual(result['points'], [dict(t=END-STEP, long=0, short=101.5), dict(t=END, long=304.5, short=0)])
        self.assertEqual((result['long'], result['short']), (304.5, 101.5))
        self.assertTrue(result['warnings'])

    def test_liquidations_count_every_snapshot_even_when_detail_is_capped(self):
        for i in range(125):
            stamp = NOW-(i+1)*1000
            collector.stream_event(self.db, forced(stamp, 'SELL'), stamp+1)
        result = self.query('liquidations')
        self.assertEqual(len(result['events']), 100)
        self.assertEqual(result['events'][0]['t'], NOW-1000)
        self.assertEqual(result['count'], 125)
        self.assertEqual(result['long'], 125*304.5)
        self.assertEqual(result['long'], sum(point['long'] for point in result['points']))

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'PyArrow in image and CI')
    def test_archived_and_pending_liquidations_across_midnight_are_counted_once(self):
        old = forced(END-5000, 'SELL')
        collector.stream_event(self.db, old, END-4999)
        collector.stream_event(self.db, forced(END-3000, 'BUY', symbol='ETHUSDT'), END)
        collector.stream_event(self.db, forced(END+5000, 'SELL'), NOW)
        self.db.commit()
        archive.archive_once(self.db, self.root)
        collector.stream_event(self.db, old, END-4999)
        collector.stream_event(self.db, forced(NOW-50, 'BUY'), NOW)
        result = self.query('liquidations')
        self.assertFalse(result['warnings'])
        self.assertEqual(result['count'], 3)
        self.assertEqual((result['long'], result['short']), (609, 304.5))
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 2)
        # A changed manifest identity must invalidate the cached historical result.
        self.db.execute("UPDATE archive_parts SET checksum='bad' WHERE day=?", (storage.event_day(NOW),))
        partial = self.query('liquidations')
        self.assertTrue(partial['warnings'])
        self.assertEqual(partial['count'], 2)


if __name__ == '__main__':
    unittest.main()
