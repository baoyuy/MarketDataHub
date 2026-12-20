import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
import archive_metrics
import compaction
import history
import storage


DAY = storage.DAY
NOW = 20_001*DAY-1  # last millisecond of a UTC event day
MIB = 1024**2


class TierTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(lambda: self.db.close())

    def test_boundary_rollover_uses_counters_and_event_day_not_receipt(self):
        with self.db:
            for i, age in enumerate((0, 6, 7, 7, 89, 90, 150)):
                self.db.execute('INSERT INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)',
                                (str(i), storage.event_day(NOW-age*DAY), 'spot', 'aggTrade', 1, 2, 2, 30, 'x', NOW))
        self.db.execute('PRAGMA query_only=ON')
        self.db.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ
                               and name in ('archive_parts', 'archive_profiles') else sqlite3.SQLITE_OK)
        before = archive_metrics.tiers(self.db, NOW)
        self.assertEqual([(r['name'], r['level'], r['parts'], r['rows'], r['bytes']) for r in before],
                         [('热层', 6, 2, 4, 60), ('温层', 9, 3, 6, 90), ('冷层', 12, 2, 4, 60)])
        self.assertEqual([r['parts'] for r in archive_metrics.tiers(self.db, NOW+1)], [1, 3, 3])
        empty = sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        self.assertEqual(archive_metrics.tiers(empty, NOW), archive_metrics.tiers(None, NOW))
        self.assertEqual([r['parts'] for r in archive_metrics.tiers(empty, NOW)], [0, 0, 0])

    def test_limits_by_tier_fit_replay_and_still_respect_row_limit(self):
        self.assertLess(compaction.MAX_BYTES, history.READ_BUDGET)
        for age, count in ((6, 2), (7, 3), (89, 3), (90, 4)):
            day = storage.event_day(NOW-age*DAY)
            parts = [compaction.Part(str(i), day, 'spot', 'aggTrade', i, i, 1, 4*MIB, 'x', NOW)
                     for i in range(1, 6)]
            with self.subTest(age=age), patch.object(compaction, '_catalog', return_value=parts):
                selected = compaction.candidates(self.db, '', NOW)
                self.assertEqual(selected, parts[:count])
                self.assertLess(sum(p.size for p in selected), history.READ_BUDGET)
                with patch.object(compaction, 'MAX_ROWS', 2):
                    self.assertEqual(compaction.candidates(self.db, '', NOW), parts[:2])

    def write(self, *ages):
        with self.db:
            for age in ages:
                storage.queue_event(self.db, 'ws', 'spot', 'BTCUSDT', 'aggTrade', NOW-age*DAY-compaction.HOUR,
                                    NOW-compaction.HOUR, {'age': age})
        with patch.object(archive, 'now_ms', return_value=NOW-compaction.HOUR):
            archive.archive_once(self.db, self.root)

    def compact(self, now=NOW):
        with patch.object(compaction, 'now_ms', return_value=now), patch.object(compaction, 'RESERVE', 0):
            return compaction.compact_once(self.db, self.root)

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
    def test_zstd_levels_on_merge_only_and_no_singleton_rewrite(self):
        self.write(0, 7, 90, 30)
        self.write(0, 7, 90)
        before = list(compaction._catalog(self.db, ''))
        only = next(p for p in before if p.day == storage.event_day(NOW-30*DAY))
        with patch.object(compaction, 'MAX_DECODED', 1):
            self.assertFalse(self.compact())
        self.assertEqual(before, list(compaction._catalog(self.db, '')))
        with patch.object(archive, 'publish', wraps=archive.publish) as publish:
            for _ in range(3):
                self.assertTrue(self.compact())
            self.assertFalse(self.compact(NOW+100*DAY))
            self.assertEqual([call.kwargs['level'] for call in publish.call_args_list], [12, 9, 6])
        self.assertEqual(compaction.indexed(self.db, only.path), only)
        self.assertEqual(compaction.verify(self.root)['archivedRows'], 7)
        self.assertEqual([r['parts'] for r in archive_metrics.tiers(self.db, NOW)], [1, 2, 1])

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
    def test_oversize_result_never_switched_and_does_not_pin_later_partitions(self):
        self.write(90, 0)
        self.write(90, 0)
        before = list(compaction._catalog(self.db, ''))
        sweep = compaction.Sweep()
        with patch.object(compaction, 'now_ms', return_value=NOW), patch.object(compaction, 'RESERVE', 0):
            with patch.object(compaction, 'MAX_BYTES', 1), self.assertRaisesRegex(ValueError, '大小限制'):
                compaction.compact_once(self.db, self.root, sweep)
            self.assertEqual(list(compaction._catalog(self.db, '')), before)
            self.assertIsNone(self.db.execute('SELECT * FROM archive_merge').fetchone())
            self.assertTrue(compaction.compact_once(self.db, self.root, sweep))
        self.assertEqual([r['parts'] for r in archive_metrics.tiers(self.db, NOW)], [1, 0, 2])
        self.assertEqual(compaction.verify(self.root)['archivedRows'], 4)

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
    def test_interrupted_hot_merge_reuses_verified_file_after_cold_rollover(self):
        self.write(6)
        self.write(6)
        with patch.object(compaction, '_switch', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.compact()
        a, b = compaction._catalog(self.db, '')
        target = archive.part_path(a.group, a.first, b.last)
        published = (self.root/target).read_bytes()
        self.db.close()
        self.db = storage.database(self.path, initialize=True)
        with patch('pyarrow.parquet.write_table', side_effect=AssertionError('rewrote prior output')):
            self.assertTrue(self.compact(NOW+84*DAY))
        merged, = compaction._catalog(self.db, '')
        self.assertEqual(merged.checked_bytes(self.root), published)
        self.assertEqual(merged.read(self.root)['id'].to_pylist(), [1, 2])
        self.assertIsNone(self.db.execute('SELECT * FROM archive_merge').fetchone())
