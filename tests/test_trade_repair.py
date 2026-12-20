import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import storage
import stream_quality
import trade_repair as repair


SYM = 'BTCUSDT'
DAY = repair.DAY
T = DAY*20_000
NOW = T+60_000


def row(uid, t=T, **extra):
    return {**dict(a=uid, T=t, m=True, f=uid*2, l=uid*2+1, p='0.25', q='3.5'), **extra}


class TradeRepairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)
        repair.initialize(self.db)
        self.stop = threading.Event()
        with self.db:
            stream_quality.reconcile(self.db, [SYM], T-3*DAY)

    def state(self):
        return repair.status(self.db, NOW)

    def seen(self, *ids, market='futures', t=T):
        with self.db:
            for uid in ids:
                repair.observe(self.db, SYM, market, uid, t)

    def events(self):
        return list(self.db.execute('''SELECT source,market,event_key FROM raw_events ORDER BY id'''))

    def check(self, now=NOW, req=None):
        repair.repair_one(self.db, self.root, now, req or Mock(side_effect=AssertionError), self.stop)

    def test_grace_delay_and_historical_only(self):
        self.seen(10, 13, 13)
        self.check(T+repair.GRACE-1)
        req = Mock(return_value=[row(11), row(12)])
        self.check(req=req)
        req.assert_called_once_with(storage.public.BASE, '/fapi/v1/aggTrades', symbol=SYM, fromId=11, limit=2)
        self.assertEqual(self.events(), [('rest-repair','futures','11'),('rest-repair','futures','12')])
        self.assertEqual(self.state()['recovered'], 2)
        self.assertEqual(self.state()['trades'][0]['state'], 'done')
        self.assertEqual(self.db.execute('SELECT count(*) FROM latest').fetchone(), (0,))
        self.assertEqual(self.db.execute('SELECT count(*) FROM alert_tape').fetchone(), (0,))
        self.db.execute('DELETE FROM raw_events')  # already archived
        self.db.commit()
        self.seen(11, 12, 14)
        self.check()
        self.assertEqual(self.events(), [])

    def test_reupgrade_does_not_repair_prints_already_recorded_during_rollback(self):
        self.seen(100)
        with self.db:
            for uid in range(101,111):
                storage.put(self.db,SYM,'aggTrade',T+uid,dict(id=uid))
                storage.queue_event(self.db,'websocket','futures',SYM,'aggTrade',T+uid,T+uid,row(uid,T+uid),uid)
        repair.initialize(self.db)
        self.seen(111,t=T+111)
        self.assertFalse(self.state()['trades'])
        repair.initialize(self.db)  # the live cursor is now ahead of the latest quote
        self.seen(112,t=T+112)
        self.assertFalse(self.state()['trades'])

    def test_daily_backlog_does_not_block_recent_repair(self):
        self.seen(3, 5, market='spot', t=T-3*DAY)
        self.seen(1, 3)
        req = Mock(return_value=[row(2)])
        with patch('official.load', return_value={'rows':[row(4,T-3*DAY)]}) as daily:
            repair.repair_one(self.db,self.root,NOW,req,self.stop,recent=True)
            daily.assert_not_called()
            req.assert_called_once()
            repair.repair_one(self.db,self.root,NOW,req,self.stop,recent=False)
            daily.assert_called_once()
            req.assert_called_once()
        self.assertEqual(self.state()['recovered'], 2)

    def test_spot_pagination_survives_restart(self):
        self.seen(1, 1004, market='spot')
        req = Mock(return_value=[row(i) for i in range(2,1002)])
        self.check(req=req)
        req.assert_called_once_with(storage.public.SPOT, '/api/v3/aggTrades', symbol=SYM, fromId=2, limit=1000)
        self.assertEqual(self.state()['trades'][0]['next'], 1002)
        self.assertEqual(self.state()['pending'], 1)
        self.db.close()
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)
        repair.initialize(self.db)
        self.seen(1005, market='spot')
        self.check(NOW+10_000, Mock(return_value=[row(1002),row(1003)]))
        self.assertEqual(self.state()['pending'], 0)
        self.assertEqual(self.state()['recovered'], 1002)
        self.assertEqual(len(self.events()), 1002)

    def test_out_of_order_split_and_sparse_api_keep_unknown_ids_open(self):
        self.seen(5, 12, 8, 8, 6, 10)
        self.assertEqual(self.state()['pending'], 3)
        self.seen(7, 9, 11, 13)
        self.assertEqual(self.state()['pending'], 0)
        self.seen(19)
        self.check(req=Mock(return_value=[row(15), row(17), row(19)]))
        pending = [(g['next'],g['last']) for g in self.state()['trades'] if g['state']=='pending']
        self.assertEqual(sorted(pending), [(14,14),(16,16),(18,18)])
        self.assertEqual([r[2] for r in self.events()], ['15','17'])
        self.seen(14,16,18)
        self.assertEqual(self.state()['pending'], 0)
        self.assertEqual(self.state()['recovered'], 2)

    def test_late_arrival_while_request_in_flight_does_not_duplicate(self):
        self.seen(1,4)

        def arrives(*args, **kwargs):
            self.assertFalse(self.db.in_transaction)
            other = storage.database(self.path)
            try:
                with other:
                    repair.observe(other, SYM, 'futures', 2, T)
            finally:
                other.close()
            return [row(2),row(3)]

        self.check(req=arrives)
        self.assertEqual(self.events(), [])
        self.check(req=Mock(return_value=[row(3)]))
        self.assertEqual(self.events(), [('rest-repair','futures','3')])
        self.assertEqual(self.state()['recovered'], 1)

    def test_pause_then_reactivate_without_extending_a_gap_over_unwatched_time(self):
        self.seen(5,8)
        with self.db:
            storage.remove_watch(self.db, SYM)
            stream_quality.reconcile(self.db, [], T+1000)
        self.check()
        self.assertEqual(self.state()['pending'], 0)
        self.assertEqual(self.state()['trades'][0]['state'], 'paused')
        with self.db:
            storage.add_watch(self.db, SYM, T+2000)
            stream_quality.reconcile(self.db, [SYM], T+2000)
        self.seen(900,t=T+3000)
        self.seen(6,t=T)  # delayed print from retiring subscription
        self.check(req=Mock(return_value=[row(7)]))
        self.assertEqual(self.state()['pending'], 0)
        self.assertEqual(self.events(), [('rest-repair','futures','7')])

    def test_repeated_empty_results_fall_back_to_daily_and_retry(self):
        self.seen(8,10)
        req = Mock(return_value=[])
        for t in (NOW, NOW+60_000, NOW+360_000):
            self.check(t, req)
        self.assertEqual(self.state()['trades'][0]['state'], 'daily')
        with patch('official.load', return_value={'rows':[]}) as daily:
            self.check(NOW+DAY//2)
            daily.assert_not_called()
            self.check(NOW+DAY)
            daily.assert_called_once_with(self.root, 'futures', SYM, storage.event_day(T), 'aggTrade',
                                          start_id=9, end_id=9, stop=self.stop)
        gap = self.state()['trades'][0]
        self.assertEqual((gap['state'],self.state()['failed']), ('unavailable',1))
        with self.db:
            repair.retry(self.db, gap['id'], NOW+DAY)
            for uid in (True, '1', -1, 2**64, gap['id']):
                with self.assertRaises(ValueError):
                    repair.retry(self.db, uid, NOW)
        self.check(NOW+DAY, Mock(return_value=[row(9)]))
        self.assertEqual(self.state()['failed'], 0)
        self.assertEqual(self.state()['recovered'], 1)

    def test_daily_cross_midnight_checks_both_days_without_skipping(self):
        self.seen(19,t=T-DAY*2-2000)
        self.seen(22,t=T-DAY*2+2000)
        with patch('official.load', side_effect=[{'rows':[row(20,T-DAY*2-1000)]},
                                                 {'rows':[row(21,T-DAY*2+1000)]}]) as load:
            self.check()
            self.assertEqual(self.state()['trades'][0]['next'], 21)
            self.check(NOW+10_000)
            self.assertEqual([c.args[3] for c in load.call_args_list],
                             [storage.event_day(T-DAY*3),storage.event_day(T-DAY*2)])
        self.assertEqual(self.events(), [('daily-repair','futures','20'),('daily-repair','futures','21')])
        self.assertEqual(self.state()['recovered'], 2)
        self.assertEqual(self.state()['pending'], 0)

    def test_corrupt_or_unrelated_rest_rows_never_committed(self):
        self.seen(11,14)
        for response in (None, [row(11)], [row(12),row(12)], [row(12),row(13,T+1)],
                         [row(12, m='yes')], [row(12,q='0')], [row(12,p='nan')],
                         [row(12,s='ETHUSDT')], [row(12,symbol='ETHUSDT')], [row(12,f=True)],
                         [row(12,extra=float('nan'))], [row(12),row(13),row(14)]):
            with self.subTest(response=response):
                with self.db:
                    self.db.execute('UPDATE trade_gaps SET due=0,attempts=0')
                self.check(req=Mock(return_value=response))
                self.assertTrue(self.state()['trades'][0]['error'])
                self.assertEqual(self.events(), [])
        self.check(NOW+60_000, Mock(side_effect=OSError('private details')))
        self.assertNotIn('private details', json.dumps(self.state()))

    def test_large_jump_requires_explicit_review_and_stop_discards_inflight_response(self):
        self.seen(1,50_000_002)
        self.check()
        gap = self.state()['trades'][0]
        self.assertEqual(gap['state'], 'unavailable')
        with self.db:
            repair.retry(self.db, gap['id'], NOW)

        def stopped(*args, **kwargs):
            self.stop.set()
            return [row(2)]

        self.check(req=stopped)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.state()['trades'][0]['next'], 2)

    def test_daily_failures_exhaust_budget_and_leave_no_fabricated_events(self):
        self.seen(3,7)
        now = NOW+3*DAY
        with patch('official.load', side_effect=OSError('private path')) as load:
            for delay in (*repair.DAILY_RETRY, DAY):
                self.check(now)
                now += delay
            self.check(now)
            self.assertEqual(load.call_count, len(repair.DAILY_RETRY)+1)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.state()['failed'], 1)
        self.assertNotIn('private path', json.dumps(self.state()))

    def test_transaction_failure_keeps_request_pending_and_replayable(self):
        self.seen(2,5)
        self.db.execute('''CREATE TRIGGER abort_fifth BEFORE INSERT ON raw_events
                           WHEN NEW.event_key='4' BEGIN SELECT RAISE(ABORT,'test'); END''')
        req = Mock(return_value=[row(3),row(4)])
        with self.assertRaises(sqlite3.IntegrityError):
            self.check(req=req)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.state()['pending'], 1)
        self.assertEqual(self.state()['recovered'], 0)
        self.db.execute('DROP TRIGGER abort_fifth')
        self.check(req=req)
        self.assertEqual(self.state()['recovered'], 2)

    def test_legacy_only_once_and_never_eligible_for_blind_repair(self):
        with self.db:
            self.db.execute("DELETE FROM settings WHERE key='trade_recovered'")
            for reason in ('非跳号', '成交序号跳跃 8–9 · 待核实', '成交序号跳跃 9–8 · 待核实'):
                self.db.execute('INSERT INTO stream_interruptions VALUES(NULL,?,?,?,?,?)',
                                (SYM,'spot:aggTrade',T-1,T,reason))
        for _ in range(2):
            repair.initialize(self.db)
        self.check()
        self.assertEqual([g['state'] for g in self.state()['trades']], ['legacy'])
        self.assertEqual(self.state()['pending'], 0)
        self.assertEqual(repair.status(None, NOW)['trades'], [])
