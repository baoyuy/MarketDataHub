import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import alerts
import collector
import notifier
import operations
import storage
import trade_repair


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

    @patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=10**11))
    def test_live_book_funding_and_health(self, disk):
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

    @patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=10**11))
    def test_shared_health_incidents_are_sanitized_persistent_and_transition_only(self, disk):
        self.save('health', cooldown=1440, notify=True)
        with self.db:
            storage.put(self.db, '', 'compaction', NOW, dict(state='blocked', error='/private/error'))
            self.db.execute("INSERT INTO archive_faults VALUES(NULL,'/private/file','x','secret',?,?,NULL)", (NOW,NOW))
            self.db.execute("INSERT INTO backup_jobs VALUES(NULL,'full',NULL,'error',?,'/private/path')", (NOW,))
        disk.return_value.free = 10**9
        self.assertEqual(len(operations.summary(self.db, self.root, NOW, {'compaction': {'state': 'blocked'}})['warnings']), 4)
        first, = self.evaluate()
        self.assertEqual((first['value'], first['delivery']), (4, 'queued'))
        for name in ('首次告警','磁盘容量','归档巡检异常','分片合并受阻','手动备份任务失败'):
            self.assertIn(name, first['detail'])
        self.assertNotIn('private', first['detail'])
        self.assertNotIn('secret', first['detail'])
        reopened = storage.database(self.path, initialize=True)
        self.addCleanup(reopened.close)
        alerts.evaluate(reopened, NOW+storage.DAY)
        self.assertEqual(alerts.latest(reopened)['id'], first['id'])
        with self.db:
            storage.put(self.db, '', 'compaction', NOW+storage.DAY, dict(state='idle'))
            storage.put(self.db, '', 'archive', NOW+storage.DAY, dict(error='secret'))
        upgraded, _ = self.evaluate(NOW+storage.DAY+1)
        self.assertIn('升级', upgraded['detail'])  # Same count, different condition.
        self.assertIn('归档异常', upgraded['detail'])
        self.assertNotIn('secret', upgraded['detail'])
        with self.db:
            self.db.execute('UPDATE archive_faults SET resolved=?', (NOW+storage.DAY,))
            self.db.execute("INSERT INTO backup_jobs VALUES(NULL,'full',NULL,'done',?,'')", (NOW+storage.DAY,))
            storage.put(self.db, '', 'archive', NOW+storage.DAY+2, dict(error=None))
        disk.return_value.free = 10**11
        recovered, _, _ = self.evaluate(NOW+storage.DAY+2)
        self.assertEqual((recovered['value'], recovered['delivery']), (0, 'queued'))
        self.assertIn('恢复', recovered['detail'])
        self.assertEqual(len(self.evaluate(NOW+storage.DAY+3)), 3)

    @patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=10**11))
    def test_health_severity_threshold_recovery_and_rule_reset(self, disk):
        rid = self.save('health', threshold=2)
        def snapshot(connected, age):
            with self.db:
                storage.put(self.db, '', 'integrity', NOW, dict(growing=True, queueAge=age, streams={'open': int(not connected)}))
            return self.evaluate()
        self.assertFalse(snapshot(True, 60))
        self.assertIn('首次', snapshot(False, 60)[0]['detail'])
        self.assertIn('升级', snapshot(False, 301)[0]['detail'])
        event, _, _ = snapshot(True, 301)
        self.assertIn('恢复至阈值以下', event['detail'])
        self.assertIn('仍有：归档积压', event['detail'])
        self.assertEqual(event['value'], 1)
        snapshot(False, 301)
        with self.db:
            alerts.change(self.db, rule('health', id=rid), NOW)
        self.assertEqual(len(self.evaluate()), 5)
        with self.db:
            alerts.change(self.db, dict(action='delete', id=rid), NOW)
        self.assertEqual(self.db.execute('SELECT count(*) FROM alert_health').fetchone(), (0,))

    @patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=10**11))
    def test_verifier_heartbeat_is_independent_station_only_and_does_not_clear_other_incidents(self, disk):
        self.save('health', notify=True)
        self.save('health', threshold=2, notify=True)
        with self.db:
            storage.put(self.db, '', 'collector', NOW, {})
            storage.put(self.db, '', 'compaction', NOW, {'state':'blocked'})
        first, = self.evaluate()
        self.assertEqual(first['delivery'], 'queued')
        with patch('notifier.load', side_effect=AssertionError), patch('notifier.deliver', side_effect=AssertionError):
            alerts.heartbeat(self.db, NOW+30_000)
            self.assertEqual(alerts.latest(self.db)['id'], first['id'])
            alerts.heartbeat(self.db, NOW+30_001)
            alerts.heartbeat(self.db, NOW+90_000)
            with self.db:
                storage.put(self.db, '', 'collector', NOW+90_000, {})
            alerts.heartbeat(self.db, NOW+90_000)
            alerts.heartbeat(self.db, NOW+90_001)
        recovered, expired, old = self.evaluate(NOW+90_002)
        self.assertEqual(old, first)
        self.assertIn('心跳过期', expired['detail'])
        self.assertIn('心跳已恢复', recovered['detail'])
        self.assertEqual([e['delivery'] for e in (recovered,expired)], ['web','web'])

    def test_health_state_and_event_commit_together(self):
        self.save('health')
        with self.db:
            self.db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON alert_events BEGIN
                              SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            alerts.heartbeat(self.db, NOW)
        self.assertFalse(self.db.execute('SELECT * FROM alert_health').fetchall())
        with self.db:
            self.db.execute('DROP TRIGGER fail_event')
        alerts.heartbeat(self.db, NOW)
        self.assertIn('首次', alerts.latest(self.db)['detail'])

    @patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=10**11))
    def test_health_recovery_requires_matching_target_not_retry_or_another_success(self, disk):
        self.save('health', notify=True)
        def daily(symbol, state, stamp, error=''):
            self.db.execute('''INSERT INTO official_jobs(symbol,market,day,state,updated,error)
                VALUES(?,'futures','2025-03-01',?,?,?)''', (symbol,state,stamp,error))
        with self.db:
            storage.stream_quality.reconcile(self.db, [BTC], NOW)
            trade_repair.observe(self.db, BTC, 'futures', 1, NOW)
            trade_repair.observe(self.db, BTC, 'futures', 50_000_002, NOW)
            daily(BTC,'error',NOW)
            self.db.execute("INSERT INTO series_gaps VALUES(?, 'openInterestHist',0,600000,'unavailable',3,0,?)", (BTC,NOW))
        with patch('operations.maintenance.backup_summary', return_value={'state':'error'}) as scheduled:
            first, = self.evaluate()
            self.assertEqual(first['value'], 4)
            for name in ('统计修补失败','成交修补失败','官方日包核对失败','定时备份失败'):
                self.assertIn(name, first['detail'])
            with self.db:
                trade_repair.retry(self.db, 1, NOW+1)
                daily('ETHUSDT','done',NOW+1)
                daily(BTC,'error',NOW+1,'已关闭自动核对')
                daily(BTC,'running',NOW+1)
                self.db.execute("INSERT INTO series_gaps VALUES('ETHUSDT','openInterestHist',0,0,'repaired',1,0,?)", (NOW+1,))
                for t in (0,600000):
                    storage.sample(self.db, BTC, 'openInterestHist', t, {})
            scheduled.return_value = {'state':'working'}
            self.assertEqual(self.evaluate(NOW+1), [first])
            self.assertEqual(len(alerts._issues(self.db, NOW+1)[1]), 4)
            with self.db:
                self.db.execute("UPDATE trade_gaps SET state='done'")
                self.db.execute("UPDATE official_jobs SET state='done' WHERE state='running'")
                storage.sample(self.db, BTC, 'openInterestHist', 300000, {})
            self.assertEqual(self.evaluate(NOW+2), [first])
            self.assertEqual(set(alerts._issues(self.db, NOW+2)[1]), {'定时备份失败'})
            scheduled.return_value = {'state':'verified'}
            self.assertIn('恢复', self.evaluate(NOW+3)[0]['detail'])

    def test_daily_legacy_fault_projection_ignores_matched_success_and_preserves_history(self):
        with self.db:
            self.db.execute("DELETE FROM settings WHERE key='alert_daily_seeded'")
            self.db.execute('DROP TRIGGER alert_daily_insert')
            for symbol, state in [(BTC,'error'),('ETHUSDT','error'),('ETHUSDT','done')]:
                self.db.execute('''INSERT INTO official_jobs(symbol,market,day,state,updated)
                    VALUES(?,'spot','2025-03-01',?,?)''', (symbol,state,NOW))
        for _ in range(2):
            alerts.initialize(self.db)
        self.assertEqual(self.db.execute('SELECT symbol FROM alert_daily_faults').fetchall(), [(BTC,)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM official_jobs').fetchone(), (3,))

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
