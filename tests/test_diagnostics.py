import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import archive_metrics
import diagnostics
import quality
import quality_calendar
import scrub
import storage
import stream_quality
import telemetry


BTC = 'BTCUSDT'
NOW = 20000*storage.DAY+120000
DAY = storage.event_day(NOW-storage.DAY)


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)

    def report(self, symbol=BTC, hours='24'):
        return quality.query(self.db,NOW,dict(view='diagnostics',symbol=symbol,hours=hours))

    def test_no_evidence_not_scored_and_one_supported_dimension_not_a_full_grade(self):
        for symbol, hours in [('XUSDT','24'), (BTC,'12'), ('../','168')]:
            with self.assertRaises(ValueError):
                self.report(symbol,hours)
        self.assertIsNone(self.report()['score'])
        self.assertEqual(self.report()['weight'], 0)
        events = telemetry.Batch()
        for wait in (60,2001):
            events.arrival(BTC,NOW,NOW-wait,NOW)
        events.record(self.db,NOW)
        result = self.report(hours='168')
        self.assertEqual((result['score'],result['weight']), (50,10))
        self.assertEqual(len(result['trend']),168)
        self.assertIsNone(self.report('ETHUSDT')['score'])

    def test_seven_independent_dimensions_and_no_credit_for_inserted_or_duplicate_official_bars(self):
        rows = [dict(symbol=BTC, name=k, expected=10, missing=n) for k,n in [('1m',1),('openInterestHist',3)]]
        self.db.execute('INSERT INTO coverage_days VALUES(?,?,?)',(DAY,NOW,json.dumps(rows)))
        self.db.execute('INSERT INTO calendar_audits VALUES(?,?)',(DAY,NOW))
        self.db.execute('INSERT INTO stream_watch VALUES(?,?,?)',(BTC,NOW-10000,NOW))
        for channel in stream_quality.CHANNELS:
            stream_quality.link(self.db,dict(channel=channel,symbols=[BTC],time=NOW-10000,up=True),NOW)
        for start, end in [(NOW-10000,NOW-2000),(NOW-4000,None)]:
            self.db.execute("INSERT INTO stream_interruptions VALUES(NULL,?,'futures:book',?,?,'')",(BTC,start,end))
        self.db.execute('INSERT INTO scrub_observations VALUES(?,?,10,1)',(NOW//storage.DAY,BTC))
        for diff in (8,2):
            job = self.db.execute('''INSERT INTO official_jobs(symbol,market,day,state,checked,inserted,different)
                VALUES(?,'futures',?,'done',12,2,?)''',(BTC,DAY,diff))
            self.db.execute('INSERT INTO official_provenance VALUES(?,10,2,0,1,10,?)',(job.lastrowid,10-diff))
        batch = telemetry.Batch()
        batch.arrival(BTC,NOW,NOW-1000,NOW)
        batch.transition(BTC,True)
        batch.transition(BTC,False)
        batch.record(self.db,NOW)
        result = self.report()
        self.assertEqual([m['value'] for m in result['measures']],[90,50,75,100,70,80,90])
        self.assertEqual((result['weight'],result['score'],result['days']),(100,77.75,1))
        self.assertEqual((result['origins']['checked'],result['origins']['reports']), (12,1))

    def test_pre_upgrade_or_rollback_audits_do_not_inherit_an_old_score(self):
        insert = '''INSERT INTO official_jobs(symbol,market,day,state,checked,inserted,different)
            VALUES(?,?,?,'done',10,0,0)'''
        job = self.db.execute(insert,(BTC,'futures',DAY))
        self.db.execute('INSERT INTO official_provenance VALUES(?,10,0,0,0,10,10)',(job.lastrowid,))
        self.db.execute(insert,(BTC,'spot',DAY))
        result = self.report()
        self.assertEqual((result['weight'],result['origins']['untracked']),(10,1))
        self.db.execute(insert,(BTC,'futures',DAY))  # previous collector wrote no proof
        for before_upgrade in (False,True):
            if before_upgrade:
                self.db.execute('DROP TABLE official_provenance')
            result = self.report()
            self.assertTrue(result['ready'])
            self.assertIsNone(result['score'])
            self.assertEqual((result['origins']['untracked'],result['origins']['checked']),(2,0))
            self.assertEqual(len(quality.status(self.db,NOW)['jobs']),3)

    def test_link_intervals_require_evidence_for_this_subscription(self):
        stream_quality.reconcile(self.db, [BTC], NOW-30000)
        stream_quality.link(self.db,dict(channel='futures:book',symbols=[BTC],time=NOW-29000,up=True),NOW)
        stream_quality.reconcile(self.db, [BTC], NOW-22000)
        self.assertEqual(self.report()['measures'][2]['count'], 7000)
        stream_quality.reconcile(self.db, [], NOW-21000)
        stream_quality.reconcile(self.db, [BTC], NOW-10000)
        stream_quality.reconcile(self.db, [BTC], NOW)
        self.assertIsNone(self.report()['measures'][2]['value'])
        self.db.execute('DROP TABLE scrub_observations')
        self.assertFalse(self.report()['ready'])

    def test_profiled_scrub_observations_are_not_assigned_to_other_coins(self):
        path = 'absent'
        self.db.execute('INSERT INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (path,DAY,'futures','aggTrade',1,1,1,22,'a'*64,NOW))
        archive_metrics.record(self.db,path,({BTC:1},1,0))
        self.db.commit()
        scrub.step(self.db,self.path.parent,NOW)
        self.assertEqual(self.report()['score'], 0)
        self.assertIsNone(self.report('ETHUSDT')['score'])

    def test_repair_during_calendar_read_queues_a_second_pass(self):
        sql = 'INSERT OR IGNORE INTO coverage_requests VALUES(?)'
        with self.db:
            self.db.execute(sql,(DAY,))
        writer = storage.database(self.path)
        self.addCleanup(writer.close)
        def during(*args):
            with writer:
                writer.execute(sql,(DAY,))
            return {}
        with patch.object(quality_calendar, '_ranges', side_effect=during):
            quality_calendar.audit(self.db,DAY,NOW)
        self.assertEqual(self.db.execute('SELECT day FROM coverage_requests').fetchone(),(DAY,))
        quality_calendar.audit(self.db,DAY,NOW)
        self.assertIsNone(self.db.execute('SELECT day FROM coverage_requests').fetchone())
