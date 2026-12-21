import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import ai_market
import storage
from test_futures_analysis import END, NOW, STEP, SYMBOL, candles, sample


class MarketResearch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)
        storage.add_watch(self.db, SYMBOL, NOW)
        storage.put(self.db, '', 'clock', NOW, dict(offset=0))

    def read(self, view, args=None, now=NOW):
        self.db.commit()
        if args is None:
            args = {} if view == 'market' else {'symbol': SYMBOL}
        with closing(sqlite3.connect(self.path.as_uri()+'?mode=ro', uri=True)) as reader:
            reader.execute('PRAGMA query_only=ON')
            reader.execute('BEGIN')
            answer = ai_market.query(reader, self.root, view, args, now)
            self.assertEqual(reader.total_changes, 0)
            return json.loads(json.dumps(answer, allow_nan=False))

    def live(self):
        data = sample()
        for pair, units in storage.public.markets(SYMBOL).items():
            for frame in units:
                storage.save_bars(self.db, pair, frame, data[pair+'_'+frame], NOW, received=NOW-100)
            for name, suffix in [('ticker', '_24h'), ('mark', '_mark')]:
                storage.put(self.db, pair, name, NOW, data[pair+suffix])
        for name in ('depth', 'ticker/bookTicker', 'openInterest', 'exchangeInfo', 'fundingInfo'):
            storage.put(self.db, SYMBOL, name, NOW, data[name])
        for name in (*storage.DERIVATIVES, 'fundingRate'):
            for row in data[name]:
                storage.sample(self.db, SYMBOL, name, row.get('timestamp', END), row)

    def test_live_forecast_uses_exchange_clock_and_never_writes_or_fetches(self):
        self.live()
        storage.put(self.db, '', 'clock', NOW, dict(offset=1200))
        with patch.object(ai_market.analyze, 'remote', side_effect=AssertionError('no network')), \
                patch.object(ai_market.analyze, 'store', side_effect=AssertionError('no ledger')):
            result = self.read('snapshot')
        self.assertEqual(result['asOf'], NOW+1200)
        self.assertEqual(result['forecast']['snapshotMs'], result['asOf'])
        self.assertEqual(result['analysis']['status'], 'complete')
        self.assertFalse(result['forecast']['calibrated'])
        self.assertEqual(result['evidence']['stage'], result['forecast']['stage'])
        self.assertEqual([row['frame'] for row in result['evidence']['frames']], list(ai_market.lens.FRAMES))
        self.assertEqual(result['evidence']['net1h'], 2400)
        self.assertEqual([row['price'] for row in result['levels']], [98, 102])
        self.assertFalse((self.root/'klines').exists())
        rows = {r['symbol']: r for r in self.read('market')['rows']}
        self.assertEqual(rows[SYMBOL]['price'], 100)
        self.assertIsNone(rows['XRPUSDT']['price'])

    def test_stale_partial_and_bad_clock_fail_closed(self):
        self.live()
        self.assertIsNone(self.read('snapshot', now=NOW+21000)['forecast'])
        rows = {r['symbol']: r for r in self.read('market', now=NOW+21000)['rows']}
        self.assertIsNone(rows[SYMBOL]['price'])
        self.db.execute("DELETE FROM series WHERE symbol=? AND name='topLongShortPositionRatio'", (SYMBOL,))
        partial = self.read('snapshot')
        self.assertEqual(partial['analysis']['status'], 'partial')
        self.assertIsNone(partial['forecast'])
        self.assertIn('不能发布', partial['evidence']['warnings'][-1])
        storage.put(self.db, '', 'clock', NOW, dict(offset=3001))
        stale = self.read('snapshot')
        self.assertIsNone(stale['analysis'])
        self.assertIsNone(stale['forecast'])
        self.assertIn('时钟', ''.join(stale['evidence']['warnings']))

    def test_missing_benchmark_discloses_required_subscription(self):
        storage.remove_watch(self.db, 'BTCUSDT')
        snapshot = self.read('snapshot')
        self.assertIsNone(snapshot['forecast'])
        self.assertIn('BTCUSDT', ''.join(snapshot['evidence']['warnings']))

    def test_receipt_at_cutoff_and_revised_candles_are_excluded(self):
        rows = candles('5m', 2)
        storage.save_bars(self.db, SYMBOL, '5m', rows, NOW, received=END+1)
        rows[1][4] = 101
        storage.save_bars(self.db, SYMBOL, '5m', rows, NOW, source='rest-repair', received=END+2)
        args = dict(symbol=SYMBOL, frame='5m', limit='2')
        self.assertEqual(self.read('candles', dict(args, at=str(END+1)))['rows'], [])
        old = self.read('candles', dict(args, at=str(END+2)))
        self.assertEqual([r['close'] for r in old['rows']], [100, 100])
        self.assertEqual(old['rows'][1]['received'], END+1)
        self.assertEqual(self.read('candles', args)['rows'][1]['close'], 101)
        self.assertEqual(self.read('candles', dict(args, frame='spot_5m'))['missing'], 2)

    def test_historical_examples_exclude_current_shape_and_delayed_backfill(self):
        rows = candles('15m', 110)
        for row in rows:
            storage.save_bars(self.db, SYMBOL, '15m', [row], NOW, received=row[6]+100)
        result = self.read('history')
        examples = result['examples']
        self.assertGreaterEqual(result['recent']['count'], 5)
        self.assertTrue(all(r['end'] <= result['targetStart'] for r in examples))
        self.assertTrue(all(r['end'] <= nxt['entry'] for r, nxt in zip(examples, examples[1:])))
        self.assertEqual(result['recent']['medianPct'], 0)
        self.db.execute('UPDATE candle_revisions SET received=? WHERE symbol=?', (NOW-1, SYMBOL))
        late = self.read('history')
        self.assertEqual(late['pattern'], result['pattern'])
        self.assertEqual(late['examples'], [])
        self.assertIsNone(late['recent']['medianPct'])

    def test_quality_detects_unregistered_break_and_nonterminal_depth(self):
        minute = storage.MINUTE
        uid = 2**54
        for pos, (lo, hi) in enumerate([(uid, uid+2), (uid+5, uid+7), (uid+8, uid+9)]):
            self.db.execute('INSERT INTO warehouse_runs VALUES(?,?,?,?,?,?,?,?)',
                            ('futures', SYMBOL, lo, hi, END-(3-pos)*minute, 'day', pos, pos))
        for i, lag in [(1, 15000), (2, 15001)]:
            t = END-i*minute
            self.db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (SYMBOL, t, t+minute, t+minute-lag, 2000, 1000, 80, 10, .2, .1))
        result = self.read('quality', dict(symbol=SYMBOL, hours='1'))
        future = result['trades']['futures']
        self.assertEqual(result['openRepairs'], {})
        self.assertEqual((future['gaps'], future['missingIds']), (1, 2))
        self.assertEqual(future['examples'][0]['firstId'], str(uid+3))
        self.assertEqual(result['depth']['missingMinutes'], 59)
        self.assertEqual(result['diagnostics']['hours'], 24)
        with patch.object(ai_market, 'RUN_LIMIT', 2):
            self.assertTrue(self.read('quality')['trades']['futures']['truncated'])

    def test_closed_flows_taker_windows_and_observed_liquidations(self):
        self.live()
        self.db.execute('INSERT INTO warehouse_force VALUES(?,?,?,?,?,?)', (SYMBOL, END-STEP, END, 1000, 90, 2))
        flow = self.read('orderflow')
        self.assertEqual(flow['flow'][-1]['cvd'], 2400)
        self.assertEqual(flow['warehouse'][0]['longUsd'], 1000)
        self.assertEqual(flow['basis'], [])
        self.assertEqual(self.read('depth')['asks'], [[101, 1]])
        derivatives = self.read('derivatives')
        self.assertEqual(derivatives['taker'][-1]['t'], END)
        self.assertEqual(len(derivatives['taker']), 12)
        self.assertEqual(derivatives['funding'][-1]['ratePct'], .1)

    def test_strict_lab_and_factor_options_no_implicit_receipts(self):
        storage.save_bars(self.db, SYMBOL, '5m', candles('5m', 288), NOW, received=NOW)
        run = self.read('backtest', dict(symbol=SYMBOL, days='1'))
        self.assertEqual((run['mode'], run['funding']), ('asof', 'observed'))
        self.assertGreater(run['test']['skipped'], 0)
        self.assertIsNone(run['test']['netPct'])
        self.assertEqual(len(run['fingerprint']), 64)
        panel = self.read('features', dict(symbols=SYMBOL+',BTCUSDT', frame='5m', days='1', factor='flow'))
        self.assertEqual(panel['mode'], 'asof')
        self.assertEqual(panel['symbols'], [SYMBOL, 'BTCUSDT'])
        self.assertEqual(panel['factor'], 'flow')
        self.assertEqual(self.read('features')['symbols'], [SYMBOL])

    def test_reject_unknown_views_unwatched_symbols_and_escape_hatches(self):
        for view, args in [('market', {'symbol': SYMBOL}), ('snapshot', {'symbol': 'UNWATCHEDUSDT'}),
                           ('snapshot', {'symbol': 'BTCUSDT,ETHUSDT'}), ('features', {'symbol': 'BTCUSDT,ETHUSDT'}),
                           ('snapshot', {'symbol': SYMBOL, 'at': str(NOW)}), ('candles', {'limit': '1001'}),
                           ('candles', {'frame': 'spot_1w'}), ('history', {'at': str(NOW+1)}),
                           ('features', {'format': 'csv'}), ('features', {'symbols': 'BTCUSDT'}),
                           ('backtest', {'mode': 'latest'}), ('backtest', {'funding': 'off'}),
                           ('depth', {'hours': '999'}), ('depth', {'hours': 4}), ('unknown', {})]:
            with self.subTest(view=view, args=args), self.assertRaises(ValueError):
                self.read(view, dict({'symbol': SYMBOL}, **args))
        with self.assertRaises(ValueError):
            self.read('features', {'symbols': 'BTCUSDT,UNWATCHEDUSDT'})
