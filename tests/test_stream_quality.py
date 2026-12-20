import io
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import archive
import collector
import insights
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
        self.root = Path(tmp.name)
        self.db = storage.database(Path(tmp.name)/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def status(self):
        return stream_quality.status(self.db, NOW)

    def feeds(self, now=NOW):
        return {row['name']: row for row in insights.quality(self.db, now)[0]['feeds']}

    def test_rest_refresh_is_not_ws_recovery(self):
        stream_quality.reconcile(self.db, (BTC,), NOW-180000)
        for name, task, kind, stamp in [('盘口', 'depth', 'depth20', 'T'),
                                       ('最优报价', 'ticker/bookTicker', 'bookTicker', 'time'),
                                       ('24h 行情', 'ticker', 'ticker', 'closeTime'),
                                       ('标记价格', 'mark', 'markPrice', 'time')]:
            storage.put(self.db, BTC, 'ws:'+kind, NOW-120000, dict(received=NOW-119900))
            row = {stamp: NOW-200, 'bids': [['1','2']], 'asks': [['3','4']]}
            with patch.object(collector, 'request', return_value=row), patch.object(collector, 'now_ms', return_value=NOW):
                collector.collect_symbol(self.db, BTC, task)
            feed = self.feeds()[name]
            self.assertEqual((feed['state'], feed['wsState']), ('fallback', 'late'))
            self.assertEqual((feed['time'], feed['wsReceived']), (NOW-120000, NOW-119900))
            self.assertEqual((feed['restTime'], feed['restReceived']), (NOW-200, NOW))
            self.assertEqual(self.feeds(NOW+20000)[name]['state'], 'late')
        collector.stream_event(self.db, dict(symbol=BTC, kind='depth20', received=NOW+9,
                               data=dict(E=NOW+1, b=[['1','2']], a=[['3','4']])), NOW+10)
        feed = self.feeds(NOW+10)['盘口']
        self.assertEqual((feed['state'], feed['wsReceived'], feed['restTime']), ('ok', NOW+9, NOW-200))
        self.assertIsNone(feed['archiveAt'])
        link = dict(symbols=[BTC], channel='futures:book', time=NOW+11, up=False)
        stream_quality.link(self.db, link, NOW+11)
        self.assertEqual(self.feeds(NOW+11)['盘口']['state'], 'down')
        self.assertEqual(self.feeds(NOW+11)['最优报价']['state'], 'down')
        storage.put(self.db, BTC, 'rest:depth', NOW, dict(received=NOW+12))
        self.assertEqual(self.feeds(NOW+12)['盘口']['state'], 'down')  # quote still newer than REST
        storage.put(self.db, BTC, 'rest:depth', NOW+12, dict(received=NOW+13))
        storage.put(self.db, BTC, 'depth', NOW+12, {})
        self.assertEqual(self.feeds(NOW+13)['盘口']['state'], 'fallback')
        stream_quality.link(self.db, dict(link, up=True, time=NOW+14), NOW+14)
        self.assertEqual(self.feeds(NOW+14)['盘口']['state'], 'waiting')

    def test_disconnected_channel_overrides_recent_quote_not_quiet_event(self):
        stream_quality.reconcile(self.db, (BTC,), NOW-5000)
        for kind in ('kline_1m', 'kline_5m', 'spot_kline_1m', 'markPrice', 'bookTicker'):
            storage.put(self.db, BTC, 'ws:'+kind, NOW-1000, dict(received=NOW-990))
        link = dict(symbols=[BTC], channel='futures:market', time=NOW-500, up=False)
        stream_quality.link(self.db, link, NOW)
        feeds = self.feeds()
        for name in ('1m 推送', '标记价格', '合约成交', '强平快照'):
            self.assertEqual((feeds[name]['state'], feeds[name]['downSince']), ('down', NOW-500))
        for name in ('5m 推送', '现货 1m 推送', '最优报价'):
            self.assertEqual(feeds[name]['state'], 'ok')
        self.assertEqual(feeds['现货成交']['state'], 'event')
        stream_quality.link(self.db, dict(link, up=True, time=NOW), NOW)
        feeds = self.feeds()
        self.assertEqual(feeds['1m 推送']['state'], 'waiting')
        self.assertEqual(feeds['合约成交']['state'], 'event')
        self.assertEqual(feeds['强平快照']['state'], 'event')
        self.assertEqual(feeds['合约成交']['repair'], 'trade')
        self.assertEqual(feeds['强平快照']['repair'], 'none')

    def test_archive_watermarks_are_atomic_scoped_and_monotone_for_backfill(self):
        def part(root, group, rows):
            return archive.part_path(group, rows[0][0], rows[-1][0]), 1, 'checksum', None

        def drain(written):
            with patch.object(archive, '_write_part', side_effect=part), patch.object(archive, 'now_ms', return_value=written):
                archive.archive_once(self.db, self.root)

        with self.db:
            for source, market, kind, stamp, key in [('websocket', 'futures', 'aggTrade', NOW-50, '2'),
                                                    ('websocket', 'futures', 'aggTrade', NOW-60, '1'),
                                                    ('daily-repair', 'spot', 'aggTrade', NOW-10, '9'),
                                                    ('websocket', 'futures', 'kline_multi', NOW-25, 'kline_5m:1'),
                                                    ('candle', 'spot', 'spot_5m', NOW-300000, 'bar'),
                                                    ('series', 'futures', 'openInterest', NOW-16, 'oi')]:
                storage.queue_event(self.db, source, market, BTC, kind, stamp, NOW, {}, key)
        self.db.execute('''CREATE TRIGGER no_drain BEFORE DELETE ON raw_events
                           BEGIN SELECT RAISE(ABORT, 'busy'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            drain(NOW+100)
        self.assertIsNone(self.feeds()['合约成交']['archiveAt'])
        self.db.execute('DROP TRIGGER no_drain')
        drain(NOW+200)
        rows = self.feeds(NOW+200)
        self.assertEqual(rows['合约成交']['archiveThrough'], NOW-50)
        self.assertEqual(rows['5m 推送']['archiveThrough'], NOW-25)
        self.assertEqual(rows['现货 5m 收盘']['archiveThrough'], NOW)
        self.assertEqual(rows['持仓量']['archiveThrough'], NOW-16)
        self.assertIsNone(rows['现货成交']['archiveAt'])
        self.assertIsNone(rows['5m 收盘']['archiveAt'])
        with self.db:
            storage.queue_event(self.db, 'websocket', 'futures', BTC, 'aggTrade', NOW-10000, NOW, {}, '0')
        drain(NOW+500)
        rows = self.feeds(NOW+500)
        self.assertEqual((rows['合约成交']['archiveThrough'], rows['合约成交']['archiveAt']), (NOW-50, NOW+500))
        self.assertEqual(rows['5m 推送']['archiveAt'], NOW+200)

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
