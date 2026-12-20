import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import gap_jobs as jobs
import quality_calendar as calendar
import storage
from storage import DAY, MINUTE, event_day


BTC = 'BTCUSDT'
ETH = 'ETHUSDT'
MONDAY = calendar._begin('2025-12-01')
NOW = MONDAY+8*DAY
DATE = event_day(MONDAY)


def bar(t, width=MINUTE, close='101'):
    return [t,'100','104','99',close,'10',t+width-1,'1000',20,'4','400','0']


def candles(base, path, **params):
    step = storage.WIDTH[params['interval']]
    return [bar(t, step) for t in range(params['startTime'], params['endTime']+1, step)]


def stat(t, value='10'):
    return dict(timestamp=t, symbol=BTC, sumOpenInterest=value, longShortRatio='1', buySellRatio='1')


class GapJobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'market.sqlite3'
        self.open()
        self.clock = Mock(return_value=NOW)
        for module in (storage, jobs):
            clock = patch.object(module, 'now_ms', self.clock)
            clock.start()
            self.addCleanup(clock.stop)

    def open(self):
        self.db = storage.database(self.path, initialize=True)
        jobs.initialize(self.db)
        self.addCleanup(self.db.close)

    def window(self, end=MONDAY+MINUTE, symbol=BTC, market='futures', start=MONDAY):
        with self.db:
            self.db.execute('INSERT INTO coverage_windows VALUES(?,?,?,?)', (symbol, market, start, end))

    def change(self, **payload):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            return jobs.change(self.db, payload, self.clock.return_value)['id']

    def create(self, **extra):
        return self.change(**dict(dict(action='create', symbols=[BTC], names=['1m'], start=DATE, end=DATE), **extra))

    def job(self, uid=1):
        result = jobs.status(self.db, self.clock.return_value)
        json.dumps(result, allow_nan=False)
        return next(row for row in result['jobs'] if row['id']==uid)

    def test_old_database_and_parameter_allowlist(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        old.execute('PRAGMA query_only=ON')
        for db in (None, old):
            self.assertFalse(jobs.has_faults(db))
            self.assertFalse(jobs.status(db, NOW)['ready'])
            with self.assertRaises(ValueError):
                jobs.change(db, {}, NOW)
        for case in (dict(start=None),dict(end='2025-02-29'),dict(end=event_day(NOW)),dict(start='2016-01-01'),
                     dict(start=event_day(MONDAY-90*DAY)),dict(start=event_day(MONDAY+DAY)),dict(names=['aggTrade']),
                     dict(names=['spot_15m']),dict(names=[['1m']]),dict(names=['1m','1m']),dict(symbols=[BTC,BTC]),
                     dict(symbols=['UNWATCHEDUSDT']),dict(symbols=BTC),dict(origin='example'),dict(names=[]),
                     dict(names=list(jobs.NAMES),symbols=[BTC,ETH],start=event_day(MONDAY-20*DAY))):
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.create(**case)
        self.assertEqual(self.db.execute('SELECT count(*) FROM gap_jobs').fetchone()[0], 0)
        for idx, name in enumerate(jobs.NAMES[:8], 1):
            self.assertEqual(self.create(names=[name]), idx)
        self.change(id=1,action='pause')
        with self.assertRaises(ValueError):
            self.create(names=['1d'])
        self.change(id=2, action='cancel')
        with self.assertRaisesRegex(ValueError, '重叠'):
            self.create(symbols=[BTC,ETH])
        for args in (dict(action='pause',id=2),dict(action='resume',id=True),dict(action='cancel',id=0),
                     dict(action='cancel',id=9),dict(action='retry',id=1),dict(action='resume',id=1,key='x')):
            with self.assertRaises(ValueError):
                self.change(**args)

    def test_calendar_changes_unknown_days_and_pagination(self):
        uid = self.create(symbols=[BTC, ETH], names=['1w','spot_5m'], end=event_day(MONDAY+7*DAY),
                          start=event_day(MONDAY-7*DAY))
        self.window(end=MONDAY+7*DAY)
        self.window(symbol=ETH, market='spot', end=MONDAY+5*MINUTE-1)
        fetch = Mock(side_effect=candles)
        for _ in range(60):
            self.assertTrue(jobs.step(self.db, fetch))
        self.assertEqual(fetch.call_count, 1)
        result = self.job()
        self.assertEqual((result['total'],result['unknown'],result['completed'],result['inserted']), (60,59,60,1))
        self.assertEqual(result['state'],'done')
        self.assertEqual(storage.tail(self.db, BTC, '1w', NOW, 1), [bar(MONDAY, 7*DAY)])
        self.assertEqual(len(result['items']),12)
        self.assertEqual(len(jobs.details(self.db,NOW,str(uid),'50')['rows']),10)
        for key, offset in ((uid,'-1'), (uid,1.0), (2,0), (2**63,0), (True,0)):
            with self.assertRaises(ValueError):
                jobs.details(self.db, NOW, key, offset)

    def test_all_native_periods_and_series_use_native_observations(self):
        self.create(names=list(jobs.NAMES))
        self.window(end=MONDAY+7*DAY)
        self.window(market='spot', end=MONDAY+5*MINUTE)
        calls = {}
        def request(base, path, **params):
            self.assertFalse(self.db.in_transaction)
            self.assertLessEqual(params['limit'], jobs.PAGE+1)
            self.assertEqual(params['symbol'],BTC)
            if path.endswith('/klines'):
                name = ('spot_' if base==storage.public.SPOT else '')+params['interval']
                calls.setdefault(name, []).append(params['startTime'])
                return candles(base,path,**params)
            name = path.split('/')[-1]
            calls.setdefault(name, []).append(params['startTime'])
            shift = 5*MINUTE if name == 'takerlongshortRatio' else 0
            return [stat(t-shift) for t in range(params['startTime'],params['endTime'],5*MINUTE)]
        for _ in range(50):
            if not jobs.step(self.db, request):
                break
        self.assertEqual(set(calls), set(jobs.NAMES))
        self.assertEqual(calls['takerlongshortRatio'][0],MONDAY+5*MINUTE)
        self.assertEqual(calls['1m'], list(range(MONDAY,MONDAY+DAY,jobs.PAGE*MINUTE)))
        self.assertEqual(self.job()['state'],'done')
        self.assertEqual(self.job()['remaining'],0)
        self.assertEqual(self.job()['inserted'], self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0])
        self.assertEqual(self.db.execute('SELECT DISTINCT day FROM raw_events').fetchall(), [(DATE,)])
        self.assertEqual(self.db.execute('SELECT DISTINCT received FROM raw_events').fetchall(), [(NOW,)])
        self.assertEqual(self.db.execute('SELECT DISTINCT source FROM candle_revisions').fetchall(), [('rest-repair',)])
        self.assertEqual(self.db.execute('SELECT * FROM coverage_requests').fetchall(), [(DATE,)])
        self.assertFalse(self.db.execute('SELECT 1 FROM latest').fetchone())
        self.assertFalse(any(r['missing'] for r in calendar.audit(self.db, DATE, NOW)))

    def test_buy_and_sell_volume_without_ratio_does_not_close_a_ratio_gap(self):
        with self.assertRaises(ValueError):
            jobs._fetch(lambda *a,**kw: [dict(timestamp=MONDAY,buyVol='10',sellVol='5')],
                        BTC,'takerlongshortRatio',{MONDAY})

    def test_never_fills_outside_coverage_or_replaces_concurrent_close(self):
        self.create()
        self.window(end=MONDAY+3*MINUTE)
        self.window(start=MONDAY+4*MINUTE,end=MONDAY+5*MINUTE)
        with self.db:
            storage.save_bars(self.db, BTC, '1m', [bar(MONDAY+MINUTE,close='103')], NOW)
        def fetch(*args, **kwargs):
            self.assertFalse(self.db.in_transaction)
            with self.db:
                storage.save_bars(self.db,BTC,'1m',[bar(MONDAY,close='102')], NOW, source='websocket')
            return candles(*args, **kwargs)
        jobs.step(self.db, fetch)
        result = self.job()
        self.assertEqual((result['missing'],result['inserted'],result['remaining']), (3,2,0))
        self.assertEqual([r[4] for r in storage.tail(self.db,BTC,'1m',NOW,10)],['102','103','101','101'])
        self.assertFalse(self.db.execute('SELECT * FROM candle_revisions WHERE revision>0').fetchone())
        self.create()
        request = Mock()
        jobs.step(self.db, request)
        request.assert_not_called()
        self.assertEqual(self.job(2)['missing'], 0)

    def test_partial_page_survives_restart_and_fences_old_requests(self):
        self.window(end=MONDAY+(jobs.PAGE+1)*MINUTE)
        uid = self.create()
        jobs.step(self.db, candles)
        self.assertEqual(self.job()['inserted'], jobs.PAGE)
        self.db.close()
        self.open()
        def fetch(*args, **kwargs):
            self.assertEqual(kwargs['startTime'],MONDAY+jobs.PAGE*MINUTE)
            self.change(action='pause',id=uid)
            self.change(action='resume',id=uid)
            return candles(*args, **kwargs)
        jobs.step(self.db, fetch)
        self.assertEqual(self.job()['remaining'],1)
        stop = threading.Event()
        def shutdown(*args, **kwargs):
            stop.set()
            return candles(*args, **kwargs)
        jobs.step(self.db, shutdown, stop)
        self.db.close()
        self.open()
        self.assertEqual(self.job()['remaining'],1)
        def cancel(*args, **kwargs):
            self.change(action='cancel',id=uid)
            return candles(*args, **kwargs)
        jobs.step(self.db, cancel)
        self.assertEqual(self.job()['state'],'cancelled')
        self.assertEqual(self.job()['items'][0]['state'],'cancelled')
        self.assertEqual(self.db.execute('SELECT count(*) FROM candles').fetchone()[0],jobs.PAGE)
        self.assertFalse(jobs.step(self.db, candles))
        self.create()
        jobs.step(self.db, candles)
        self.assertEqual(self.job(2)['inserted'],1)

    def test_pressure_and_removed_watch_do_not_spend_attempts(self):
        uid = self.create()
        self.window()
        request = Mock(side_effect=candles)
        with self.db:
            self.db.execute('UPDATE queue_totals SET rows=50000')
        self.assertFalse(jobs.step(self.db, request))
        with self.db:
            self.db.execute('UPDATE queue_totals SET rows=0')
            storage.put(self.db,'','archive',NOW,dict(error='busy'))
        self.assertFalse(jobs.step(self.db, request))
        with self.db:
            storage.put(self.db,'','archive',NOW,{})
        for value in (dict(ingest=dict(blocked=True)),dict(ingest=dict(stalled=True)),dict(ingest=dict(waiting=1)),
                      dict(restBackoff=30),dict(queued=6)):
            with self.db:
                storage.put(self.db,'','collector',NOW,value)
            self.assertTrue(jobs.status(self.db,NOW)['pressure'])
            self.assertFalse(jobs.step(self.db, request))
        request.assert_not_called()
        self.assertEqual(self.job()['items'][0]['attempts'],0)
        with self.db:
            storage.put(self.db,'','collector',NOW,{})
        def remove(*args, **kwargs):
            with self.db:
                storage.remove_watch(self.db,BTC)
            return candles(*args, **kwargs)
        jobs.step(self.db, remove)
        self.assertEqual(self.job()['state'],'paused')
        self.assertEqual(self.db.execute('SELECT count(*) FROM candles').fetchone()[0],0)
        with self.assertRaises(ValueError):
            self.change(action='resume',id=uid)
        with self.db:
            storage.add_watch(self.db,BTC,NOW)
        self.change(action='resume',id=uid)
        jobs.step(self.db, request)
        self.assertEqual(self.job()['state'],'done')

    def test_backoff_sparse_and_malformed_pages_then_retry_only_failures(self):
        uid = self.create(symbols=[BTC, ETH])
        self.window(end=MONDAY+2*MINUTE)
        limited = HTTPError('',429,'unavailable',{'Retry-After':'600'},None)
        jobs.step(self.db, Mock(side_effect=limited))
        jobs.step(self.db, candles)  # ETH has no evidence; not blocked by BTC throttling.
        self.assertEqual(self.job()['unknown'],1)
        self.assertEqual(self.job()['nextAt'],NOW+600000)
        self.assertFalse(jobs.step(self.db, candles))
        self.clock.return_value += 600000
        jobs.step(self.db, Mock(return_value=[bar(MONDAY),bar(MONDAY+2*MINUTE)]))
        self.assertEqual(self.job()['inserted'],1)
        self.clock.return_value += 300000
        jobs.step(self.db, Mock(return_value=[bar(MONDAY+MINUTE)]))  # No following open.
        self.assertEqual(self.job()['state'],'error')
        self.assertEqual(self.job()['failed'],1)
        self.assertEqual(self.job()['remaining'],1)
        self.assertTrue(jobs.has_faults(self.db))
        self.change(action='retry',id=uid)
        self.assertTrue(jobs.has_faults(self.db))
        jobs.step(self.db, candles)
        self.assertFalse(jobs.has_faults(self.db))
        self.assertEqual(self.job()['state'],'done')
        self.assertEqual((self.job()['missing'],self.job()['inserted'],self.job()['completed']),(2,2,2))
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0],2)

    def test_response_validation_rejects_misalignment_and_invalid_values_atomically(self):
        second = bar(MONDAY+MINUTE)
        following = bar(MONDAY+2*MINUTE)
        for position, value in ((0,MONDAY),(0,MONDAY+1),(1,'nan'),(2,'1'),(3,False),(4,'120'),(5,'-10'),
                                (6,MONDAY),(7,'+inf'),(8,False),(8,-1),(9,'11'),(10,'1100'),
                                (10,'1000.00000000000000001')):
            invalid = second[:]
            invalid[position] = value
            with self.subTest(position=position), self.assertRaises(ValueError):
                jobs._fetch(Mock(return_value=[bar(MONDAY),invalid,following]), BTC,'1m',{MONDAY,MONDAY+MINUTE})
        for response in ([bar(MONDAY)], [bar(MONDAY),[]], {}, [], [[MONDAY],following], [second,[following[0]]]):
            with self.subTest(response=response), self.assertRaises(ValueError):
                jobs._fetch(Mock(return_value=response), BTC,'1m',{MONDAY,MONDAY+MINUTE})
        for extra in ('\ud800',float('nan'),'0'*4096):
            with self.assertRaises(ValueError):
                jobs._fetch(Mock(return_value=[dict(stat(MONDAY),extra=extra)]),BTC,'openInterestHist',{MONDAY})

    def test_series_horizon_partial_repair_and_independent_fault_recovery(self):
        name = 'openInterestHist'
        uid = self.create(names=[name])
        self.window(end=MONDAY+10*MINUTE)
        self.clock.return_value = MONDAY+28*DAY+5*MINUTE
        request = Mock(return_value=[stat(MONDAY+5*MINUTE)])
        jobs.step(self.db, request)
        self.assertEqual(request.call_args.kwargs['startTime'],MONDAY+5*MINUTE)
        self.assertEqual((self.job()['failed'],self.job()['inserted'],self.job()['remaining']), (1,1,1))
        self.assertTrue(jobs.has_faults(self.db))
        self.change(action='retry',id=uid)
        jobs.step(self.db, request)
        request.assert_called_once()
        self.assertTrue(jobs.has_faults(self.db))
        with self.db:
            storage.sample(self.db,BTC,name,MONDAY,stat(MONDAY))
        self.clock.return_value += 60000
        jobs.step(self.db, request)
        self.assertFalse(jobs.has_faults(self.db))
        self.assertEqual(self.job()['state'], 'error')  # Previous result remains an audit record.

    def test_transaction_failure_does_not_advance_or_leave_partial_rows(self):
        self.create()
        self.window(end=MONDAY+2*MINUTE)
        with self.db:
            self.db.execute('''CREATE TRIGGER fail_gap BEFORE INSERT ON raw_events WHEN NEW.id<>0
                               AND (SELECT count(*) FROM raw_events)>0 BEGIN SELECT RAISE(ABORT,'fail'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            jobs.step(self.db, candles)
        self.assertEqual(self.job()['completed'], 0)
        for table in ('candles','raw_events','candle_revisions','coverage_requests'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)
        with self.db:
            self.db.execute('DROP TRIGGER fail_gap')
        jobs.step(self.db,candles)
        self.assertEqual(self.job()['inserted'], 2)
