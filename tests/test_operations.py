import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import archive
import compaction
import operations
import storage
import web


class OperationsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.now = 20000*storage.DAY+600_000

    def test_audit_observed_span_and_global_alert(self):
        with patch.object(storage, 'now_ms', return_value=self.now-400_000):
            for i in [2, 4, 5]:
                storage.sample(self.db, 'BTCUSDT', 'openInterestHist', self.now-600_000-i*300_000, {})
        self.db.commit()
        operations.sample(self.db, self.now, [])
        operations.daily(self.db, self.now+1000)
        with patch('archive_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=10**12, free=1000)):
            minimal = web.overview(self.root, self.now)['integrity']
            detail = web.overview(self.root, self.now, include_coverage=True)['integrity']
        self.assertEqual(list(minimal), ['warnings'])
        self.assertIn('磁盘', minimal['warnings'][0])
        self.assertEqual(detail['warnings'], minimal['warnings'])
        self.assertEqual(len(detail['days']), 1)
        rows = detail['days'][0]['rows']
        row = next(r for r in rows if r['count'])
        self.assertEqual((row['count'], row['holes']), (3, 1))
        self.assertIsNone(rows[0]['holes'])
        self.assertTrue(any('积压' in text for text in minimal['warnings']))

    def test_just_received_historical_data_is_not_backlog(self):
        storage.queue_event(self.db,'rest','futures','BTCUSDT','1m',self.now-storage.DAY,self.now,{})
        self.db.commit()
        operations.sample(self.db, self.now, [])
        detail = web.overview(self.root, self.now, include_coverage=True)['integrity']
        self.assertEqual(detail['queueAge'], 0)
        self.assertFalse(any('积压' in text for text in detail['warnings']))

    def test_removed_watch_pauses_gap_alarm_without_erasing_history(self):
        self.db.execute("INSERT INTO series_gaps VALUES('BTCUSDT','openInterestHist',0,300000,'pending',0,0,0)")
        storage.remove_watch(self.db, 'BTCUSDT')
        self.db.commit()
        def detail():
            operations.sample(self.db, self.now, [])
            return web.overview(self.root, self.now, include_coverage=True)['integrity']
        before = detail()
        self.assertEqual(before['series']['recent'][0]['state'], 'paused')
        self.assertEqual(before['series']['missing'], 2)
        self.assertFalse(any('统计' in x for x in before['warnings']))
        storage.add_watch(self.db, 'BTCUSDT', self.now)
        self.db.commit()
        self.assertTrue(any('统计' in x for x in detail()['warnings']))

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'PyArrow unavailable')
    def test_intake_uses_commit_date_not_event_date_and_never_counts_rewrites(self):
        with patch.object(archive, 'now_ms', return_value=self.now):
            for i in range(2):
                with self.db:
                    for symbol in ('BTCUSDT','ETHUSDT'):
                        storage.queue_event(self.db,'websocket','futures',symbol,'aggTrade',
                                            self.now-storage.DAY,self.now,{'id': i})
                archive.archive_once(self.db, self.root)
        data = operations.reports(self.db, self.now)['intake']
        self.assertEqual(len(data), 3)
        self.assertEqual({r['day'] for r in data}, {storage.event_day(self.now)})
        self.assertEqual(sum(r['bytes'] for r in data if r['by']=='symbol'),
                         next(r['bytes'] for r in data if r['by']=='kind'))
        with patch.object(compaction, 'RESERVE', 0):
            compaction._merge(self.db, self.root, list(compaction._catalog(self.db,'')), False)
        self.assertEqual(data, operations.reports(self.db, self.now)['intake'])
