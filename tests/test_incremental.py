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
import backup
import compaction
import ingress
import storage


NOW = 1_800_000_000_000
ARROW = importlib.util.find_spec('pyarrow') is not None


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.live, self.disk = self.base/'live', self.base/'disk'
        self.disk.mkdir()
        self.db = storage.database(self.live/backup.DB, initialize=True)
        self.addCleanup(self.db.close)
        for module in (backup, compaction):
            limit = patch.object(module, 'RESERVE', 0)
            limit.start()
            self.addCleanup(limit.stop)

    def create(self, offset=0, mode='incremental'):
        with patch.object(backup, 'now_ms', return_value=NOW+offset):
            return backup.execute(self.live, self.disk, mode)

    def append(self, event):
        with self.db:
            storage.queue_event(self.db, 'websocket', 'spot', 'BTCUSDT', 'aggTrade',
                                NOW, NOW, {'id': event}, event)

    def test_inventory_legacy_full_drill_and_manual_name_collision(self):
        self.append(1)
        name = storage.event_day(NOW)
        with patch.object(backup, 'now_ms', return_value=NOW):
            backup.daily(self.live, self.disk)
        meta = backup.verify(self.disk/name)
        for field in ('mode', 'reusedBytes', 'reusedParts', 'copiedBytes'):
            meta.pop(field)
        storage.atomic_json(self.disk/name/backup.MANIFEST, meta)
        self.assertEqual(backup.verify(self.disk/name), meta)
        self.assertEqual(backup.list_snapshots(self.disk), [dict(
            name=name, started=NOW, mode='full', rows=0, bytes=0, reusedBytes=0, copiedBytes=0, reusedParts=0)])
        item = self.create(1)
        self.assertEqual(item['name'], f'{name}-{NOW+1}')
        self.assertEqual(item['mode'], 'incremental')
        self.assertEqual(backup.list_snapshots(self.disk)[0], item)
        with self.assertRaises(ValueError):
            self.create(1, 'full')
        self.append(2)
        for job in ('verify', 'drill'):
            self.assertEqual(backup.execute(self.live, self.disk, job, item['name']), item)
        self.assertFalse(list(self.disk.glob('.mdh-drill-*')))
        self.assertEqual(storage.archive_status(self.db)['pendingRows'], 2)
        self.assertEqual(backup.verify(self.disk/item['name'])['counts']['pendingRows'], 1)

    def test_untrusted_paths_symlinks_cancel_and_simultaneous_tasks(self):
        item = self.create()
        name = item['name']
        for action, day in [('restore', name), ('verify', '../'+name), ('verify', 0),
                            ('full', name), ('incremental', ''), ('drill', '2026-12-01')]:
            with self.subTest(action=action, day=day), self.assertRaises(ValueError):
                backup.execute(self.live, self.disk, action, day)
        nested = self.live/'unsafe'
        nested.mkdir()
        link = self.base/'alias'
        link.symlink_to(self.disk, target_is_directory=True)
        for directory in [self.live, nested, self.base, link, '']:
            with self.subTest(directory=directory), self.assertRaises(ValueError):
                backup.execute(self.live, directory, 'incremental')
        (self.disk/'2025-12-12').symlink_to(self.disk/name, target_is_directory=True)
        self.assertEqual(backup.list_snapshots(self.disk), [item])
        with self.assertRaises(ValueError):
            backup.execute(self.live, self.disk, 'drill', '2025-12-12')
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            backup.execute(self.live, self.disk, 'incremental', stop=stop)
        with backup._exclusive(self.disk):
            for op in ('full', 'incremental', 'drill'):
                with self.assertRaises(BlockingIOError):
                    backup.execute(self.live, self.disk, op, name if op == 'drill' else None)
            with self.assertRaises(BlockingIOError):
                backup.daily(self.live, self.disk, incremental=True)
        self.assertEqual(backup.list_snapshots(self.disk), [item])

    def test_cannot_publish_incremental_if_receive_buffer_uncommitted(self):
        self.create()
        with closing(ingress.Spool(self.db, ingress.Pulse())) as spool:
            spool.stage(b'[{"kind":"_link"}]', NOW)
            with patch('backup.time.sleep'), self.assertRaisesRegex(ValueError, '缓冲'):
                self.create(1)
        self.assertEqual(len(backup.list_snapshots(self.disk)), 1)
        self.assertFalse(list(self.disk.glob('.mdh-snapshot-*')))

    def run_ticks(self, modes, after_tick=None):
        stop = threading.Event()
        values = iter(modes)
        ticks = 0

        def wake(interval):
            nonlocal ticks
            self.assertEqual(interval, 5)
            ticks += 1
            if after_tick:
                after_tick(ticks)
            if ticks == len(modes):
                stop.set()

        with patch.object(backup, 'DATA', self.live), patch.dict(os.environ, MDH_BACKUP_DIR=str(self.disk)), \
                patch.object(stop, 'wait', side_effect=wake):
            backup.run(stop, mode_provider=lambda: next(values))
        self.assertIsNone(next(values, None))

    def test_scheduler_uses_provider_manual_then_incremental_once(self):
        checks = []

        def inspect(_):
            checks.append((len(backup.list_snapshots(self.disk)), backup.status(self.live)['state']))

        with patch.object(backup, 'now_ms', return_value=NOW):
            self.run_ticks(('manual', 'incremental', 'full', 'manual', 'full'), inspect)
        self.assertEqual(checks, [(0, 'disabled'), (1, 'verified'), (1, 'verified'),
                                  (1, 'disabled'), (1, 'verified')])
        self.assertEqual(backup.status(self.live)['lastSuccess'], NOW)
        self.assertEqual(backup.status(self.live)['mode'], 'incremental')
        self.assertEqual(backup.list_snapshots(self.disk)[0]['name'], storage.event_day(NOW))

    def test_scheduler_crossing_utc_midnight_does_not_skip_next_day(self):
        midnight = (NOW//storage.DAY+1)*storage.DAY
        days = [storage.event_day(midnight-1), storage.event_day(midnight)]
        original = backup.create
        states = []

        def finish_after_midnight(*args, **kwargs):
            meta = original(*args, **kwargs)
            clock.return_value = midnight
            return meta

        with patch.object(backup, 'now_ms', return_value=midnight-1) as clock, \
                patch.object(backup, 'create', side_effect=finish_after_midnight) as create:
            self.run_ticks(['full']*3, lambda _: states.append(backup.status(self.live)))
            self.run_ticks(['full']*2)  # Restart on the second day.
        self.assertEqual(create.call_count, 2)
        self.assertEqual([s['scheduledDay'] for s in states], [*days, days[1]])
        self.assertEqual(states[0]['lastSuccess'], midnight)
        self.assertEqual(sorted(p.name for p in self.disk.iterdir()), days)

    def test_legacy_last_success_avoids_duplicate_and_idle_disk_reads(self):
        state = backup.status(self.live)
        state.pop('scheduledDay')
        state.update(state='verified', lastSuccess=NOW, updated=NOW)
        storage.atomic_json(self.live/backup.STATUS, state)
        with patch.object(backup, 'now_ms', return_value=NOW), \
                patch.object(backup, 'status', wraps=backup.status) as status:
            self.run_ticks(['incremental']*5)
        self.assertEqual(status.call_count, 1)
        self.assertFalse(list(self.disk.iterdir()))

    def test_provider_keeps_polling_during_one_hour_retry_delay(self):
        with patch.object(backup, 'now_ms', return_value=NOW), \
                patch.object(backup.time, 'monotonic', return_value=0) as clock, \
                patch.object(backup, 'daily', side_effect=OSError) as daily, \
                patch.object(backup.logging, 'exception') as log:
            def advance(tick):
                clock.return_value = (5, 3599, 3600, 3605, 3610)[tick-1]

            self.run_ticks(['full']*5, advance)
        self.assertEqual(daily.call_count, 2)
        self.assertEqual(log.call_count, 2)

    def interrupt_daily(self):
        original = backup.write_atomic

        def interrupt(path, text, **kwargs):
            if path == self.live/backup.STATUS and json.loads(text)['state'] == 'verified':
                raise OSError('interrupted after publishing')
            original(path, text, **kwargs)

        with patch.object(backup, 'write_atomic', side_effect=interrupt), \
                self.assertRaisesRegex(OSError, 'interrupted after publishing'):
            backup.daily(self.live, self.disk, incremental=True)
        self.assertEqual(backup.status(self.live)['state'], 'working')
        return self.disk/storage.event_day(NOW)

    @patch.object(backup, 'now_ms', return_value=NOW)
    def test_recover_published_daily_only_after_full_verification(self, clock):
        self.append(1)
        path = self.interrupt_daily()
        self.append(2)
        clock.return_value += 1
        with patch.object(backup, 'verify', wraps=backup.verify) as verify, \
                patch.object(backup, 'create') as create:
            self.run_ticks(['full']*3)
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[0], path)
        create.assert_not_called()
        state = backup.status(self.live)
        self.assertEqual(state['state'], 'verified')
        self.assertEqual(state['mode'], 'incremental')
        self.assertEqual(state['scheduledDay'], path.name)
        self.assertEqual(state['pendingRows'], 1)
        self.assertNotIn('pendingRun', state)
        with self.assertRaises(FileExistsError):
            backup.daily(self.live, self.disk)

    @patch.object(backup, 'now_ms', return_value=NOW)
    def test_recovery_rejects_corrupt_stale_and_unrelated_snapshots_without_overwrite(self, _clock):
        path = self.interrupt_daily()
        meta = backup.verify(path)
        storage.atomic_json(path/backup.MANIFEST, dict(meta, started=NOW-storage.DAY))
        with self.assertRaises(FileExistsError):
            backup.daily(self.live, self.disk)
        storage.atomic_json(path/backup.MANIFEST, meta)
        (path/backup.INDEX).write_bytes(b'broken')
        with self.assertRaises(ValueError):
            backup.daily(self.live, self.disk)
        self.assertEqual((path/backup.INDEX).read_bytes(), b'broken')
        path.rename(self.disk/'damaged')
        unrelated = backup.create(self.live, path)
        with self.assertRaises(FileExistsError):
            backup.daily(self.live, self.disk)
        self.assertEqual(backup.verify(path), unrelated)
        self.assertIsNone(backup.status(self.live)['lastSuccess'])

    @unittest.skipUnless(ARROW, 'PyArrow runs in the image')
    def test_parquet_reuse_is_backup_only_handles_compaction_and_restore(self):
        self.append(1)
        archive.archive_once(self.db, self.live)
        first = self.create(mode='full')
        self.append(2)
        archive.archive_once(self.db, self.live)
        self.append(3)
        with patch.object(backup, '_space', wraps=backup._space) as space:
            second = self.create(1)
        self.assertEqual(second['reusedParts'], 1)
        self.assertEqual(second['reusedBytes'], first['bytes'])
        self.assertEqual(second['copiedBytes'], second['bytes']-first['bytes'])
        self.assertEqual(space.call_args.args[1], second['copiedBytes'])
        one, two = self.disk/first['name'], self.disk/second['name']
        path = next(one.rglob('*.parquet')).relative_to(one)
        self.assertTrue((one/path).samefile(two/path))
        self.assertFalse((one/path).samefile(self.live/path))
        self.assertFalse((one/backup.DB).samefile(two/backup.DB))
        compaction._merge(self.db, self.live, list(compaction._catalog(self.db, '')), False)
        third = self.create(2)
        self.assertEqual(third['reusedBytes'], 0)
        self.assertEqual(third['copiedBytes'], third['bytes'])
        for snap, expected in ((one, 1), (two, 2), (self.disk/third['name'], 2)):
            target = self.base/('restore-'+snap.name)
            backup.restore(snap, target)
            self.assertEqual(compaction.verify(target)['archivedRows'], expected)
            for part in target.rglob('*.parquet'):
                self.assertFalse(part.samefile(snap/part.relative_to(target)))
        self.assertEqual(archive.drain(self.base/('restore-'+two.name)), 1)
        self.assertEqual(backup.execute(self.live, self.disk, 'drill', second['name']), second)

    @unittest.skipUnless(ARROW, 'PyArrow runs in the image')
    def test_bad_or_live_linked_source_cannot_be_reused(self):
        self.append(1)
        archive.archive_once(self.db, self.live)
        initial = self.create()
        old = self.disk/initial['name']
        backup_file = next(old.rglob('*.parquet'))
        source = self.live/backup_file.relative_to(old)
        backup_file.write_bytes(b'broken')
        with self.assertRaises(ValueError):
            self.create(1)
        self.assertEqual(compaction.verify(self.live)['archivedRows'], 1)
        backup_file.rename(self.base/'broken')
        os.link(source, backup_file)
        with self.assertRaisesRegex(ValueError, '共用文件'):
            self.create(2)
        full = self.create(3, 'full')
        self.assertFalse(next((self.disk/full['name']).rglob('*.parquet')).samefile(source))
        source.write_bytes(b'corrupted on live volume')
        with self.assertRaisesRegex(ValueError, '原盘校验'):
            self.create(4)
        self.assertEqual(backup.verify(self.disk/full['name'])['counts']['archivedRows'], 1)
        self.assertFalse(list(self.disk.glob('.mdh-snapshot-*')))
