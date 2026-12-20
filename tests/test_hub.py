import json
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage
import analyze
import archive
import bridge
import collector
import evaluation
import forecast
import hub_client
import verifier
from risk import evaluate
from test_futures_analysis import END, NOW, STEP, SYMBOL, candles, sample


def next_bar():
    row = candles('5m', 1)[0]
    row[0], row[6] = END, END+STEP-1
    return row


class HubTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.local = self.root/'mac'/SYMBOL
        self.server = self.root/'server'/SYMBOL

    def record(self, issued):
        record = forecast.forecast(analyze.summarize(sample(), SYMBOL, NOW), issued)
        analyze.store(self.local/'predictions'/f'{issued:015d}.json', record)
        return record

    def test_wal_and_only_closed_contiguous_candles(self):
        self.assertEqual(self.db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        rows = candles('5m', 400)
        self.assertEqual(storage.save_bars(self.db, SYMBOL, '5m', rows+[next_bar()], NOW), 400)
        storage.put(self.db, SYMBOL, 'confirmed:5m', END, END)
        self.db.execute('DELETE FROM candles WHERE opened=?', (END-3*STEP,))
        self.assertEqual(storage.missing_start(self.db, SYMBOL, '5m', END, 400), END-3*STEP)
        with patch.object(collector, 'request', return_value=rows[-3:]+[next_bar()]) as request:
            collector.backfill(self.db, SYMBOL, '5m', NOW)
            self.assertEqual(request.call_args.kwargs['startTime'], END-3*STEP)
            collector.backfill(self.db, SYMBOL, '5m', NOW)
            self.assertEqual(request.call_count, 1)
        self.assertEqual(storage.tail(self.db, SYMBOL, '5m', NOW, 401), rows)
        self.assertEqual(storage.get(self.db, SYMBOL, 'indicator:5m', NOW, STEP)['close'], 100)

    def test_partial_exchange_close_is_never_committed(self):
        rows = candles('5m', 400)
        with patch.object(collector, 'request', return_value=rows), self.assertRaises(ValueError):
            collector.backfill(self.db, SYMBOL, '5m', NOW)
        self.assertFalse(storage.tail(self.db, SYMBOL, '5m', NOW, 400))
        rows[-1][4] = 101
        with patch.object(collector, 'request', return_value=rows+[next_bar()]):
            collector.backfill(self.db, SYMBOL, '5m', NOW)
        self.assertEqual(storage.tail(self.db, SYMBOL, '5m', NOW, 1)[0][4], 101)

    def test_restarting_stream_does_not_hide_long_gap(self):
        before = END-600*STEP
        storage.put(self.db, SYMBOL, 'confirmed:5m', before, before)
        rows = candles('5m', 600)
        storage.save_bars(self.db, SYMBOL, '5m', rows[-1:], NOW)
        self.assertEqual(storage.missing_start(self.db, SYMBOL, '5m', END, 400), before)
        with patch.object(collector, 'request', side_effect=[rows[:499], rows[498:]+[next_bar()]]):
            collector.backfill(self.db, SYMBOL, '5m', NOW)
        self.assertEqual(storage.bars_from(self.db, SYMBOL, '5m', before, END), rows)

    def test_feed_age_watch_limit_and_expiration(self):
        storage.put(self.db, SYMBOL, 'ticker', NOW, 99)
        storage.put(self.db, SYMBOL, 'ticker', NOW-100, 98)
        self.assertEqual(storage.get(self.db, SYMBOL, 'ticker', NOW, 15000), 99)
        with self.assertRaises(ValueError):
            storage.get(self.db, SYMBOL, 'ticker', NOW+15001, 15000)
        for index in range(15):
            self.db.execute('INSERT INTO watch VALUES(?,?)', (f'TEST{index}USDT', NOW+index))
        self.assertEqual(len(storage.watchlist(self.db, NOW)), 18)
        self.assertEqual(storage.watchlist(self.db, NOW+15), storage.CORE+storage.WATCH)

    def test_permanent_watch_configuration_survives_and_controls_stream(self):
        self.assertEqual([row['symbol'] for row in storage.configured_watchlist(self.db)], list(storage.DEFAULT_WATCH))
        self.assertTrue(storage.add_watch(self.db, 'ada/usdt', NOW))
        self.assertFalse(storage.add_watch(self.db, 'ADAUSDT', NOW+1))
        self.assertIn('ADAUSDT', storage.watchlist(self.db, NOW))
        self.assertTrue(storage.remove_watch(self.db, 'BTCUSDT'))
        self.assertNotIn('BTCUSDT', storage.watchlist(self.db, NOW))
        self.db.commit()
        reopened = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(reopened.close)
        self.assertIn('ADAUSDT', storage.watchlist(reopened, NOW))
        self.assertNotIn('BTCUSDT', storage.watchlist(reopened, NOW))
        with self.assertRaises(ValueError):
            storage.add_watch(self.db, '../BTCUSDT', NOW)

    def test_full_stream_events_are_durable_and_deduplicated(self):
        trade = dict(s=SYMBOL, E=NOW, T=NOW-1, a=123, p='100.1', q='2.5', m=True, f=120, l=123)
        event = dict(symbol=SYMBOL, kind='aggTrade', data=trade)
        with self.db:
            collector.stream_event(self.db, event, NOW)
            collector.stream_event(self.db, event, NOW)
        self.assertEqual(self.db.execute("SELECT count(*) FROM raw_events WHERE kind='aggTrade'").fetchone()[0], 1)
        latest = storage.get(self.db, SYMBOL, 'aggTrade', NOW, 1000)
        self.assertEqual((latest['id'], latest['quantity'], latest['maker']), (123, '2.5', True))
        order = dict(s=SYMBOL, S='SELL', o='LIMIT', f='IOC', q='3', p='99', ap='99.1', X='FILLED', z='3', T=NOW)
        with self.db:
            collector.stream_event(self.db, dict(symbol=SYMBOL, kind='forceOrder', data=dict(E=NOW, o=order)), NOW)
        self.assertEqual(storage.get(self.db, SYMBOL, 'liquidation', NOW, 1000)['side'], 'SELL')
        self.assertEqual(self.db.execute("SELECT count(*) FROM raw_events WHERE kind='forceOrder'").fetchone()[0], 1)

    def test_archive_batch_is_committed_only_after_part_write(self):
        with self.db:
            storage.queue_event(self.db, 'websocket', 'futures', SYMBOL, 'aggTrade', NOW, NOW, {'a': 1}, '1')
            storage.queue_event(self.db, 'websocket', 'spot', SYMBOL, 'depth20', NOW, NOW, {'u': 2}, '2')

        def write_part(root, group, rows):
            relative = Path('archive')/group[0]/group[1]/f'{group[2]}.parquet'
            target = root/relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b'parquet-test')
            return relative.as_posix(), target.stat().st_size, 'checksum', None

        with patch.object(archive, '_write_part', side_effect=write_part):
            self.assertEqual(archive.archive_once(self.db, self.root), 2)
        status = storage.archive_status(self.db)
        self.assertEqual((status['pendingRows'], status['parts'], status['archivedRows']), (0, 2, 2))
        self.assertEqual(len(list((self.root/'archive').rglob('*.parquet'))), 2)

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
    def test_real_parquet_archive_round_trip(self):
        import pyarrow.parquet as parquet
        with self.db:
            storage.queue_event(self.db, 'websocket', 'futures', SYMBOL, 'aggTrade', NOW, NOW,
                                {'a': 99, 'p': '100.5'}, '99')
        self.assertEqual(archive.archive_once(self.db, self.root), 1)
        path = next((self.root/'archive').rglob('*.parquet'))
        table = parquet.read_table(path)
        self.assertEqual(table.num_rows, 1)
        self.assertEqual(json.loads(table.column('payload')[0].as_py())['a'], 99)

    def test_derivative_windows_use_exchange_timestamp_conventions(self):
        for name, offset in [('takerlongshortRatio', STEP), ('openInterestHist', 0)]:
            rows = [dict(timestamp=END-offset-index*STEP, symbol=SYMBOL, buySellRatio='1', sumOpenInterest='100')
                    for index in (2, 1, 0)]
            storage.sample(self.db, SYMBOL, name, rows[1]['timestamp'], rows[1])
            with patch.object(collector, 'now_ms', return_value=NOW), patch.object(collector, 'request', return_value=rows) as fetch:
                collector.collect_symbol(self.db, SYMBOL, name)
                self.assertEqual(fetch.call_args.kwargs['startTime'], END-2*STEP)
                self.assertEqual(fetch.call_args.kwargs['limit'], 3)
            self.assertEqual(storage.recent_series(self.db, SYMBOL, name, 3), rows)

    def test_statistics_delay_keeps_latest_published_values(self):
        row = dict(timestamp=END-STEP, symbol=SYMBOL, sumOpenInterest='100')
        with patch.object(collector, 'now_ms', return_value=NOW), patch.object(collector, 'request', return_value=[row]), \
                self.assertRaises(collector.PublicationPending):
            collector.collect_symbol(self.db, SYMBOL, 'openInterestHist')
        self.assertEqual(storage.recent_series(self.db, SYMBOL, 'openInterestHist', 1), [row])

    def test_public_snapshot_round_trip_and_clock_drift(self):
        data = sample()
        storage.put(self.db, '', 'clock', NOW, dict(offset=0))
        for pair, units in storage.public.markets(SYMBOL).items():
            for frame in units:
                storage.save_bars(self.db, pair, frame, data[pair+'_'+frame], NOW)
            for name, suffix in [('ticker', '_24h'), ('mark', '_mark')]:
                storage.put(self.db, pair, name, NOW, data[pair+suffix])
        for name in ('depth', 'ticker/bookTicker', 'openInterest', 'exchangeInfo', 'fundingInfo'):
            storage.put(self.db, SYMBOL, name, NOW, data[name])
        for name in (*storage.DERIVATIVES, 'fundingRate'):
            for row in data[name]:
                storage.sample(self.db, SYMBOL, name, row.get('timestamp', END), row)
        result = analyze.summarize(storage.snapshot(self.db, SYMBOL, NOW), SYMBOL, NOW)
        self.assertEqual(result['status'], 'complete')
        storage.put(self.db, '', 'clock', NOW, dict(offset=3001))
        with self.assertRaises(ValueError):
            storage.snapshot(self.db, SYMBOL, NOW)

    def test_stale_or_incomplete_hub_falls_back_without_draft_writes(self):
        stale, missing = sample(), sample()
        stale['time']['serverTime'] -= 20001
        missing[SYMBOL+'_15m'].pop()
        with patch.object(analyze, 'CACHE', self.local.parent), patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'use_hub', return_value=True), patch.object(analyze, 'remote', return_value=sample()) as fetch, \
                patch.object(hub_client, 'rpc', side_effect=[dict(data=stale), dict(data=missing), dict(data=sample()),
                                                           hub_client.HostError('host key')]) as rpc:
            for _ in range(2):
                result = analyze.run(SYMBOL, draft=True)
                self.assertEqual(result['via'], 'herdr-kr')
                self.assertTrue(result['fallback'])
            self.assertEqual(analyze.run(SYMBOL, draft=True)['via'], 'MarketDataHub')
            with self.assertRaises(hub_client.HostError):
                analyze.run(SYMBOL, draft=True)
            self.assertEqual(fetch.call_count, 2)
            self.assertFalse(rpc.call_args.args[0]['subscribe'])
            self.assertFalse(self.local.exists())

    def test_sync_upload_retry_conflicts_and_path_validation(self):
        record = self.record(NOW)
        with patch.object(hub_client, 'rpc', side_effect=lambda payload: bridge.synchronize(self.server, payload)):
            self.assertEqual(hub_client.sync(self.local, analyze.store)['forecasts'], 1)
            self.assertEqual(hub_client.sync(self.local, analyze.store, record)['downloaded'], 0)
            self.assertEqual(hub_client.manifest(self.local), hub_client.manifest(self.server))
            with self.assertRaises(ValueError):
                hub_client.sync(self.local, analyze.store, dict(record, price=101))
            name = next(iter(hub_client.manifest(self.server)))
            with self.assertRaises(ValueError):
                bridge.synchronize(self.server, dict(known={name: 'conflict'}, upload={}))
        with self.assertRaises(ValueError):
            bridge.synchronize(self.server, dict(known={'predictions/../escape.json': 'invalid'}, upload={}))
        with self.assertRaises(ValueError):
            bridge.dispatch(dict(symbol='../BTCUSDT', action='sync'))

    def test_server_grades_only_due_horizons_and_syncs_periods(self):
        record = self.record(NOW-5*STEP)
        for frame in storage.public.INTERVALS:
            storage.save_bars(self.db, SYMBOL, frame, candles(frame, 100), NOW)
        with patch.object(hub_client, 'rpc', side_effect=lambda payload: bridge.synchronize(self.server, payload)), \
                patch.object(storage.public, 'historical', side_effect=AssertionError('unexpected REST')):
            hub_client.sync(self.local, analyze.store, record)
            summary = verifier.verify(self.db, self.server, NOW)
            self.assertEqual(summary['stats']['pending'], 1)
            self.assertIsNone(summary['stats']['all']['accuracyPct'])
            self.assertEqual(summary['auxiliary']['15m']['total'], 1)
            self.assertEqual(summary['auxiliary']['4h']['total'], 0)
            self.assertEqual(summary['plans']['total'], 0)
            self.assertEqual(hub_client.sync(self.local, analyze.store)['downloaded'], 3)
            verifier.verify(self.db, self.server, NOW)
            self.assertEqual(hub_client.sync(self.local, analyze.store)['downloaded'], 0)
        self.assertEqual(len(list((self.server/'predictions').glob('*.json'))), 1)
        for path in (self.local/'periods').glob('*.json'):
            summary = json.loads(path.read_bytes())
            self.assertEqual(summary['timezone'], 'Asia/Shanghai')
            self.assertEqual(summary['horizons']['1h']['all']['total'], 0)
            self.assertEqual(summary['horizons']['15m']['all']['total'], 1)

    def test_old_forecasts_regenerate_daily_and_weekly_reports(self):
        self.record(NOW-20*storage.DAY)
        verifier.period_reports(self.local, NOW)
        periods = list((self.local/'periods').glob('*.json'))
        self.assertEqual(len(periods), 2)
        for path in periods:
            summary = json.loads(path.read_bytes())['horizons']['1h']
            self.assertEqual(summary['unverified'], 1)
            self.assertEqual(summary['all']['total'], 0)

    def test_all_due_horizons_survive_resynchronization(self):
        record = self.record(END-48*STEP)
        for frame in storage.public.INTERVALS:
            storage.save_bars(self.db, SYMBOL, frame, candles(frame, 100), NOW)
        with patch.object(hub_client, 'rpc', side_effect=lambda payload: bridge.synchronize(self.server, payload)):
            hub_client.sync(self.local, analyze.store, record)
            result = verifier.verify(self.db, self.server, NOW)
            self.assertEqual(result['stats']['all']['total'], 1)
            self.assertEqual(result['stats']['pending'], 0)
            self.assertEqual(hub_client.sync(self.local, analyze.store)['downloaded'], 5)
            self.assertEqual(hub_client.sync(self.local, analyze.store)['downloaded'], 0)
        with patch.object(analyze, 'CACHE', self.local.parent), patch.object(analyze, 'milliseconds', return_value=NOW):
            for unit, item in record['horizons'].items():
                details = analyze.stats(SYMBOL, unit=unit)['recentRecords']
                self.assertEqual(len(details), 1)
                self.assertEqual(details[0]['dueMs'], item['dueMs'])
                self.assertEqual(details[0]['correct'], item['direction'] == '震荡')

    def test_plan_statistics_are_separate_from_pending_directions(self):
        issued = END-2*STEP+1
        report = analyze.summarize(sample(), SYMBOL, NOW)
        record = forecast.forecast(report, issued)
        record['mainPlan'] = dict(side='long', action='做多', stop=99, targets=[102], entryBand=[100, 100.5])
        report['decision']['plans']['long']['risk'] = evaluate('long', 100, 99, [102], fee_bps=5)
        evaluation.freeze_trial(record, report, dict(plans={'long': dict(triggerMs=END-2*STEP)}))
        analyze.store(self.server/'predictions'/f'{issued:015d}.json', record)
        for frame in storage.public.INTERVALS:
            rows = candles(frame, 100)
            if frame == '5m':
                rows[-1][3] = 100
            storage.save_bars(self.db, SYMBOL, frame, rows, NOW)
        summary = verifier.verify(self.db, self.server, NOW)
        self.assertEqual(summary['stats']['all']['total'], 0)
        self.assertEqual(summary['plans']['outcomes'], {'TARGET': 1})
        self.assertGreater(summary['plans']['meanNetR'], 0)
        for path in (self.server/'periods').glob('*.json'):
            self.assertEqual(json.loads(path.read_bytes())['plans'], summary['plans'])

    def test_mismatched_close_blocks_grading(self):
        self.record(NOW-15*STEP)
        for frame in storage.public.INTERVALS:
            rows = candles(frame, 60)
            if frame == '15m':
                rows[-1][4] = 101
            storage.save_bars(self.db, SYMBOL, frame, rows, NOW)
        with self.assertRaisesRegex(ValueError, '跨周期'):
            verifier.verify(self.db, self.local, NOW)
        self.assertFalse((self.local/'reports').exists())
