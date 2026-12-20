import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import collector
import quality
import storage
import stream_quality
import trade_repair


S = 'BTCUSDT'
T = 20000*storage.DAY
END = T+storage.DAY
DAY = storage.event_day(T)
M = storage.MINUTE


def bar(offset, close='101'):
    t = T+offset*M
    return [t, '100', '105', '98', close, '2', t+M-1, '200', 3, '1', '100', '0']


class QualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.stop = threading.Event()
        self.request = dict(action='verify', symbol=S, day=DAY, market='futures')

    def window(self, stamp, symbols=(S,), status='TRADING'):
        with self.db:
            storage.put(self.db, S, 'exchangeInfo', stamp, [dict(status=status)])
            quality.windows(self.db, symbols, stamp)

    def read(self):
        return {r['name']: r for r in quality.audit(self.db, DAY, END+600000) if r['symbol']==S}

    def test_unobserved_edges_are_missing_but_no_inferred_spot_window(self):
        self.window(T)
        with self.db:
            storage.save_bars(self.db, S, '1m', [bar(n) for n in range(7, 15)], END)
        rows = self.read()
        self.assertEqual([rows['1m'][k] for k in ('expected','count','missing')], [1440, 8, 1432])
        self.assertEqual(rows['openInterestHist']['missing'], 288)
        self.assertIsNone(rows['spot_1m']['expected'])
        self.assertIsNone(rows['spot_1m']['missing'])

    def test_stop_and_resume_mid_bar_uses_full_windows_only(self):
        self.window(T+1)
        self.window(T+5*M, ())
        self.window(T+10*M)
        self.window(T+15*M+15, status='BREAK')
        rows = self.read()
        self.assertEqual(rows['1m']['expected'], 9)
        self.assertEqual(rows['5m']['expected'], 1)
        self.assertEqual(rows['openInterestHist']['expected'], 2)

    def test_delayed_audit_after_downtime_and_recalculation(self):
        self.window(T)
        now = END+2*storage.DAY+6*M
        for _ in range(4):
            quality.schedule(self.db, now)
        self.assertEqual(self.db.execute('SELECT count(*) FROM coverage_days').fetchone()[0], 3)
        with self.db:
            quality.change(self.db, dict(action='audit', day=DAY), now)
            storage.save_bars(self.db, S, '1m', [bar(3)], now)
        quality.schedule(self.db, now)
        result = quality.status(self.db, now)
        self.assertEqual(sum(r['count'] for r in result['days']), 1)
        self.assertGreater(result['summary']['missing'], 0)

    def test_official_minutes_keep_local_conflicts_and_source(self):
        with self.db:
            storage.save_bars(self.db, S, '1m', [bar(0),bar(1)], END)
            quality.change(self.db, self.request, END)
        def load(*a, **kw):
            self.assertFalse(self.db.in_transaction)
            return dict(rows=[bar(0,'101.000'),bar(1,'99'),bar(4)], checksum='a'*64, total=3)
        with patch('official.load', side_effect=load):
            quality.check_one(self.db, self.root, self.stop)
        job = quality.status(self.db, END)['jobs'][0]
        self.assertEqual([job[k] for k in ('state','checked','inserted','different')], ['done',3,1,1])
        diff, = quality.query(self.db, END, dict(view='diff',id=str(job['id'])))['rows']
        self.assertEqual((diff['fields'],diff['local'][4],diff['official'][4]),([4],'101','99'))
        self.assertEqual([r[4] for r in storage.bars_from(self.db, S, '1m', T, END)], ['101']*3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM candle_revisions WHERE source='daily'").fetchone()[0], 1)

    def test_bad_local_payload_cannot_be_replaced_by_daily(self):
        with self.db:
            self.db.execute("INSERT INTO candles VALUES(?, '1m', ?, '[]')", (S,T))
            quality.change(self.db, self.request, END)
        with patch('official.load', return_value=dict(rows=[bar(0)], checksum='a'*64, total=1)):
            quality.check_one(self.db, self.root, self.stop)
        job = quality.status(self.db, END)['jobs'][0]
        self.assertEqual((job['different'], job['inserted']), (1, 0))
        self.assertEqual(self.db.execute('SELECT payload FROM candles').fetchone(), ('[]',))

    def check_packet(self, rows, checksum='a', market='futures'):
        with self.db:
            quality.change(self.db, dict(self.request,market=market), END)
        packet = dict(rows=rows, checksum=checksum*64, total=len(rows))
        with patch('official.load', return_value=packet), patch.object(quality,'now_ms',return_value=END+M):
            quality.check_one(self.db, self.root, self.stop)
        report = quality.query(self.db, END+M, dict(view='diagnostics',symbol=S,hours='24'))
        job = quality.status(self.db, END+M)['jobs'][0]
        self.assertEqual(job['state'], 'done')
        return report, job

    def test_full_daily_recheck_and_changed_file_never_count_as_independent(self):
        rows = [bar(i) for i in range(1440)]
        for inserted in (1440,0):
            report,job = self.check_packet(rows)
            self.assertEqual(job['inserted'],inserted)
            self.assertEqual(report['origins'],dict(realtime=0,backfill=1440,unknown=0,revised=0,
                                                    compared=0,matched=0,checked=1440,reports=1,untracked=0))
            self.assertIsNone(report['measures'][5]['value'])
        rows[0] = bar(0,'103')
        report,job = self.check_packet(rows,'b')
        self.assertEqual(job['different'],1)
        self.assertEqual(report['origins']['compared'],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM official_diffs WHERE job=?',(job['id'],)).fetchone(),(1,))
        self.assertEqual(storage.bars_from(self.db,S,'1m',T,T+M)[0][4],'101')

    def test_initial_source_and_current_independence_are_distinct(self):
        with self.db:
            for i,source in enumerate(('websocket','websocket','rest-repair','daily','rest')):
                storage.save_bars(self.db,S,'1m',[bar(i)],END,source=source,received=END)
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)',(S,'1m',T+5*M,storage.encode(bar(5))))
            storage.save_bars(self.db,S,'1m',[bar(1,'102')],END,source='rest',received=END+100)
            storage.save_bars(self.db,S,'1m',[bar(3,'102')],END,source='rest',received=END+200)
            self.db.execute('UPDATE candles SET payload=? WHERE opened=?',(storage.encode(bar(4,'102')),T+4*M))
        report,job = self.check_packet([bar(i) for i in range(7)])
        self.assertEqual((job['inserted'],job['different']),(1,3))
        # First source of #1 is WS, #3 came from the daily file before REST
        # corrected it. The legacy edit to #4 invalidates the current proof.
        self.assertEqual(report['origins'],dict(realtime=2,backfill=4,unknown=1,revised=3,
                                                compared=4,matched=2,checked=7,reports=1,untracked=0))
        self.assertEqual(report['measures'][5]['value'],50)
        report,_ = self.check_packet([bar(0),bar(1)],market='spot')
        self.assertEqual(report['origins']['checked'],9)
        self.assertEqual(report['origins']['backfill'],6)
        self.assertEqual(report['origins']['reports'],2)
        self.assertEqual(report['measures'][5]['value'],50)

    def test_interrupted_download_remains_queued(self):
        with self.db:
            quality.change(self.db, self.request, END)
        self.stop.set()
        with patch('official.load', side_effect=InterruptedError):
            quality.check_one(self.db, self.root, self.stop)
        self.assertEqual(quality.status(self.db, END)['jobs'][0]['state'], 'pending')
        self.stop.clear()
        with patch('official.load', return_value=dict(rows=[bar(0)], checksum='a'*64, total=1)):
            quality.check_one(self.db, self.root, self.stop)
        self.assertEqual(quality.status(self.db, END)['jobs'][0]['inserted'], 1)

    def test_old_days_are_revisited_after_a_late_repair(self):
        self.window(T)
        now = END+2*storage.DAY+10*M
        for _ in range(3):
            quality.schedule(self.db, now)
        with self.db:
            storage.save_bars(self.db, S, '1m', [bar(10)], now)
        for _ in range(3):
            quality.schedule(self.db, now+7*60*M)
        self.assertEqual(sum(r['count'] for r in quality.status(self.db, now)['days']), 1)

    def test_invalid_package_rolls_back_and_does_not_leak_network_details(self):
        with self.db:
            quality.change(self.db, self.request, END)
        with self.assertLogs(level='ERROR'), patch('official.load', side_effect=OSError('details')):
            quality.check_one(self.db, self.root, self.stop)
        job = quality.status(self.db, END)['jobs'][0]
        self.assertEqual(job['state'], 'error')
        self.assertNotIn('details', job['error'])
        self.assertFalse(storage.bars_from(self.db, S, '1m', T, END))

    def test_reject_today_unknown_symbol_and_duplicate_jobs(self):
        with self.db:
            quality.change(self.db, self.request, END)
            for changes in ({'day':storage.event_day(END)}, {'day':'2016-12-31'}, {'market':'other'},
                            {'symbol':'AAAUSDT'}, {'junk':1}, {}):
                with self.assertRaises(ValueError):
                    quality.change(self.db, dict(self.request, **changes), END)
        empty=sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        self.assertEqual(quality.status(empty, END)['days'], [])

    def test_historical_calendar_manual_reaudit_and_jobs(self):
        later = END+400*storage.DAY
        self.window(T)
        with self.db:
            quality.change(self.db, dict(action='audit',day=DAY), later)
            quality.change(self.db, self.request,later)
        quality.schedule(self.db,later)
        self.assertFalse(quality.status(self.db,later)['days'])
        page = quality.query(self.db,later,dict(end=DAY))
        self.assertEqual(page['end'],DAY)
        self.assertTrue(page['days'])
        job, = quality.query(self.db,later,dict(view='jobs',day=DAY))['rows']
        self.assertEqual(job['mode'],'manual')
        self.assertTrue(quality.query(self.db,later,dict(view='report',period='month',day=DAY))['computed'])
        for args in [dict(end='bad'),dict(end=storage.event_day(later)),dict(view='jobs',day=DAY,offset='-1')]:
            with self.assertRaises(ValueError):
                quality.query(self.db,later,args)

    def test_automatic_verification_is_bounded_idempotent_and_persistent(self):
        self.window(T)
        stamp = END+360*M
        self.assertIsNone(quality.plan_daily(self.db,stamp-1))
        self.assertEqual(quality.plan_daily(self.db,stamp),1)
        self.assertIsNone(quality.plan_daily(self.db,stamp))
        self.assertEqual(quality.status(self.db,stamp)['jobs'][0]['mode'],'auto')
        with patch.object(quality,'now_ms',return_value=stamp), self.assertLogs(level='ERROR'), \
                patch('official.load',side_effect=OSError):
            quality.check_one(self.db,self.root,self.stop)
        self.assertIsNone(quality.plan_daily(self.db,stamp+359*M))
        self.assertEqual(quality.plan_daily(self.db,stamp+360*M),2)
        with patch('official.load',return_value=dict(rows=[bar(0)],checksum='b'*64,total=1)):
            quality.check_one(self.db,self.root,self.stop)
        self.assertIsNone(quality.plan_daily(self.db,stamp+720*M))
        with self.db:
            quality.change(self.db,dict(action='auto',enabled=False),stamp)
            with self.assertRaises(ValueError):
                quality.change(self.db,dict(action='auto',enabled='0'),stamp)
        quality.initialize(self.db)
        self.assertFalse(quality.status(self.db,stamp)['auto'])
        self.assertIsNone(quality.plan_daily(self.db,stamp+storage.DAY))
        with self.db:
            quality.change(self.db,dict(action='auto',enabled=True),stamp)
        self.assertEqual(quality.plan_daily(self.db,stamp+storage.DAY),3)

    def test_disabling_auto_cancels_inflight_without_touching_manual(self):
        self.window(T)
        stamp = END+360*M
        quality.plan_daily(self.db,stamp)
        def disable(*args, **kw):
            with self.db:
                quality.change(self.db,dict(action='auto',enabled=False),stamp+1)
                quality.change(self.db,dict(self.request,market='spot'),stamp+1)
            return dict(rows=[bar(1)],checksum='b'*64,total=1)
        with patch('official.load',side_effect=disable):
            quality.check_one(self.db,self.root,self.stop)
        self.assertFalse(storage.bars_from(self.db,S,'1m',T,END))
        states = [j['state'] for j in quality.status(self.db,stamp)['jobs']]
        self.assertEqual(states,['pending','error'])
        with patch('official.load',return_value=dict(rows=[bar(2)],checksum='a'*64,total=1)):
            quality.check_one(self.db,self.root,self.stop)
        self.assertEqual(len(storage.bars_from(self.db,S,'spot_1m',T,END)),1)

    def test_manual_errors_do_not_consume_automatic_budget_and_old_days_are_partial(self):
        self.window(T)
        with self.db:
            for _ in range(5):
                self.db.execute("INSERT INTO official_jobs(symbol,market,day,state,updated) VALUES(?,?,?,'error',?)",
                                (S,'futures',DAY,END))
            self.db.execute('INSERT INTO coverage_days VALUES(?,?,?)',(DAY,END,storage.encode([
                dict(symbol=S,name='1m',count=1,expected=1,missing=0)])))
        self.assertIsNotNone(quality.plan_daily(self.db,END+360*M))
        rows = quality.status(self.db,END)['days']
        self.assertTrue(any(row['name']=='4h' and row['missing'] is None for row in rows))

    def test_late_stream_print_consumes_jump_before_live_filter(self):
        with self.db:
            stream_quality.reconcile(self.db, (S,), T)
            for i in (1, 3, 2):
                row = dict(s=S, a=i, E=T+i, T=T+i, p='1', q='1', m=False)
                collector.stream_event(self.db, dict(symbol=S, kind='aggTrade', data=row), T+60000 if i==2 else T+i)
        self.assertEqual(quality.status(self.db, END)['trades'][0]['state'], 'done')
        self.assertEqual(storage.get(self.db, S, 'aggTrade', T+4, 1000)['id'], 3)

    def test_upgrade_carries_only_current_watch_trade_id(self):
        with self.db:
            stream_quality.reconcile(self.db, (S,), T)
            storage.put(self.db, S, 'aggTrade', T, dict(id=100))
            storage.put(self.db, S, 'spot_aggTrade', T-1, dict(id=100))
        trade_repair.initialize(self.db)
        with self.db:
            for kind in ('aggTrade', 'spot_aggTrade'):
                row = dict(s=S, a=111, E=T+1, T=T+1, p='1', q='1', m=False)
                collector.stream_event(self.db, dict(symbol=S, kind=kind, data=row), T+1)
        gap, = quality.status(self.db, END)['trades']
        self.assertEqual((gap['market'],gap['first'],gap['last']), ('futures',101,110))

    def test_malformed_late_trade_does_not_consume_missing_id(self):
        with self.db:
            stream_quality.reconcile(self.db, (S,), T)
            for i in (10, 12, 11):
                row = dict(s=S, a=i, E=T+i, T=T+i, p='1', q='1', m=False)
                if i == 11:
                    del row['p']
                collector.stream_event(self.db, dict(symbol=S, kind='aggTrade', data=row), T+15)
            self.assertEqual(quality.status(self.db, END)['summary']['pending'], 1)
            collector.stream_event(self.db, dict(symbol=S, kind='aggTrade', data=dict(row, p='1')), T+15)
        self.assertEqual(quality.status(self.db, END)['summary']['pending'], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM raw_events WHERE kind='aggTrade_invalid'").fetchone(), (1,))

    def test_old_failures_remain_auditable_after_retry(self):
        with self.db:
            for i in range(103):
                gap = trade_repair._new(S,'futures',3*i+1,3*i+2,T,T+i)
                trade_repair._save(self.db, gap._replace(state='unavailable' if i < 2 else 'done'))
        query = lambda **args: quality.query(self.db,END,args)
        self.assertEqual(query(view='trades',state='open')['total'],2)
        self.assertEqual(query(view='trades',offset='100')['trades'][-1]['id'],1)
        with self.db:
            quality.change(self.db, dict(action='retry',ids=[1,2]),END)
        quality.initialize(self.db)
        self.assertEqual(query(view='trades',state='unavailable')['total'],0)
        self.assertEqual(query(view='failures',symbol=S,market='futures')['total'],2)
        self.assertEqual(query(view='failures',market='spot')['total'],0)
        self.assertEqual(query(view='links')['total'],0)
        with self.assertRaises(ValueError):
            query(view='failures',offset='-1')
