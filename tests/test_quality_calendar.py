import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import quality_calendar as calendar
import storage
from storage import DAY, MINUTE, WIDTH, event_day


S = 'ABCUSDT'
MONDAY = calendar._begin('2024-02-26')


class CalendarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'market.sqlite3'
        self.open_db()
        with self.db:
            self.db.execute('DELETE FROM watch_config')

    def open_db(self):
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)

    def window(self, begin, end=None, market='futures'):
        with self.db:
            self.db.execute('INSERT INTO coverage_windows VALUES(?,?,?,?)', (S,market,begin,end))

    def audit(self, start=MONDAY, now=MONDAY+7*DAY):
        rows = calendar.audit(self.db, event_day(start), now)
        return {r['name']:r for r in rows if r['symbol']==S}

    def test_all_frames_and_closed_monday_monitored_through_sunday(self):
        self.window(MONDAY,MONDAY+7*DAY)
        self.window(MONDAY,MONDAY+7*DAY,market='spot')
        self.assertNotIn('1w', self.audit(now=MONDAY+7*DAY-1))
        self.assertNotIn('1w', self.audit(start=MONDAY+DAY,now=MONDAY+10*DAY))
        rows = self.audit()
        self.assertEqual(len(WIDTH),11)
        for name, width in WIDTH.items():
            self.assertEqual(rows[name]['expected'],max(1,DAY//width),name)
            self.assertEqual(rows[name]['missing'],rows[name]['expected'])
        self.assertEqual(rows['spot_1m']['expected'],1440)
        self.assertEqual(rows['spot_5m']['expected'],288)
        with self.db:
            end = MONDAY+7*DAY
            bar = [MONDAY,'1','2','1','1','1',end-1,'1',1,'1','1','0']
            storage.save_bars(self.db,S,'1w',[bar],end)
        self.assertEqual(self.audit()['1w']['missing'],0)

    def test_partial_periods_never_bridge_subscription_gaps(self):
        self.window(MONDAY,MONDAY+2*DAY)
        self.window(MONDAY+2*DAY+1,MONDAY+7*DAY)
        self.assertIsNone(self.audit()['1w']['expected'])
        self.assertIsNone(self.audit()['1w']['missing'])
        partial = self.audit(start=MONDAY+2*DAY)
        self.assertEqual(partial['1h']['expected'],23)
        self.assertEqual(partial['12h']['expected'],1)
        self.assertIsNone(partial['1d']['expected'])
        self.assertEqual(partial['takerlongshortRatio']['expected'],287)
        self.assertIsNone(partial['spot_1m']['expected'])

    def test_recent_monday_is_revisited_when_week_closes_before_ttl(self):
        self.window(MONDAY)
        end = MONDAY+7*DAY
        self.assertNotIn('1w',self.audit(now=end-1))
        for d in range(1,7):
            self.audit(start=MONDAY+d*DAY,now=end)
        result = calendar.schedule(self.db,end+5*MINUTE)
        self.assertEqual([r['expected'] for r in result if r['name']=='1w'],[1])
        self.assertIsNone(calendar.schedule(self.db,end+5*MINUTE))

    def test_unfinished_week_reopens_after_prolonged_downtime(self):
        self.window(MONDAY)
        self.assertNotIn('1w',self.audit(now=MONDAY+DAY))
        now = MONDAY+33*DAY+5*MINUTE
        calendar.schedule(self.db,now)
        result = calendar.schedule(self.db,now)
        self.assertEqual([r['expected'] for r in result if r['name']=='1w'],[1])

    def test_old_range_resume_without_full_scan_or_forged_observations(self):
        self.window(MONDAY,MONDAY+2*DAY)
        self.window(MONDAY+200*DAY,MONDAY+201*DAY)
        now = MONDAY+301*DAY+5*MINUTE
        with self.db:
            self.db.execute('INSERT INTO coverage_days VALUES(?,?,?)', (event_day(MONDAY),now,'[]'))
        calendar.schedule(self.db,now)
        calendar.schedule(self.db,now)
        self.db.close()
        self.open_db()
        for _ in range(34):
            calendar.schedule(self.db,now)
        days = dict(self.db.execute('SELECT day,payload FROM coverage_days'))
        self.assertEqual(len(days),33)  # Three historical observed days + recent 30, not 301.
        for d in (0,1,200):
            rows = json.loads(days[event_day(MONDAY+d*DAY)])
            self.assertIn('12h',[r['name'] for r in rows])
        self.assertNotIn(event_day(MONDAY+199*DAY),days)
        self.assertIsNone(calendar.schedule(self.db,now))
        self.assertFalse(self.db.in_transaction)

    def test_backlog_makes_progress_alongside_manual_and_recent_work(self):
        self.window(MONDAY)
        now = MONDAY+80*DAY+6*MINUTE
        requested = event_day(MONDAY+8*DAY)
        for _ in range(3):
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO coverage_requests VALUES(?)',(requested,))
            calendar.schedule(self.db,now)
        days = {day for day, in self.db.execute('SELECT day FROM coverage_days')}
        self.assertEqual(days,{requested,event_day(MONDAY+79*DAY),event_day(MONDAY)})

    def test_failed_audit_does_not_advance_backfill_checkpoint(self):
        self.window(MONDAY)
        now = MONDAY+80*DAY+6*MINUTE
        with self.db:
            self.db.execute('UPDATE calendar_work SET turn=2')
            self.db.execute('''CREATE TRIGGER fail_calendar BEFORE INSERT ON calendar_audits
                BEGIN SELECT RAISE(ABORT,'test'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            calendar.schedule(self.db,now)
        self.assertEqual(self.db.execute('SELECT turn,cursor FROM calendar_work').fetchone(),(2,None))
        self.assertEqual(self.db.execute('SELECT count(*) FROM coverage_days').fetchone()[0],0)
        with self.db:
            self.db.execute('DROP TRIGGER fail_calendar')
        calendar.schedule(self.db,now)
        self.assertEqual(self.db.execute('SELECT day FROM coverage_days').fetchone()[0],event_day(MONDAY))

    def test_reports_weight_by_expected_and_clip_to_closed_utc_days(self):
        self.window(MONDAY,MONDAY+DAY+MINUTE)
        now = MONDAY+4*DAY+2*MINUTE
        with self.db:
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)',(S,'1m',MONDAY,'[]'))
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)',(S,'1m',MONDAY+DAY+MINUTE,'[]'))
        for i in range(2):
            self.audit(MONDAY+i*DAY,now)
        params = dict(period='week',day='2024-02-27',market='futures',symbol=S)
        result = calendar.report(self.db,now,params)
        self.assertEqual((result['start'],result['end'],result['computed'],result['days']),
                         ('2024-02-26','2024-02-29',2,4))
        row, = result['rows']
        expected = sum(DAY//width for width in WIDTH.values())+288*len(storage.DERIVATIVES)
        expected += 1+len(storage.DERIVATIVES)-1  # Partial day: one 1m bar and point samples.
        self.assertEqual((row['expected'],row['count'],row['missing']), (expected,1,expected-1))
        self.assertGreater(row['unknown'],0)
        month = calendar.report(self.db,now,dict(params,period='month'))
        self.assertEqual((month['start'],month['days']),('2024-02-01',29))
        self.assertEqual(month['rows'],result['rows'])
        day = calendar.report(self.db,now,dict(params,period='day',market='spot'))
        self.assertEqual(day['days'],1)
        spot, = day['rows']
        self.assertEqual((spot['unknown'],spot['expected'],spot['count'],spot['missing']), (2,None,None,None))

    def test_legacy_payload_cannot_certify_unknown_sources(self):
        args = dict(day='2024-02-26',period='day')
        now = MONDAY+DAY
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        self.assertEqual(calendar.report(old,now,args)['computed'],0)
        old.execute('CREATE TABLE coverage_days(day TEXT,payload TEXT)')
        old.execute('INSERT INTO coverage_days VALUES(?,?)', (args['day'],json.dumps([
            dict(symbol=S,name='1m',count=5,expected=None,missing=None)])))
        row, = calendar.report(old,now,args)['rows']
        self.assertEqual(row['unknown'],len(calendar.FUTURES)-1)
        self.assertIsNone(row['count'])
        self.assertIsNone(row['expected'])
        self.assertIsNone(row['missing'])

    def test_invalid_report_parameters(self):
        now = MONDAY+DAY
        args = dict(day='2024-02-26',period='day')
        for changes in ({'market':'x'},{'day':'2024-02-27'},{'day':'2024-02-30'},{'symbol':'ABCD'},
                        {'day':'2024-W09-1'},{'day':None},{'day':'2016-11-11'},{'period':'year'},{'invalid':True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                calendar.report(self.db,now,dict(args,**changes))
