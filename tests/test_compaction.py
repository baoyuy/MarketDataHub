import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import archive
import archive_metrics
import compaction
import storage
import web


NOW = 1_797_725_000_000


@unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'pyarrow is installed in the container and CI')
class CompactionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(lambda: self.db.close())
        disk = patch.object(compaction.shutil, 'disk_usage', return_value=SimpleNamespace(free=2**32, total=2**33))
        self.free = disk.start()
        self.addCleanup(disk.stop)
        self.expected = []

    def restart(self):
        self.db.close()
        self.db = storage.database(self.path, initialize=True)

    def enqueue(self, multiple=False):
        with self.db:
            for market, name, time in [('futures', 'aggTrade', NOW), ('spot', 'spot:depth', NOW),
                                       ('futures', 'aggTrade', NOW-storage.DAY), ('futures', 'depth20', NOW)]:
                for key in (str(time), str(time), None):  # ignored INSERT leaves a gap in IDs
                    storage.queue_event(self.db, 'ws', market, 'BTCUSDT', name, time, NOW,
                                        {'n': len(self.expected), 'price': '2.000', 'text': '行情📈'}, key)
                if not multiple:
                    break
        self.expected.extend(self.db.execute('SELECT * FROM raw_events ORDER BY id'))

    def fill(self, count=3, multiple=False):
        with patch.object(archive, 'now_ms', return_value=NOW):
            for _ in range(count):
                self.enqueue(multiple)
                archive.archive_once(self.db, self.root)
        return [p.file(self.root) for p in self.parts()]

    def parts(self):
        return list(compaction._catalog(self.db, ''))

    def compact(self, **kwargs):
        with patch.object(compaction, 'now_ms', return_value=NOW+compaction.HOUR):
            return compaction.compact_once(self.db, self.root, **kwargs)

    def check(self, parts):
        indexed = self.parts()
        self.assertEqual(len(indexed), parts)
        self.assertEqual(set(self.root.rglob('*.parquet')), {p.file(self.root) for p in indexed})
        rows = []
        for part in indexed:
            table = part.read(self.root)
            rows.extend(zip(*(c.to_pylist() for c in table.columns)))
        self.assertEqual(sorted(rows), self.expected)
        status = storage.archive_status(self.db)
        self.assertEqual(status['archivedRows'], len(rows))
        self.assertEqual(status['parts'], parts)
        self.assertEqual(status['sizeBytes'], sum(p.size for p in indexed))
        self.assertEqual(status['pendingRows'], 0)
        self.assertIsNone(self.db.execute('SELECT * FROM archive_merge').fetchone())

    def test_partition_boundaries_late_backfill_and_duplicate_keys_preserved(self):
        self.fill(multiple=True)
        self.assertEqual(len(self.parts()), 12)
        for _ in range(4):
            self.assertTrue(self.compact())
        self.assertFalse(self.compact())
        self.check(4)
        overview = web.overview(self.root, NOW+compaction.HOUR, include_coverage=True)['archive']
        self.assertEqual(overview['newestPartMs'], NOW)
        usage = overview['storage']
        self.assertEqual((usage['profiledRows'], usage['duplicateRows'], usage['keyedRows']), (24, 8, 12))
        self.assertEqual([d['parts'] for d in usage['days']], [3, 1])
        self.assertEqual(usage['symbols'][0]['bytes'], overview['sizeBytes'])
        # The same UTC day can be reopened by a late REST backfill.
        self.fill(1, multiple=True)
        for _ in range(4):
            self.assertTrue(self.compact())
        self.check(4)

    def test_fresh_files_wait_but_batches_and_current_day_are_bounded(self):
        self.fill(5)
        with patch.object(compaction, 'now_ms', return_value=NOW+10):
            self.assertFalse(compaction.compact_once(self.db, self.root))
            with patch.object(compaction, 'MAX_ROWS', 6):
                self.assertTrue(compaction.compact_once(self.db, self.root))
        self.check(3)
        self.assertEqual(max(part.rows for part in self.parts()), 6)
        with patch.object(compaction, 'MAX_DECODED', 1):
            self.assertFalse(self.compact())
        self.check(3)

    def test_bad_source_keeps_index_and_other_partitions_can_progress(self):
        files = self.fill(multiple=True)
        saved = files[0].read_bytes()
        files[0].write_bytes(b'X'+saved[1:])
        sweep = compaction.Sweep()
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.compact(sweep=sweep)
        self.assertEqual(len(self.parts()), 12)
        self.assertTrue(all(p.exists() for p in files))
        self.assertTrue(self.compact(sweep=sweep))
        files[0].write_bytes(saved)
        self.check(10)

    def test_no_space_missing_source_and_symlink_never_retire_files(self):
        files = self.fill()
        self.free.return_value.free = compaction.RESERVE
        with self.assertRaisesRegex(OSError, '空间不足'):
            self.compact()
        self.free.return_value.free = 2**32
        moved = files[0].rename(self.root/'saved')
        with self.assertRaises(FileNotFoundError):
            self.compact()
        files[0].symlink_to(moved)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            self.compact()
        files[0].unlink()
        moved.rename(files[0])
        self.check(3)

    def test_unknown_target_is_never_overwritten_or_claimed_for_cleanup(self):
        files = self.fill(multiple=True)
        parts = self.parts()
        conflict = self.root/archive.part_path(parts[0].group, parts[0].first, parts[2].last)
        conflict.write_bytes(b'unknown content')
        sweep = compaction.Sweep()
        with self.assertRaises(FileExistsError):
            self.compact(sweep=sweep)
        self.assertTrue(all(p.exists() for p in files))
        self.assertIsNone(self.db.execute('SELECT * FROM archive_merge').fetchone())
        self.assertTrue(self.compact(sweep=sweep))
        self.assertEqual(conflict.read_bytes(), b'unknown content')

    def test_offline_verify_does_not_drain_or_compact(self):
        files = self.fill()
        self.enqueue()
        before = storage.archive_status(self.db)
        result = compaction.verify(self.root)
        self.assertEqual(result, {k: before[k] for k in ('parts', 'archivedRows', 'sizeBytes', 'pendingRows')})
        self.assertEqual(storage.archive_status(self.db), before)
        files[-1].write_bytes(b'bad')
        with self.assertRaisesRegex(ValueError, '大小不符'):
            compaction.verify(self.root)
        self.assertTrue(all(path.exists() for path in files))

    def test_background_sweep_publishes_status_and_profiles_legacy_singletons(self):
        self.fill()
        with self.db:
            self.db.execute('DELETE FROM archive_profiles')
        stop = SimpleNamespace(is_set=lambda: False)
        states = []

        def wait(seconds):
            data = web.overview(self.root, include_coverage=True)['archive']
            states.append(data['compaction']['state'])
            if states[-1] == 'idle' or len(states) > 3:
                stop.is_set = lambda: True

        stop.wait = wait
        with patch.object(compaction, 'database', lambda: storage.database(self.path)), \
                patch.object(compaction, 'DATA', self.root), patch.object(compaction, 'now_ms', return_value=NOW+compaction.HOUR), \
                patch.dict(compaction.os.environ, MDH_COMPACTION='1'):
            compaction.run(stop)
        self.assertEqual(states, ['working', 'idle'])
        self.check(1)
        with self.db:
            self.db.execute('DELETE FROM archive_profiles')
        remaining = self.parts()
        self.assertTrue(self.compact())
        self.assertEqual(remaining, self.parts())
        self.assertFalse(self.compact())
        self.assertEqual(archive_metrics.details(self.db, self.root, NOW)['profiledRows'], 6)

    def test_unrelated_same_shape_file_never_replaces_queue_events(self):
        self.enqueue()
        original = self.expected[0]
        group = (original[1], original[3], original[5])
        wrong = [(*row[:-1], '{"altered":1}') for row in self.expected]
        path = self.root/archive._write_part(self.root, group, wrong)[0]
        saved = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '同名归档内容不一致'):
            archive.archive_once(self.db, self.root)
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(self.db.execute('SELECT * FROM raw_events ORDER BY id').fetchall(), self.expected)
        self.assertFalse(self.parts())

    def test_writer_retries_exact_prefix_after_crash_and_new_arrivals(self):
        self.enqueue(multiple=True)
        with patch.object(archive_metrics, 'record', side_effect=OSError), self.assertRaises(OSError):
            archive.archive_once(self.db, self.root)
        published = set(self.root.rglob('*.parquet'))
        self.assertEqual(len(published), 4)
        self.assertFalse(self.parts())
        self.restart()
        with self.db:
            storage.queue_event(self.db, 'ws', 'futures', 'BTCUSDT', 'aggTrade', NOW, NOW, {'more': True})
        self.expected.append(self.db.execute('SELECT * FROM raw_events ORDER BY id DESC LIMIT 1').fetchone())
        self.assertEqual(archive.archive_once(self.db, self.root, limit=1), 8)
        self.assertEqual({p.file(self.root) for p in self.parts()}, published)
        self.assertEqual(archive.archive_once(self.db, self.root), 1)
        self.check(5)

    def test_writer_does_not_replay_consumed_prefix_after_downgrade(self):
        self.fill(1)
        with self.db:
            self.db.execute('INSERT INTO archive_write VALUES(1,1,3,2)')
        self.fill(1)
        self.check(2)

    def test_corrupt_output_with_same_row_count_is_rejected_before_switch(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        files = self.fill()
        writer = pq.write_table

        def wrong(table, *args, **kwargs):
            changed = table.set_column(9, 'payload', pa.array(['{}']*table.num_rows))
            writer(changed, *args, **kwargs)

        with patch.object(pq, 'write_table', side_effect=wrong), self.assertRaisesRegex(ValueError, '回读不一致'):
            self.compact()
        self.assertEqual([p.file(self.root) for p in self.parts()], files)
        self.assertEqual(set(self.root.rglob('*.parquet')), set(files))
        self.restart()
        self.assertTrue(self.compact())
        self.check(1)

    def test_restart_after_publish_reuses_verified_output_even_with_new_events(self):
        files = self.fill()
        with patch.object(compaction, '_switch', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.compact()
        self.assertEqual(len(self.parts()), 3)
        self.assertTrue(all(path.exists() for path in files))
        self.assertEqual(len(list(self.root.rglob('*.parquet'))), 4)
        self.restart()
        self.fill(1)
        self.assertTrue(self.compact())
        self.check(2)
        self.assertTrue(self.compact())
        self.check(1)

    def test_transaction_failure_rolls_back_sources_metrics_and_cleanup(self):
        files = self.fill()
        before = archive_metrics.totals(self.db)
        with patch.object(archive_metrics, 'record', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.compact()
        self.assertEqual(archive_metrics.totals(self.db), before)
        self.assertEqual([p.file(self.root) for p in self.parts()], files)
        self.assertTrue(all(path.exists() for path in files))
        self.assertIsNone(self.db.execute('SELECT target FROM archive_merge').fetchone()[0])
        self.restart()
        self.compact()
        self.check(1)

    def test_restart_after_commit_does_not_clean_if_output_has_changed(self):
        files = self.fill()
        with patch.object(compaction, '_cleanup', side_effect=OSError), self.assertRaises(OSError):
            self.compact()
        self.restart()
        target, = self.parts()
        output = target.file(self.root)
        saved = output.read_bytes()
        self.assertEqual(target.checksum, hashlib.sha256(saved).hexdigest())
        output.write_bytes(b'X'+saved[1:])
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.compact()
        self.assertTrue(all(p.exists() for p in files))
        self.assertEqual(compaction.status(self.db, 'blocked', 'error')['pendingCleanup'], 3)
        output.write_bytes(saved)
        self.restart()
        self.assertTrue(self.compact())
        self.check(1)
        self.assertEqual(compaction.status(self.db, 'idle', '')['mergedParts'], 2)
        self.assertFalse(self.compact())

    def test_restart_mid_cleanup_and_lock_exclusion(self):
        files = self.fill()
        unlink = Path.unlink

        def fail_second(path):
            if path == files[1]:
                raise OSError('interrupted cleanup')
            unlink(path)

        with archive.exclusive(self.root, 'archive-compaction'), self.assertRaises(BlockingIOError):
            self.compact()
        with patch.object(Path, 'unlink', fail_second), self.assertRaisesRegex(OSError, 'interrupted cleanup'):
            self.compact()
        self.assertFalse(files[0].exists())
        self.assertTrue(files[1].exists())
        self.restart()
        self.compact()
        self.check(1)
