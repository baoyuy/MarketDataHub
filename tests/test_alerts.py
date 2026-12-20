import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import alerts
import collector
import notifier
import storage


NOW, BTC = 1_800_000_000_000, 'BTCUSDT'
M, STEP = storage.MINUTE, alerts.STEP


def rule(kind='trade', **kwargs):
    base = dict(action='save', kind=kind, symbol='*', threshold=alerts.KINDS[kind][2],
                cooldown=1, enabled=True, notify=False)
    return {**base, **kwargs}


def print_event(stamp=NOW, market='futures', **kwargs):
    row = dict(s=BTC, T=stamp, E=stamp, m=False, p='25000', q='4', a=99)
    return dict(symbol=BTC, kind='aggTrade' if market == 'futures' else 'spot_aggTrade', data={**row, **kwargs})


class AlertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/'market.sqlite3'
        scope = patch.object(notifier, 'CONFIG', self.root/'missing.json')
        scope.start()
        self.addCleanup(scope.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('MDH_NOTIFY_JSON', None)
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)

    def save(self, kind='trade', **options):
        with self.db:
            return alerts.change(self.db, rule(kind, **options), NOW-M)['id']

    def feed(self, stamp=NOW, **kwargs):
        with self.db:
            collector.stream_event(self.db, print_event(stamp, **kwargs), stamp)

    def bar(self, frame, end, close, quote=1000):
        start = end-storage.WIDTH[frame.removeprefix('spot_')]
        data = [start, '100', '120', '95', str(close), '10', end-1, str(quote), 10, '1', '10', '0']
        self.db.execute('INSERT OR REPLACE INTO candles VALUES(?,?,?,?)', (BTC, frame, start, storage.encode(data)))

    def evaluate(self, now=NOW):
        alerts.evaluate(self.db, now)
        return alerts.status(self.db, now)['events']

    def test_legacy_database_and_rule_validation(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        old.execute('PRAGMA query_only=ON')
        for db in (None, old):
            self.assertIsNone(alerts.latest(db))
            self.assertFalse(alerts.status(db, NOW)['ready'])
            with self.assertRaises(ValueError):
                alerts.change(db, rule(), NOW)
        alerts.trade(old, BTC, 'futures', print_event()['data'], NOW)
        for invalid in (None, [], {}, rule(id=True), rule(symbol='VOIDUSDT'), rule(symbol=[]), rule(extra=True),
                        rule(notify=1), rule(cooldown=0), rule(cooldown=1441), rule(threshold=99999),
                        rule('book', threshold=101), rule(threshold=float('nan')), rule(threshold=float('inf')),
                        rule('health', symbol=BTC), rule('health', threshold=1.5), {'action': 'delete', 'id': 99}):
            with self.assertRaises(ValueError):
                alerts.change(self.db, invalid, NOW)
        self.assertFalse(alerts.status(self.db, NOW)['rules'])
        for _ in range(alerts.MAX_RULES):
            self.save()
        with self.assertRaises(ValueError):
            self.save()

    def test_rule_update_toggle_pause_and_delete_preserve_events(self):
        rid = self.save(enabled=False)
        self.feed()
        self.assertFalse(self.evaluate())
        with self.db:
            alerts.change(self.db, dict(action='toggle', id=rid, enabled=True), NOW+1)
        self.feed(NOW+10, a=100)
        event, = self.evaluate(NOW+10)
        self.assertEqual(event['delivery'], 'web')
        self.assertEqual(alerts.latest(self.db)['id'], event['id'])
        with self.db:
            alerts.change(self.db, rule('trade', id=rid, symbol=BTC, threshold=200000), NOW+20)
        with sqlite3.connect(self.path) as reopened:
            self.addCleanup(reopened.close)
            self.assertEqual(alerts.status(reopened, NOW+20)['rules'][0]['threshold'], 200000)
        with self.db:
            storage.remove_watch(self.db, BTC)
        self.feed(NOW+2*M, a=101, q='12')
        self.assertEqual(len(self.evaluate(NOW+2*M)), 1)
        with self.db:
            alerts.change(self.db, dict(action='delete', id=rid), NOW+2*M)
        self.assertFalse(alerts.status(self.db, NOW+2*M)['rules'])
        self.assertEqual(alerts.latest(self.db)['id'], event['id'])

    def test_edited_rule_not_silenced_by_old_condition_cooldown(self):
        rid = self.save('trade', cooldown=1440)
        self.feed()
        self.assertEqual(self.evaluate()[0]['kind'], 'trade')
        with self.db:
            alerts.change(self.db, rule('funding', id=rid, threshold=0.01, cooldown=1440), NOW+100)
            storage.put(self.db, BTC, 'mark', NOW+200, dict(lastFundingRate='0.001'))
        self.assertEqual([e['kind'] for e in self.evaluate(NOW+200)], ['funding', 'trade'])
        with self.db:
            storage.put(self.db, BTC, 'mark', NOW+300, dict(lastFundingRate='0.002'))
        self.assertEqual(len(self.evaluate(NOW+300)), 2)

    def test_inclusive_decimal_thresholds(self):
        self.save('price', threshold=2)
        self.save('funding', threshold=0.007)
        self.save('funding', threshold=0.0070001)
        with self.db:
            storage.put(self.db, BTC, 'mark', NOW, dict(lastFundingRate='0.00007'))
            data = [NOW-STEP, '2.50', '2.55', '2.49', '2.55', '100', NOW-1, '253', 10, '1', '2.5', '0']
            storage.save_bars(self.db, BTC, '5m', [data], NOW)
        self.assertEqual(sorted(e['kind'] for e in self.evaluate()), ['funding', 'price'])
        self.assertTrue(alerts._meets(99999.99999999999, 100000))
        self.assertFalse(alerts._meets(99999.99, 100000))

    def test_merged_trade_dedup_scoped_cooldown_and_no_low_value_queries(self):
        self.save()
        previous = self.db.total_changes
        alerts.trade(self.db, BTC, 'futures', print_event(q='3')['data'], NOW)
        self.assertEqual(self.db.total_changes, previous)
        self.feed()
        self.feed(market='spot', m=True)
        self.feed(a=101, q='3.999')
        self.feed(a=102, q='nan')
        self.feed(a=103, m=None)
        events = self.evaluate()
        self.assertEqual({e['market'] for e in events}, {'futures', 'spot'})
        self.assertEqual({e['value'] for e in events}, {100000})
        trades = alerts.status(self.db, NOW)['trades']
        self.assertEqual([(r['market'],r['side']) for r in trades], [('spot','sell'),('futures','buy')])
        with self.db:
            alerts.trade(self.db, BTC, 'futures', print_event()['data'], NOW+1)  # resent after a queue drain
        self.assertEqual(len(alerts.status(self.db, NOW)['trades']), 2)
        self.feed(NOW+1, a=105)
        self.assertEqual(len(self.evaluate(NOW+1)), 2)
        self.feed(NOW+M, a=106)
        self.assertEqual(len(self.evaluate(NOW+M)), 3)
        self.feed(NOW+2*M, a=107)
        self.assertEqual(len(self.evaluate(NOW+3*M)), 3)

    def test_future_clock_skew_revisits_trade_and_liquidation_once(self):
        self.save('trade')
        self.save('liquidation')
        stamp = NOW+500
        with self.db:
            collector.stream_event(self.db, print_event(stamp), NOW)
            order = dict(S='SELL', T=stamp, s=BTC, ap='5000', z='4')
            collector.stream_event(self.db, dict(kind='forceOrder', symbol=BTC, data=dict(E=stamp, o=order)), NOW)
        self.assertEqual(self.evaluate(), [])
        self.assertEqual({row['kind'] for row in self.evaluate(NOW+3000)}, {'trade', 'liquidation'})
        self.assertEqual(len(self.evaluate(NOW+6000)), 2)

    def test_far_future_after_clock_jump_cannot_block_newer_arrivals(self):
        self.save('trade')
        self.feed(NOW+storage.DAY)
        self.feed(NOW, a=100)
        event, = self.evaluate()
        self.assertEqual(event['observed'], NOW)

    def test_window_metrics_exact_alignment_and_no_repeated_triggers(self):
        for kind in ('oi', 'cvd', 'volume', 'price', 'basis'):
            self.save(kind)
        with self.db:
            for i in range(13):
                self.bar('5m', NOW-i*STEP, 105, quote=3000 if not i else 1000)
            self.bar('spot_5m', NOW, 100)
            for i in range(4):
                storage.sample(self.db, BTC, 'openInterestHist', NOW-i*STEP, dict(sumOpenInterest=97+i))
        values = {e['kind']: e['value'] for e in self.evaluate()}
        self.assertEqual(values, dict(oi=-3, price=5, volume=3, basis=5, cvd=-4940))
        self.assertEqual(len(self.evaluate(NOW+M)), 5)

    def test_missing_interval_not_substituted_and_stale_windows_ignored(self):
        for kind in ('oi', 'cvd', 'volume', 'price', 'basis'):
            self.save(kind)
        with self.db:
            for i in (0, 2, 3):
                self.bar('5m', NOW-i*STEP, 100)
                storage.sample(self.db, BTC, 'openInterestHist', NOW-i*STEP, dict(sumOpenInterest=97+i))
            self.bar('spot_5m', NOW-STEP, 99)
        self.assertFalse(self.evaluate())
        with self.db:
            self.bar('5m', NOW, 105)
            self.bar('spot_5m', NOW, 99)
        self.assertFalse(self.evaluate(NOW+2*M))

    def test_live_book_funding_and_health(self):
        for kind in ('funding', 'book', 'health'):
            self.save(kind)
        depth = dict(bids=[[99, 3]]*10, asks=[[101, 1]]*10)
        with self.db:
            storage.put(self.db, BTC, 'mark', NOW-30_000, dict(lastFundingRate='-0.0001'))
            storage.put(self.db, BTC, 'depth', NOW-30_000, depth)
        self.assertFalse(self.evaluate())
        with self.db:
            storage.put(self.db, BTC, 'mark', NOW, dict(lastFundingRate='-0.0001'))
            storage.put(self.db, BTC, 'depth', NOW, depth)
            storage.put(self.db, '', 'integrity', NOW, dict(queueAge=500, streams=dict(open=1)))
        values = {e['kind']:e['value'] for e in self.evaluate()}
        self.assertEqual(values, dict(funding=-0.01, book=100*196/398, health=2))

    def test_liquidation_requires_actual_fills_and_is_not_a_trade(self):
        self.save('liquidation')
        order = dict(S='SELL', T=NOW, s=BTC, q='1000', p='12000')
        with self.db:
            for extra in ({}, dict(ap='5000', z='0'), dict(ap='5000', z='4')):
                event = dict(kind='forceOrder', symbol=BTC, data=dict(E=NOW, o={**order, **extra}))
                collector.stream_event(self.db, event, NOW)
        event, = self.evaluate()
        self.assertEqual((event['value'], event['price']), (20000, 5000))
        self.assertFalse(alerts.status(self.db, NOW)['trades'])

    def test_post_event_performance_uses_only_exact_matching_venue_close(self):
        self.save()
        self.feed(NOW+1000, market='spot')
        self.evaluate(NOW+2000)
        with self.db:
            self.bar('spot_1m', NOW+16*M, 27500)
            self.bar('spot_1m', NOW+60*M, 40000)
            self.bar('1m', NOW+61*M, 40000)
            self.bar('spot_1m', NOW+241*M, 20000)
        returns = lambda t: alerts.status(self.db, t)['events'][0]['returns']
        self.assertIsNone(returns(NOW+16*M-1)['15m'])
        self.assertEqual(returns(NOW+241*M), {'15m':10, '1h':None, '4h':-20})

    def test_no_notification_while_transaction_open_or_after_disabling(self):
        rid = self.save(notify=True)
        self.feed()
        event, = self.evaluate()
        self.assertEqual(event['delivery'], 'queued')
        def deliver(private, text):
            self.assertFalse(self.db.in_transaction)
            self.assertIn(BTC, text)
            return 'sent'
        with patch.object(notifier, 'deliver', side_effect=deliver) as send:
            alerts.dispatch_one(self.db, NOW+1)
            self.assertEqual(self.evaluate(NOW+1)[0]['delivery'], 'sent')
            self.feed(NOW+M, a=100)
            self.evaluate(NOW+M)
            with self.db:
                alerts.change(self.db, dict(action='toggle', id=rid, enabled=False), NOW+M+10)
            self.assertEqual(alerts.dispatch_one(self.db, NOW+M+100), 'off')
            send.assert_called_once()

    def test_notification_file_settings_do_not_leak_and_delivery_is_opt_in(self):
        self.assertEqual(notifier.load()[0], dict.fromkeys(notifier.PROVIDERS, 'off'))
        private = {'telegram': {'token': '123456:'+('x'*33), 'chat_id': '-12345'},
                   'wecom': {'key': 'not-a-webhook-url'}}
        notifier.CONFIG.write_text(json.dumps(private), encoding='utf-8')
        notifier.CONFIG.chmod(0o644)
        self.assertEqual(notifier.load()[1], {})
        notifier.CONFIG.chmod(0o600)
        with patch.object(notifier.http.client, 'HTTPSConnection') as transport:
            self.save(notify=False)
            self.feed()
            self.evaluate()
            alerts.dispatch_one(self.db, NOW)
            transport.assert_not_called()
        data = alerts.status(self.db, NOW)
        self.assertEqual(data['channels'], dict(telegram='ready', wecom='invalid', feishu='off'))
        for secret in (private['telegram']['token'], private['telegram']['chat_id']):
            self.assertNotIn(secret, json.dumps(data))
            self.assertNotIn(secret, '\n'.join(self.db.iterdump()))

    def test_notification_transport_mock_only_fixed_hosts_and_no_redirects(self):
        key = '12345678-1234-1234-1234-123456789012'
        fake = {'telegram': {'token': '123456:'+('x'*33), 'chat_id':'-12345'},
                'wecom': {'key': key}, 'feishu': {'key': key}}
        with patch.dict(os.environ, MDH_NOTIFY_JSON=json.dumps(fake)):
            self.assertEqual(notifier.load(), (dict.fromkeys(notifier.PROVIDERS, 'ready'), fake))
        def response(code, payload):
            client = MagicMock()
            reply = client.getresponse.return_value.__enter__.return_value
            reply.status = code
            reply.read.return_value = json.dumps(payload).encode()
            return client
        with patch.object(notifier.http.client, 'HTTPSConnection') as transport:
            transport.side_effect = [response(200, {'ok':True}), response(200, {'errcode':0}), response(200, {'code':0})]
            self.assertEqual(notifier.deliver(fake, '提醒'), 'sent')
            self.assertEqual([c.args[0] for c in transport.call_args_list],
                             ['api.telegram.org','qyapi.weixin.qq.com','open.feishu.cn'])
            transport.reset_mock()
            transport.side_effect = [response(302, {}), response(200, {'errcode':0}), OSError('untrusted server error')]
            self.assertEqual(notifier.deliver(fake, '提醒'), 'partial')
            self.assertEqual(transport.call_count, 3)
            transport.reset_mock()
            self.assertEqual(notifier.deliver({}, '提醒'), 'off')
            self.assertEqual(notifier.deliver({'feishu':{'key':'https://invalid.example'}}, '提醒'), 'failed')
            transport.assert_not_called()

    def test_stale_deliveries_do_not_send(self):
        self.save(notify=True)
        self.feed()
        self.evaluate()
        with patch.object(notifier, 'deliver') as send:
            self.assertEqual(alerts.dispatch_one(self.db, NOW+3*M), 'expired')
            self.assertIsNone(alerts.dispatch_one(self.db, NOW+3*M+1000))
            send.assert_not_called()
