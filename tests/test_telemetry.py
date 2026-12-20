import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
import collector
import storage
import stream_quality
import telemetry


HOUR = telemetry.HOUR
NOW = 500000*HOUR+1500
BTC, ETH = 'BTCUSDT', 'ETHUSDT'


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def put(self, delays, now=NOW, symbol=BTC):
        group = telemetry.Batch()
        for delay in delays:
            group.arrival(symbol, now-1, now-1-delay if delay is not None else None, now)
        group.record(self.db, now)

    def query(self, now=NOW, hours=24, symbol=BTC):
        return telemetry.status(self.db, now, symbol, hours)

    def test_percentiles_merge_counts_not_hourly_percentiles(self):
        self.put([10]*49, now=NOW-HOUR)
        self.put([12]+[1000]*45+[1001]*4+[HOUR+1])
        self.put([HOUR*2], now=NOW-24*HOUR)
        self.put([0], symbol=ETH)
        result = self.query()
        last = result['trend'][-1]
        summary = result['summary']
        self.assertEqual((len(result['trend']), summary['coveredHours']), (24, 2))
        self.assertEqual(last['events'], 51)
        self.assertEqual(last['rateSeconds'], 1.5)
        self.assertEqual(last['rate'], 34)
        self.assertAlmostEqual(summary['rate'], 100/(23*3600+1.5))
        self.assertEqual(summary['receive'], {'count':100, 'p50':15, 'p95':1000, 'p99':1500})
        self.assertEqual(summary['timely'], 95)
        self.assertEqual(self.query(hours=168)['summary']['events'], 101)
        self.assertEqual(self.query(symbol=ETH)['summary']['receive']['p50'], 0)
        self.assertEqual(telemetry.evidence(self.db, NOW, BTC), dict(
            events=100, tradePairs=0, tradeContinuous=0, reconnects=0, received=100, timely=95))

    def test_unknown_clocks_excluded_not_zero_delays(self):
        self.put([None, -1, 10**13, HOUR+123])
        point = self.query()['summary']
        self.assertEqual((point['receive']['p99'], point['receive']['count']), (HOUR+123, 1))
        self.assertEqual((point['timely'], point['process']['count'], point['events']), (0, 4, 4))
        self.assertIsNone(point['archive']['p50'])
        self.assertIsNone(self.query()['trend'][0]['events'])
        self.assertIsNone(self.query()['trend'][0]['rate'])
        self.assertIsNone(self.query()['trend'][0]['reconnects'])
        with self.db:
            storage.put(self.db, '', 'clock', NOW, {'offset': -234})
        self.assertEqual(self.query()['clockOffsetMs'], -234)
        stale = self.query(now=NOW+120001)
        self.assertIsNone(stale['clockOffsetMs'])
        self.assertFalse(stale['clock']['fresh'])
        self.assertEqual(stale['clockAt'], NOW)

    def test_reused_slots_expiry_and_delayed_old_replay(self):
        for i in range(336):
            self.put([i], now=NOW-i*HOUR)
        self.assertEqual(self.db.execute('SELECT count(*) FROM telemetry_hours').fetchone(), (168,))
        self.assertEqual(self.query(hours=168)['summary']['events'], 168)
        later = NOW+168*HOUR
        self.put([99], now=later)
        self.put([5], now=NOW)
        self.assertEqual(self.query(later)['summary']['receive']['p99'], 99)
        self.assertEqual(self.query(later)['summary']['events'], 1)
        telemetry.expire(self.db, later)
        self.assertEqual(self.db.execute('SELECT count(*) FROM telemetry_hours').fetchone(), (1,))

    def test_batched_trade_watermarks_rollback_and_clockless_spot(self):
        def event(i, market='futures'):
            return dict(kind='aggTrade' if market=='futures' else 'spot_aggTrade', symbol=BTC,
                        received=NOW-15, data=dict(E=NOW-100, T=NOW-101, a=i, p='100', q='1', m=False))
        data = [event(1), event(2), event(2), event(4), event(3), event(5), event(2, 'spot'),
                dict(symbol=BTC, kind='spot_bookTicker', received=NOW-1,
                     data=dict(b='1', B='2', a='3', A='4', u=1))]
        with self.db:
            stream_quality.reconcile(self.db, (BTC,), NOW-1000)
        queries = []
        self.db.set_trace_callback(queries.append)
        with patch.object(collector, 'now_ms', return_value=NOW):
            collector.consume_batch(self.db, json.dumps(data), NOW)
            self.assertEqual(sum(q.startswith('INSERT INTO telemetry_hours') for q in queries), 1)
            self.db.rollback()
            self.assertIsNone(self.query()['summary']['events'])
            with self.db:
                collector.consume_batch(self.db, json.dumps(data), NOW)
        result = self.query()['summary']
        self.assertEqual((result['events'], result['receive']['count'], result['process']['count']), (7, 6, 7))
        self.assertEqual((result['tradeContinuous'], result['tradePairs']), (2, 3))
        with self.db:
            stream_quality.reconcile(self.db, (), NOW+1)
            stream_quality.reconcile(self.db, (BTC,), NOW+2)
            fresh = event(50)
            fresh['data'].update(E=NOW+11, T=NOW+10)
            fresh['received'] = NOW+20
            with patch.object(collector, 'now_ms', return_value=NOW+20):
                collector.consume_batch(self.db, json.dumps([fresh]), NOW+20)
        self.assertEqual(telemetry.evidence(self.db, NOW+20, BTC)['tradePairs'], 3)

    def test_reconnect_requires_a_real_open_interruption(self):
        with self.db:
            stream_quality.reconcile(self.db, (BTC,), NOW-1000)
            for n, up in enumerate([True, False, False, True, True, False]):
                stream_quality.link(self.db, dict(symbols=[BTC,ETH], channel='futures:market',
                                                  up=up, time=NOW+n), NOW+n)
            stream_quality.reconcile(self.db, (), NOW+6)
        self.assertEqual(self.query(NOW+6)['summary']['reconnects'], 1)
        self.assertIsNone(self.query(NOW+6, symbol=ETH)['summary']['reconnects'])

    def test_archive_commit_only_and_no_rest_backfill(self):
        with self.db:
            for source, kind in [('websocket','depth20'), ('websocket','aggTrade_invalid'), ('daily-repair','aggTrade')]:
                storage.queue_event(self.db, source, 'futures', BTC, kind, NOW-1200, NOW-500, {})
        def part(root, group, rows):
            return archive.part_path(group, rows[0][0], rows[-1][0]), 1, 'checksum', None
        with patch.object(archive, '_write_part', side_effect=part), patch.object(archive, 'now_ms', return_value=NOW):
            self.db.execute("CREATE TRIGGER fail BEFORE DELETE ON raw_events BEGIN SELECT RAISE(ABORT, 'fail'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                archive.archive_once(self.db, self.root)
            self.assertEqual(self.query()['summary']['archive']['count'], 0)
            self.db.execute('DROP TRIGGER fail')
            archive.archive_once(self.db, self.root)
        point = self.query()['summary']
        self.assertIsNone(point['events'])
        self.assertEqual(point['archive'], {'count':1, 'p50':500, 'p95':500, 'p99':500})

    def test_read_only_pre_upgrade_and_validation(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        old.execute('PRAGMA query_only=ON')
        for db in (None, old):
            result = telemetry.status(db, NOW, BTC, 24)
            self.assertFalse(result['ready'])
            self.assertIsNone(result['summary']['rate'])
            self.assertEqual(telemetry.evidence(db, NOW, BTC)['received'], 0)
        for hours, symbol in [(23, BTC), (24.0, BTC), ('24', BTC), (168, 'btc'), (24, None)]:
            with self.assertRaises(ValueError):
                self.query(hours=hours, symbol=symbol)
