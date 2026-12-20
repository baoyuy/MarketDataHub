import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
import backup
import cold_storage as cold
import compaction
import storage


NOW = 20_001*storage.DAY - 1
ARROW = importlib.util.find_spec('pyarrow') is not None


class ColdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.live, self.cold, self.restore = self.base/'live', self.base/'cold', self.base/'new'
        self.cold.mkdir()
        self.db = storage.database(self.live/backup.DB, initialize=True)
        self.addCleanup(self.db.close)
        for patcher in (patch.object(backup, 'RESERVE', 0), patch.object(compaction, 'RESERVE', 0),
                        patch.object(cold, 'now_ms', return_value=NOW)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, *ages):
        with self.db:
            for age in ages:
                storage.queue_event(self.db, 'ws', 'spot', 'BTCUSDT', 'aggTrade', NOW-age*storage.DAY,
                                    NOW, {'age': age})
        with patch.object(archive, 'now_ms', return_value=NOW-compaction.HOUR):
            archive.archive_once(self.db, self.live)
        return list(compaction._catalog(self.db, ''))

    def object(self, part):
        return self.cold/cold._key(self.live, part)

    def test_status_is_read_only_compatible_and_never_exposes_backend_values(self):
        empty = sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        idle = cold.status(None)
        self.assertEqual(idle, cold.status(empty))
        self.assertEqual(idle, cold.status(self.db))
        self.assertEqual(cold.sync(self.live, self.cold), dict(idle, target='local', state='done', updated=NOW))
        with self.db:
            self.db.execute('UPDATE settings SET value=? WHERE key=?',
                            (storage.encode(dict(idle, target='s3', state='running', updated=1, private='key')), cold.STATUS))
        self.db.execute('PRAGMA query_only=ON')
        self.assertEqual(cold.status(self.db), dict(idle, target='s3', state='error', updated=1))

    def test_invalid_ranges_links_overlaps_and_lock_contention(self):
        nested, alias = self.live/'cold', self.base/'alias'
        nested.mkdir()
        alias.symlink_to(self.cold, target_is_directory=True)
        for location in [nested, self.base, self.live, alias, 'relative', 'http://example.invalid']:
            with self.subTest(location=location), self.assertRaises(ValueError):
                cold.sync(self.live, location)
        for options in [dict(start='2024-02-30'), dict(end='20241001'), dict(limit=0), dict(limit=1025),
                        dict(start='2024-01-02', end='2024-01-01')]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                cold.sync(self.live, self.cold, **options)
        with cold._exclusive(self.live), self.assertRaises(BlockingIOError):
            cold.sync(self.live, self.cold)
        with backup._exclusive(self.cold), self.assertRaises(BlockingIOError):
            cold.sync(self.live, self.cold)
        self.assertEqual(list(self.cold.iterdir()), [])

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_utc_event_day_batches_checkpoints_and_reuse(self):
        old, boundary, warm, hot = self.write(0, 89, 90, 91)
        (self.live/'archive/foreign.parquet').write_bytes(b'unregistered')
        first = cold.sync(self.live, self.cold, limit=1)
        self.assertEqual(first, dict(state='partial', copied=1, reused=0, bytes=old.size, updated=NOW, target='local'))
        self.assertEqual(first, cold.status(self.db))
        self.assertFalse(self.object(old).samefile(old.file(self.live)))
        self.assertEqual(self.object(old).read_bytes(), old.checked_bytes(self.live))
        self.assertEqual(list(self.cold.rglob('*.parquet')), [self.object(old)])
        # Another destination and an explicit date interval don't reset the first checkpoint.
        other = self.base/'other'
        other.mkdir()
        self.assertEqual(cold.sync(self.live, other)['copied'], 2)
        self.assertEqual(cold.sync(self.live, self.cold, start=hot.day, end=hot.day)['copied'], 1)
        with patch.object(cold, 'now_ms', return_value=NOW+1):
            resumed = cold.sync(self.live, self.cold, limit=1)
            self.assertEqual(resumed, dict(first, updated=NOW+1, bytes=boundary.size))
            self.assertTrue(self.object(boundary).is_file())
            self.assertFalse(self.object(warm).exists())
            last = cold.sync(self.live, self.cold, limit=1)
            self.assertEqual(last, dict(resumed, state='done', bytes=warm.size))
            again = cold.sync(self.live, self.cold)
            self.assertEqual((again['copied'], again['reused']), (0, 3))
        self.assertEqual(compaction.verify(self.live)['parts'], 4)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_readback_failure_does_not_advance_or_overwrite_either_copy(self):
        a, b = self.write(91, 90)
        original = cold._Local.transfer

        def failed(store, key, *args):
            copied, data = original(store, key, *args)
            if b.checksum in key:
                return copied, b'x'*len(data)
            return copied, data

        with patch.object(cold._Local, 'transfer', failed), self.assertRaisesRegex(ValueError, '回读'):
            cold.sync(self.live, self.cold)
        self.assertEqual(cold.status(self.db)['state'], 'error')
        self.assertEqual(cold.status(self.db)['copied'], 1)
        self.assertEqual(cold.sync(self.live, self.cold)['reused'], 1)
        self.object(a).write_bytes(b'x'*a.size)
        with self.assertRaisesRegex(ValueError, '回读'):
            cold.sync(self.live, self.cold)
        with self.assertRaisesRegex(ValueError, '回读'):
            cold.restore(self.live, self.cold, a.path, self.restore)
        self.assertFalse(self.restore.exists())
        self.assertEqual(self.object(a).read_bytes(), b'x'*a.size)
        self.assertEqual(compaction.verify(self.live)['archivedRows'], 2)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_restore_missing_registered_part_to_isolated_directory_only(self):
        part, = self.write(90)
        cold.sync(self.live, self.cold)
        part.file(self.live).unlink()
        for path in (self.cold/'new', self.live/'new', self.live, self.cold):
            with self.assertRaises(ValueError):
                cold.restore(self.live, self.cold, part.path, path)
        with self.assertRaisesRegex(ValueError, '清单'):
            cold.restore(self.live, self.cold, '../foreign.parquet', self.restore)
        with patch.object(compaction.Part, 'read', side_effect=ValueError), self.assertRaises(ValueError):
            cold.restore(self.live, self.cold, part.path, self.restore)
        self.assertFalse(self.restore.exists())
        result = cold.restore(self.live, self.cold, part.path, self.restore)
        self.assertEqual(result, dict(bytes=part.size, rows=1, checksum=part.checksum))
        self.assertEqual(part.read(self.restore).num_rows, 1)
        self.assertFalse(part.file(self.restore).samefile(self.object(part)))
        self.assertFalse(part.file(self.live).exists())
        with self.assertRaises(ValueError):
            cold.restore(self.live, self.cold, part.path, self.restore)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_reject_source_or_target_damage_links_and_insufficient_space(self):
        part, = self.write(90)
        source = part.file(self.live)
        dest = self.object(part)
        with patch.object(backup, 'RESERVE', 10**20), self.assertRaises(OSError):
            cold.sync(self.live, self.cold)
        self.assertFalse(dest.exists())
        dest.symlink_to(source)
        with self.assertRaisesRegex(ValueError, '符号链接'):
            cold.sync(self.live, self.cold)
        dest.unlink()
        os.link(source, dest)
        with self.assertRaisesRegex(ValueError, '共用'):
            cold.sync(self.live, self.cold)
        dest.unlink()
        source.write_bytes(b'0'*part.size)
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            cold.sync(self.live, self.cold)
        self.assertFalse(dest.exists())

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_merge_lock_only_protects_local_reads_new_part_is_copied_next_sweep(self):
        self.write(90)
        a, b = self.write(90)
        original = cold._Local.transfer

        def during_upload(store, *args):
            self.assertTrue(compaction.compact_once(self.db, self.live))
            return original(store, *args)

        with patch.object(cold._Local, 'transfer', during_upload), patch.object(compaction, 'now_ms', return_value=NOW):
            first = cold.sync(self.live, self.cold, limit=1)
        self.assertEqual(first['copied'], 1)
        self.assertTrue(self.object(a).exists())
        self.assertFalse(self.object(b).exists())
        self.assertEqual(cold.sync(self.live, self.cold)['copied'], 1)
        merged, = compaction._catalog(self.db, '')
        self.assertEqual(self.object(merged).read_bytes(), merged.checked_bytes(self.live))
        self.assertEqual(compaction.verify(self.live)['archivedRows'], 2)

    @unittest.skipUnless(ARROW, 'pyarrow is installed in the container and CI')
    def test_s3_uses_https_no_embedded_credentials_and_checks_nonempty_remote_objects(self):
        from pyarrow import fs

        part, = self.write(90)
        prefix = 'mdh-private/fixture'
        key = f'{prefix}/{cold._key(self.live, part)}'
        remote = fs.SubTreeFileSystem(str(self.cold), fs.LocalFileSystem())
        remote.create_dir(str(Path(key).parent))
        url = 's3://'+prefix
        with patch.dict(os.environ, {}, clear=True), patch.object(fs, 'S3FileSystem', return_value=remote) as backend:
            for invalid in ('s3://u:p@bucket/key', 's3://bucket/key?option=1', 's3://bucket/../key', 's3://bucket/%00'):
                with self.assertRaises(ValueError):
                    cold.sync(self.live, invalid)
            with patch.dict(os.environ, MDH_S3_ENDPOINT='http://example.invalid'), self.assertRaises(ValueError):
                cold.sync(self.live, url)
            backend.assert_not_called()
            with patch.dict(os.environ, MDH_S3_ENDPOINT='https://example.invalid:9000'):
                result = cold.sync(self.live, url)
                backend.assert_called_once_with(scheme='https', endpoint_override='example.invalid:9000',
                                                background_writes=False)
                self.assertEqual((result['target'], result['copied']), ('s3', 1))
                self.assertEqual(cold.sync(self.live, url)['reused'], 1)
                self.assertEqual(cold.restore(self.live, url, part.path, self.restore)['rows'], 1)
                (self.cold/key).write_bytes(b'0'*part.size)
                with self.assertRaisesRegex(ValueError, '回读'):
                    cold.sync(self.live, url)
                self.assertEqual((self.cold/key).read_bytes(), b'0'*part.size)
                settings = str(list(self.db.execute('SELECT * FROM settings')))
                self.assertNotIn('example.invalid', settings)
                self.assertNotIn('mdh-private', settings)
