import importlib.util
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import archive_metrics as metrics


DAY = metrics.DAY
START = 1_797_724_800_000  # 2026-12-20 00:00 UTC
GIB = 1024**3


class ArchiveMetricsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        # v1.0.0 schema. Neither seeding nor reading the aggregates needs Parquet files.
        self.db.execute('''CREATE TABLE archive_parts(
            path TEXT PRIMARY KEY, day TEXT, market TEXT, kind TEXT, first_id INTEGER,
            last_id INTEGER, rows INTEGER, bytes INTEGER, checksum TEXT, created_ms INTEGER
        ) WITHOUT ROWID''')
        mock = patch.object(metrics.shutil, 'disk_usage', return_value=SimpleNamespace(total=100*GIB, free=50*GIB))
        self.disk = mock.start()
        self.addCleanup(mock.stop)

    def add(self, path, rows=3, size=101, created=START, day='2026-12-20', market='futures', kind='aggTrade'):
        self.db.execute('INSERT OR IGNORE INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (path, day, market, kind, 1, rows, rows, size, 'digest', created))

    def details(self, now=START+DAY//2):
        return metrics.details(self.db, 'data', now)

    def test_old_index_import_and_rollback_writes_without_repeated_scans(self):
        self.add('old')
        self.assertEqual(metrics.totals(self.db), (1, 3, 101, START))
        self.assertEqual(self.details()['days'], [])
        metrics.initialize(self.db)
        with self.db:
            self.add('old')  # duplicate ignored by an old collector
            self.add('later', created=START+1)
            self.add('spot', market='spot')
        metrics.initialize(self.db)

        def deny_scans(action, name, *_):
            return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and
                    name in ('archive_parts', 'archive_profiles') else sqlite3.SQLITE_OK)

        self.db.set_authorizer(deny_scans)
        self.db.execute('PRAGMA query_only=ON')
        self.assertEqual(metrics.totals(self.db), (3, 9, 303, START+1))
        stats = self.details()
        self.assertEqual(stats['days'], [dict(day='2026-12-20', rows=9, bytes=303, parts=3)])
        self.assertEqual(stats['kinds'], [dict(market='futures', kind='aggTrade', rows=6, bytes=202),
                                         dict(market='spot', kind='aggTrade', rows=3, bytes=101)])
        self.assertEqual(stats['profiledRows'], 0)
        self.assertEqual(stats['dailyBytes'], 606)

    def test_initialization_is_atomic_and_retriable(self):
        self.add('legacy')
        self.db.commit()
        self.db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TRIGGER
                               else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            metrics.initialize(self.db)
        self.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        self.assertEqual(self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                         [('archive_parts',)])
        metrics.initialize(self.db)
        self.assertEqual(metrics.totals(self.db), (1, 3, 101, START))

    def test_replacement_uses_active_files_only_and_rollback_restores_all_counters(self):
        metrics.initialize(self.db)
        with self.db:
            for path in ('a', 'b'):
                self.add(path, created=START if path == 'a' else START+DAY//4)
                profile = ({'BTCUSDT': 2, 'ETHUSDT': 1}, 2, 0)
                self.assertTrue(metrics.record(self.db, path, profile))
                self.assertFalse(metrics.record(self.db, path, profile))
        before = self.details()
        self.assertEqual(before['profiledRows'], 6)
        self.assertEqual(sum(item['bytes'] for item in before['symbols']), 202)

        def replace():
            self.db.execute('DELETE FROM archive_parts')
            self.add('merged', rows=6, size=121, created=START+DAY//4)
            metrics.record(self.db, 'merged', ({'BTCUSDT': 4, 'ETHUSDT': 2}, 4, 1))

        replace()
        self.db.rollback()
        self.assertEqual(self.details(), before)
        with self.db:
            replace()
        self.assertFalse(metrics.record(self.db, 'a', profile))
        self.assertEqual(metrics.totals(self.db), (1, 6, 121, START+DAY//4))
        stats = self.details()
        self.assertEqual(stats['symbols'], [dict(symbol='BTCUSDT', rows=4, bytes=80),
                                            dict(symbol='ETHUSDT', rows=2, bytes=41)])
        self.assertEqual((stats['profiledRows'], stats['keyedRows'], stats['duplicateRows']), (6, 4, 1))
        self.assertEqual(stats['dailyBytes'], 242)  # preserves original monitoring start

    def test_missing_profiles_page_by_path_and_invalid_record_does_not_claim_coverage(self):
        metrics.initialize(self.db)
        with self.db:
            for path in 'abcd':
                self.add(path)
            metrics.record(self.db, 'b', ({'BTCUSDT': 3}, 0, 0))
            self.assertFalse(metrics.record(self.db, 'c', None))
            with self.assertRaises(ValueError):
                metrics.record(self.db, 'd', ({'BTCUSDT': 1}, 1, 0))
        self.assertEqual(metrics.unprofiled(self.db, 2), ['a', 'c'])
        self.assertEqual(metrics.unprofiled(self.db, 2, after='c'), ['d'])
        self.assertEqual(self.details()['profiledRows'], 3)

    def test_estimate_excludes_old_backfills_and_warns_on_low_capacity(self):
        metrics.initialize(self.db)
        self.add('live', size=5*GIB)
        self.add('backfill', size=50*GIB, day='2025-01-01')
        self.assertIsNone(self.details(START+60_000)['dailyBytes'])
        stats = self.details()
        self.assertEqual((stats['dailyBytes'], stats['remainingDays']), (10*GIB, 5.0))
        self.assertIn('7 天', stats['warning'])
        self.assertIsNone(self.details(START+7*DAY)['remainingDays'])
        self.disk.return_value.free = GIB//2
        self.assertIn('磁盘', self.details()['warning'])
        self.disk.side_effect = OSError('disk unavailable')
        stats = self.details()
        self.assertIsNone(stats['freeBytes'])
        self.assertIsNone(stats['remainingDays'])
        self.assertIn('无法读取', stats['warning'])

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
    def test_only_matching_non_null_event_identities_are_duplicates(self):
        import pyarrow as pa
        table = pa.table(dict(source=['ws']*8+['rest'], market=['spot']*7+['futures', 'spot'],
                              symbol=['BTC']*5+['ETH']+['BTC']*3, kind=['tick']*6+['book', 'tick', 'tick'],
                              event_key=['a', 'a', 'a', None, None, 'a', 'a', 'a', 'a']))
        chunked = pa.concat_tables([table.slice(0, 1), table.slice(1)])
        self.assertEqual(metrics.profile(chunked), ({'BTC': 8, 'ETH': 1}, 7, 2))
        self.assertEqual(metrics.profile(table.slice(3, 2)), ({'BTC': 2}, 0, 0))
