import io
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import collector
import storage
import stream_quality


NOW = 1800000000000
BTC, ETH = 'BTCUSDT', 'ETHUSDT'


def trade(stamp, identity=1, market='futures'):
    return dict(symbol=BTC, kind='aggTrade' if market == 'futures' else 'spot_aggTrade',
                data=dict(E=stamp, T=stamp, a=identity, s=BTC, p='10', q='1', m=False))


class StreamQualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = storage.database(Path(tmp.name)/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def status(self):
        return stream_quality.status(self.db, NOW)

    def test_timing_windows_skip_missing_clocks_and_expire(self):
        messages = [dict(trade(NOW-100-i*10, i),received=NOW-50) for i in (1,2)]
        messages.append(dict(symbol=BTC,kind='spot_bookTicker',received=NOW-30,
                             data=dict(b='1',a='2',B='3',A='4',u=1)))
        with self.db, patch.object(collector, 'now_ms', return_value=NOW):
            collector.consume_batch(self.db, json.dumps(messages), NOW)
        a,b = stream_quality.delays(self.db, NOW)
        self.assertEqual(a['receive'],dict(count=2,mean=65,peak=70))
        self.assertEqual(a['process']['mean'],50)
        self.assertEqual(b['process']['mean'],30)
        self.assertNotIn('receive',b)
        self.assertFalse(stream_quality.delays(self.db, NOW+300000))
        with self.db:
            batch = {}
            stream_quality.measure(batch,'websocket','spot','depth20','receive',-1)
            stream_quality.measure(batch,'websocket','futures','aggTrade','process',7)
            stream_quality.record(self.db,batch,NOW+300000)
        row, = stream_quality.delays(self.db,NOW+300000)
        self.assertEqual(row['process'],dict(count=1,mean=7,peak=7))

    def test_pre_upgrade_database(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        old.execute('PRAGMA query_only=ON')
        for db in (None, old):
            self.assertEqual(stream_quality.status(db, NOW), dict(open=0, late=0, rejected=0, recent=[]))

    def test_late_events_remain_in_raw_queue_but_cannot_update_live_state(self):
        stamp = NOW-30000
        event = trade(stamp)
        collector.stream_event(self.db, event, NOW)
        collector.stream_event(self.db, event, NOW)
        row = self.db.execute('SELECT event_time,received,payload FROM raw_events').fetchone()
        self.assertEqual(row, (stamp, NOW, storage.encode(event['data'])))
        with self.assertRaises(ValueError):
            storage.get(self.db, BTC, 'aggTrade', NOW, 99999)
        self.assertEqual(self.status()['late'], 1)
        collector.stream_event(self.db, trade(stamp+1, 2), NOW)
        self.assertEqual(storage.get(self.db, BTC, 'aggTrade', NOW, 30000)['id'], 2)
        for bad in (NOW+5001, True, NOW//1000, -5, 2**100):
            collector.stream_event(self.db, trade(bad, 3), NOW)
        self.assertEqual(self.status()['rejected'], 5)
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 2)

    def test_spot_depth_uses_socket_time_when_exchange_omits_event_time(self):
        collector.stream_event(self.db, dict(symbol=BTC, kind='spot_depth20', received=NOW-45000,
            data=dict(lastUpdateId=7, bids=[[100, 2]], asks=[[101, 3]])), NOW)
        self.assertEqual(self.status()['late'], 1)
        self.assertEqual(self.db.execute('SELECT event_time FROM raw_events').fetchone()[0], NOW-45000)
        self.assertEqual(self.db.execute('SELECT count(*) FROM series').fetchone()[0], 0)

    def test_pipe_backlog_does_not_change_socket_receipt_time(self):
        event = dict(trade(NOW-41000), received=NOW-40000)
        collector.stream_event(self.db, event, NOW)
        self.assertEqual(self.db.execute('SELECT event_time,received FROM raw_events').fetchone(),
                         (NOW-41000, NOW-40000))
        self.assertEqual(self.status()['late'], 1)
        collector.stream_event(self.db, dict(trade(NOW, 2), received=False), NOW)
        self.assertEqual(self.status()['rejected'], 1)

    def test_transport_loss_and_recovery_are_idempotent_and_scoped(self):
        def link(stamp, up=False, symbols=(BTC, ETH)):
            msg = dict(kind='_link', data=dict(channel='futures:book', time=stamp, up=up, symbols=symbols))
            collector.stream_event(self.db, msg, stamp)

        stream_quality.reconcile(self.db, (BTC, ETH), NOW)
        link(NOW+1)
        link(NOW+2)
        self.assertEqual(self.status()['open'], 2)
        link(NOW+3, True, (BTC,))
        self.assertEqual(self.status()['open'], 1)
        stream_quality.reconcile(self.db, (BTC,), NOW+4)
        link(NOW+5, False, (ETH,))  # stale message queued by retiring socket
        result = self.status()
        self.assertEqual(result['open'], 0)
        spans = {item['symbol']: (item['start'], item['end']) for item in result['recent']}
        self.assertEqual(spans, {BTC: (NOW+1, NOW+3), ETH: (NOW+1, NOW+4)})
        stream_quality.reconcile(self.db, (BTC,), NOW+10000, restarting=True)
        self.assertEqual(self.status()['open'], 4)
        link(NOW+10001, True)
        self.assertEqual(self.status()['open'], 3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 0)

    def test_jump_marks_unconfirmed_id_range_without_inventing_events(self):
        for i, identity in enumerate((10, 11, 14, 14)):
            collector.stream_event(self.db, trade(NOW+i, identity), NOW+i)
        collector.stream_event(self.db, trade(NOW+4, 300, 'spot'), NOW+4)
        result = self.status()
        self.assertEqual(result['open'], 0)
        self.assertEqual(len(result['recent']), 1)
        self.assertIn('12–13', result['recent'][0]['reason'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 4)

    def test_retransmit_at_same_millisecond_cannot_rewind_watermark(self):
        for identity in (100, 101, 100, 102):
            collector.stream_event(self.db, trade(NOW, identity), NOW)
        self.assertEqual(self.status()['recent'], [])
        self.assertEqual(storage.get(self.db, BTC, 'aggTrade', NOW, 1)['id'], 102)

    def test_empty_heartbeats_update_watchlist_and_observe_shutdown(self):
        stop = threading.Event()

        def lines():
            yield b'[]\n'
            yield b'[]\n'
            stop.set()
            yield b'[]\n'
            self.fail('shutdown was not observed on idle heartbeats')

        process = Mock(stdout=lines(), stdin=io.BytesIO())
        with patch.object(collector, 'STOP', stop), patch.object(collector, 'watchlist', side_effect=[(BTC, ETH), ()]), \
                patch.object(collector.time, 'monotonic', side_effect=[1, 2]):
            collector.follow_stream(self.db, process, (BTC,))
        self.assertEqual([json.loads(line) for line in process.stdin.getvalue().splitlines()], [[BTC, ETH], []])
        process.terminate.assert_not_called()
