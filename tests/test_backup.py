import importlib.util
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import archive
import archive_metrics
import backup
import compaction
import ingress
import maintenance
import storage


NOW = 1_800_000_000_000
ARROW = importlib.util.find_spec('pyarrow') is not None


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.live = self.base/'live'
        self.snapshot = self.base/'snapshot'
        self.restored = self.base/'restored'
        self.db = storage.database(self.live/backup.DB, initialize=True)
        self.addCleanup(self.db.close)
        for module in (compaction, backup):
            small_disk = patch.object(module, 'RESERVE', 0)
            small_disk.start()
            self.addCleanup(small_disk.stop)

    def enqueue(self, time):
        with self.db:
            storage.queue_event(self.db, 'websocket', 'futures', 'BTCUSDT', 'aggTrade', NOW, time,
                                {'price': '1.00', 'time': time}, time)

    def test_live_snapshot_includes_committed_wal_and_ledger_without_private_files(self):
        self.enqueue(1)
        with self.db:
            storage.add_watch(self.db, 'ADAUSDT', NOW)
        folder = self.live/'klines/BTCUSDT'
        included = ['predictions/001800000000000.json', 'reports/001800000000000.1h.json',
                    'reports/summary-v1-30.json', 'periods/daily-2026-01-01.json',
                    'summary.json', 'plans/001800000000000.json', '20260101T140102123000Z.json']
        for name in included:
            storage.atomic_json(folder/name, {'file': name})
        excluded = ['.env', '.mdh-admin/account/password', 'klines/BTCUSDT/secret.json',
                    'klines/BTCUSDT/predictions/password.json', 'verification.json', 'archive/stray.parquet']
        for name in excluded:
            storage.atomic_json(self.live/name, {})
        meta = backup.create(self.live, self.snapshot)
        self.enqueue(2)
        self.assertEqual(backup.verify(self.snapshot), meta)
        self.assertEqual(backup.restore(self.snapshot, self.restored), meta)
        with closing(storage.database(self.restored/backup.DB, initialize=True)) as db:
            self.assertIn('ADAUSDT', storage.watchlist(db, NOW))
            self.assertEqual(db.execute('SELECT received FROM raw_events').fetchall(), [(1,)])
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        for name in included:
            saved = self.restored/'klines/BTCUSDT'/name
            self.assertEqual(json.loads(saved.read_bytes()), {'file': name})
            self.assertFalse(saved.samefile(folder/name))
        for name in excluded:
            self.assertFalse((self.restored/name).exists())
            self.assertFalse((self.snapshot/name).exists())
        self.assertFalse((self.restored/backup.MANIFEST).exists())
        with self.assertRaises(ValueError):
            backup.restore(self.snapshot, self.restored)

    def test_no_clobber_recursion_symlinks_insufficient_space_or_cancel(self):
        self.snapshot.mkdir()
        link = self.base/'alias'
        link.symlink_to(self.snapshot, target_is_directory=True)
        for path in [self.live/'copy', self.snapshot, self.live, link/'copy']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                backup.create(self.live, path)
        with patch.object(backup, 'RESERVE', 10**20), self.assertRaises(OSError):
            backup.create(self.live, self.restored)
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            backup.create(self.live, self.restored, cancelled)
        (self.live/'klines').symlink_to(self.snapshot, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            backup.create(self.live, self.restored)
        self.assertFalse(self.restored.exists())
        self.assertEqual(list(self.base.glob('.mdh-snapshot-*')), [])

    def test_concurrent_ledger_replacement_rejects_snapshot(self):
        file = self.live/'klines/BTCUSDT/summary.json'
        storage.atomic_json(file, {'version': 1})
        original = backup._database_snapshot

        def replacing(*args):
            storage.atomic_json(file, {'version': 2})
            original(*args)

        with patch.object(backup, '_database_snapshot', replacing), self.assertRaisesRegex(ValueError, '台账已变更'):
            backup.create(self.live, self.snapshot)
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(json.loads(file.read_bytes()), {'version': 2})

    def test_writes_after_pinned_snapshot_are_excluded_even_during_copy(self):
        self.enqueue(1)
        file = self.live/'klines/BTCUSDT/summary.json'
        storage.atomic_json(file, {'version': 1})
        original = backup._ledger_stamp

        def replace_after_cutoff(root, target=None, stop=None):
            stamp = original(root, target, stop)
            if not target:
                self.enqueue(2)
                storage.atomic_json(file, {'version': 2})
            return stamp

        with patch.object(backup, '_ledger_stamp', replace_after_cutoff):
            meta = backup.create(self.live, self.snapshot)
        self.assertEqual(meta['counts']['pendingRows'], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 2)
        self.assertEqual(json.loads((self.snapshot/'klines/BTCUSDT/summary.json').read_bytes()), {'version': 1})

    def test_cutoff_is_the_accepted_ingress_attempt_not_the_copy_or_completion(self):
        self.snapshot.mkdir()
        cutoff = NOW+100
        finished = cutoff+2*storage.DAY+1
        copy = backup._copy_parts

        def drain(_):
            spool.flush(lambda db, line, stamp: storage.queue_event(
                db, 'websocket', 'futures', 'BTCUSDT', 'aggTrade', NOW, stamp, {}, 1))
            clock.return_value = cutoff

        def slow_copy(*args):
            self.enqueue(2)
            clock.return_value = finished
            return copy(*args)

        with closing(ingress.Spool(self.db, ingress.Pulse())) as spool, \
                patch.object(backup, 'now_ms', return_value=NOW) as clock, \
                patch.object(backup.time, 'sleep', side_effect=drain), \
                patch.object(backup, '_copy_parts', side_effect=slow_copy):
            spool.stage(b'[{}]', NOW)
            state = backup.daily(self.live, self.snapshot)
        self.assertEqual(state['lastSuccess'], finished)
        self.assertEqual(state['cutoff'], cutoff)
        meta = backup.verify(self.snapshot/storage.event_day(NOW))
        self.assertEqual((meta['started'], meta['cutoff'], meta['counts']['pendingRows']), (NOW, cutoff, 1))
        self.assertEqual(storage.archive_status(self.db)['pendingRows'], 2)
        self.assertEqual(backup.list_snapshots(self.snapshot)[0]['cutoff'], cutoff)
        summary = maintenance.backup_summary(self.db, self.live, finished)
        self.assertEqual(summary['state'], 'error')
        self.assertIn('48 小时', summary['guidance'])
        self.assertEqual(summary['unprotectedMs'], finished-cutoff)

    def test_manual_recheck_and_drill_do_not_move_recovery_point_or_mask_failure(self):
        self.snapshot.mkdir()
        stop = threading.Event()

        def run(action, offset, **fields):
            now = NOW+offset
            maintenance.inventory(self.db, self.live, self.snapshot, now)
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                maintenance.change(self.db, dict(action=action, **fields), now)
            with patch.object(backup, 'now_ms', return_value=now), patch.object(maintenance, 'now_ms', return_value=now):
                self.assertTrue(maintenance.execute_one(self.db, self.live, self.snapshot, stop))
            return maintenance.status(self.db, self.live, now)['backup']['recovery']

        old = run('full', 0)['recoverySnapshot']
        created = run('incremental', 1000)
        self.assertEqual(created['cutoff'], NOW+1000)
        self.assertNotEqual(created['recoverySnapshot'], old)
        self.assertIsNone(created['lastVerified'])
        self.assertIsNone(created['lastDrill'])
        self.assertEqual(run('verify', 2000, snapshot=old)['lastVerified'], NOW+2000)
        checked = run('drill', 3000, snapshot=old)
        self.assertEqual(checked['lastVerified'], NOW+2000)
        self.assertEqual(checked['lastDrill'], NOW+3000)
        self.assertEqual(checked['drillSnapshot'], old)
        self.assertEqual(checked['unprotectedMs'], 2000)
        with self.assertLogs(level='ERROR'), patch.object(backup, 'execute', side_effect=OSError('private-path')):
            failed = run('drill', 4000, snapshot=old)
        self.assertEqual(failed['lastDrill'], NOW+3000)
        self.assertEqual(failed['lastSuccess'], NOW+1000)
        self.assertIn('恢复演练未完成', failed['guidance'])
        self.assertNotIn('private-path', str(failed))

    def test_legacy_backup_has_unknown_cutoff_and_invalid_metadata_is_rejected(self):
        self.snapshot.mkdir()
        name = storage.event_day(NOW)
        with patch.object(backup, 'now_ms', return_value=NOW):
            state = backup.daily(self.live, self.snapshot)
        path = self.snapshot/name
        meta = backup.verify(path)
        for value in (True, NOW-1, 'unknown', None, 253402300800000):
            storage.atomic_json(path/backup.MANIFEST, dict(meta, cutoff=value))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '截止时间'):
                backup.verify(path)
            self.assertEqual(backup.list_snapshots(self.snapshot), [])
        del meta['cutoff'], state['cutoff']
        storage.atomic_json(path/backup.MANIFEST, meta)
        storage.atomic_json(self.live/backup.STATUS, state)
        self.assertEqual(backup.restore(path, self.restored), meta)
        self.assertNotIn('cutoff', backup.list_snapshots(self.snapshot)[0])
        saved = maintenance.backup_summary(self.db, self.live, NOW+1000)
        self.assertIsNone(saved['cutoff'])
        self.assertIsNone(saved['unprotectedMs'])
        self.assertIn('暂无可证明', saved['guidance'])

    def test_corrupt_snapshot_or_ledger_cannot_be_restored(self):
        name = 'klines/BTCUSDT/summary.json'
        storage.atomic_json(self.live/name, {'a': 1})
        backup.create(self.live, self.snapshot)
        for item in (name, backup.INDEX, backup.DB, backup.MANIFEST):
            file = self.snapshot/item
            contents = file.read_bytes()
            file.write_bytes(contents+b'\0')
            with self.subTest(item=item), self.assertRaises(ValueError):
                backup.restore(self.snapshot, self.restored)
            self.assertFalse(self.restored.exists())
            file.write_bytes(contents)
        renamed = (self.snapshot/name).rename(self.snapshot/'other')
        (self.snapshot/name).symlink_to(renamed)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            backup.verify(self.snapshot)

    def test_scheduled_run_disabled_by_default_then_once_per_utc_day(self):
        self.assertEqual(backup.status(self.live)['state'], 'disabled')
        with patch.dict(os.environ, MDH_BACKUP_DIR=''):
            backup.run(threading.Event())
        self.snapshot.mkdir()
        stop = threading.Event()
        with patch.object(backup, 'DATA', self.live), patch.object(backup, 'now_ms', return_value=NOW), \
                patch.dict(os.environ, MDH_BACKUP_DIR=str(self.snapshot)), \
                patch.object(stop, 'wait', side_effect=lambda _: stop.set()), \
                patch.object(backup, 'create', wraps=backup.create) as create:
            backup.run(stop)
            stop.clear()
            backup.run(stop)
            self.assertEqual(create.call_count, 1)
        with patch.object(backup, 'now_ms', return_value=NOW+storage.DAY):
            self.assertEqual(backup.status(self.live)['state'], 'verified')
        with patch.object(backup, 'now_ms', return_value=NOW+3*storage.DAY):
            self.assertEqual(backup.status(self.live)['state'], 'error')
        self.assertEqual(backup.status(self.live)['lastSuccess'], NOW)
        self.assertIsNotNone(backup.verify(self.snapshot/storage.event_day(NOW)))
        with self.assertRaises(ValueError):
            backup.daily(self.live, self.live)
        self.assertEqual(backup.status(self.live)['state'], 'error')
        self.assertEqual(backup.status(self.live)['lastSuccess'], NOW)

    def test_bad_write_intent_does_not_publish(self):
        self.enqueue(1)
        with self.db:
            self.db.execute('INSERT INTO archive_write VALUES(1,1,5,5)')
        with self.assertRaisesRegex(ValueError, '队列'):
            backup.create(self.live, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_archive_keeps_writing_while_snapshot_holds_merge_lock(self):
        self.enqueue(1)
        archive.archive_once(self.db, self.live)
        self.enqueue(2)
        original = backup._copy_parts

        def writing(root, *args):
            with self.assertRaises(BlockingIOError):
                compaction.compact_once(self.db, self.live)
            self.assertEqual(archive.archive_once(self.db, self.live), 1)
            self.enqueue(3)
            original(root, *args)

        with patch.object(backup, '_copy_parts', writing):
            meta = backup.create(self.live, self.snapshot)
        self.assertEqual(meta['counts']['archivedRows'], 1)
        self.assertEqual(meta['counts']['pendingRows'], 1)
        self.assertEqual(compaction.verify(self.live)['archivedRows'], 2)
        self.assertEqual(len(list(self.snapshot.rglob('*.parquet'))), 1)
        part = next(self.snapshot.rglob('*.parquet'))
        part.write_bytes(b'bad file')
        with self.assertRaises(ValueError):
            backup.restore(self.snapshot, self.restored)
        self.assertEqual(compaction.verify(self.live)['archivedRows'], 2)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_uncommitted_archive_replays_from_queue_without_unindexed_outputs(self):
        self.enqueue(1)
        with patch.object(archive_metrics, 'record', side_effect=OSError), self.assertRaises(OSError):
            archive.archive_once(self.db, self.live)
        self.assertTrue(list(self.live.rglob('*.parquet')))
        backup.create(self.live, self.snapshot)
        backup.restore(self.snapshot, self.restored)
        self.assertFalse(list(self.restored.rglob('*.parquet')))
        self.assertEqual(archive.drain(self.restored), 1)
        self.assertEqual(compaction.verify(self.restored)['archivedRows'], 1)
        self.assertEqual(compaction.verify(self.live)['pendingRows'], 1)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_merge_recovery_before_and_after_index_switch(self):
        for n in (1, 2):
            self.enqueue(n)
            archive.archive_once(self.db, self.live)
        for method, parts in [('_switch', 2), ('_cleanup', 1)]:
            with patch.object(compaction, method, side_effect=OSError), \
                    patch.object(compaction, 'now_ms', return_value=storage.now_ms()+compaction.HOUR), \
                    self.assertRaises(OSError):
                compaction.compact_once(self.db, self.live)
            snapshot, restored = self.base/('backup'+method), self.base/('data'+method)
            self.assertEqual(backup.create(self.live, snapshot)['counts']['parts'], parts)
            backup.restore(snapshot, restored)
            self.assertEqual(len(list(restored.rglob('*.parquet'))), parts)
            with closing(storage.database(restored/backup.DB, initialize=True)) as db:
                self.assertTrue(compaction.compact_once(db, restored))
                self.assertIsNone(db.execute('SELECT * FROM archive_merge').fetchone())
            self.assertEqual(compaction.verify(restored)['archivedRows'], 2)
            self.assertEqual(len(list(restored.rglob('*.parquet'))), 1)
