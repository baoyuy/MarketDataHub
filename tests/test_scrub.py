import importlib.util
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
import backup
import compaction
import maintenance
import operations
import scrub
import storage


NOW = 1_800_000_000_000
ARROW = importlib.util.find_spec('pyarrow') is not None


class ScrubTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.live = self.base/'live'
        self.db = storage.database(self.live/backup.DB, initialize=True)
        self.addCleanup(self.db.close)
        for module in (backup, compaction):
            small = patch.object(module, 'RESERVE', 0)
            small.start()
            self.addCleanup(small.stop)

    def submit(self, now=NOW):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            return maintenance.change(self.db, {'action':'scrub'}, now)

    def add(self, n, real=False):
        with self.db:
            if not real:
                group = (storage.event_day(NOW), 'futures', 'aggTrade')
                path = archive.part_path(group,n,n)
                self.db.execute('INSERT INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)',
                                (path,*group,n,n,1,100,'d'*64,NOW))
                return path
            storage.queue_event(self.db,'websocket','futures','BTCUSDT','aggTrade',NOW,NOW,{'n':n},n)
        archive.archive_once(self.db,self.live)
        return self.db.execute('SELECT path FROM archive_parts ORDER BY path DESC LIMIT 1').fetchone()[0]

    def test_read_only_legacy_and_request_without_a_backup_mount(self):
        empty = sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        empty.execute('PRAGMA query_only=ON')
        self.assertEqual(scrub.status(None),scrub.status(empty))
        self.assertFalse(scrub.has_faults(empty))
        self.assertEqual(self.submit(),{'ok':True})
        self.assertTrue(maintenance.status(self.db,self.live,NOW)['scrub']['requested'])
        with self.assertRaises(ValueError):
            self.submit()
        with self.assertRaises(ValueError):
            maintenance.change(self.db,{'action':'scrub','path':'archive'},NOW)
        self.assertFalse(scrub.step(self.db,self.live,NOW))
        self.assertEqual(scrub.status(self.db)['state'],'done')
        self.add(1)
        scrub.step(self.db,self.live,NOW+storage.DAY-1)
        self.assertEqual(scrub.status(self.db)['checked'],0)
        scrub.step(self.db,self.live,NOW+storage.DAY)
        self.assertEqual(scrub.status(self.db)['failed'],1)

    def test_pause_restart_cancellation_catalog_horizon_and_fault_retirement(self):
        paths = [self.add(n+1) for n in range(scrub.PAGE+1)]
        self.submit()
        with patch.object(scrub,'BACKLOG',0):
            scrub.step(self.db,self.live,NOW)
        self.assertEqual(scrub.status(self.db)['state'],'waiting')
        with self.assertRaises(ValueError):
            self.submit()
        stop = threading.Event()
        stop.set()
        scrub.step(self.db,self.live,NOW+1,stop)
        self.assertEqual(scrub.status(self.db)['checked'],0)
        self.assertTrue(scrub.step(self.db,self.live,NOW+2))
        self.assertEqual(scrub.status(self.db)['checked'],scrub.PAGE)
        self.add(200)
        other = storage.database(self.live/backup.DB,initialize=True)
        self.addCleanup(other.close)
        self.assertFalse(scrub.step(other,self.live,NOW+3))
        result = scrub.status(self.db)
        self.assertEqual(result['open'],len(paths))
        self.assertEqual(result['state'],'error')
        self.assertEqual(result['issues'][0]['path'],paths[-1])
        self.assertEqual(result['issues'][0]['reason'],'文件缺失')
        self.assertIn('巡检',''.join(operations.summary(self.db,self.live,NOW+3,{})['warnings']))
        self.submit(NOW+4)
        scrub.step(other,self.live,NOW+5)
        self.assertEqual(scrub.status(self.db)['open'],len(paths))
        with other:
            other.execute('DELETE FROM archive_parts WHERE path=?',(paths[0],))
        self.assertEqual(scrub.status(self.db)['open'],len(paths)-1)
        self.assertEqual(other.execute('SELECT count(*) FROM archive_faults WHERE resolved IS NOT NULL').fetchone(),(1,))

    def test_invalid_manifest_size_cannot_stall_later_files(self):
        first, large, last = [self.add(n) for n in range(1,4)]
        with self.db:
            self.db.execute('UPDATE archive_parts SET bytes=?,checksum=? WHERE path=?',('broken',b'bad',first))
            self.db.execute('UPDATE archive_parts SET bytes=? WHERE path=?',(scrub.MAX_PART+1,large))
        self.assertFalse(scrub.step(self.db,self.live,NOW))
        result = scrub.status(self.db)
        self.assertEqual((result['state'],result['checked'],result['failed']),('error',3,3))
        issues = {item['path']: item for item in result['issues']}
        self.assertEqual(issues[first]['reason'],'索引大小无效')
        self.assertFalse(issues[first]['checksum'])
        self.assertIn('离线核验',issues[large]['reason'])
        self.assertEqual(issues[last]['reason'],'文件缺失')

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_parquet_error_is_local_to_one_file_and_does_not_leak_details(self):
        import pyarrow as pa
        self.add(1,True)
        self.add(2,True)
        with patch.object(compaction.Part,'validate',side_effect=[pa.ArrowException('private'),None]):
            scrub.step(self.db,self.live,NOW)
        report = scrub.status(self.db)
        self.assertEqual((report['checked'],report['failed']),(2,1))
        self.assertNotIn('private',storage.encode(report))

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_real_corruption_isolated_recovery_no_live_writes_and_later_recheck(self):
        paths = [self.add(n,True) for n in range(3)]
        snapshot, target = self.base/'snapshot', self.base/'rescue'
        backup.create(self.live,snapshot)
        bad, missing = [self.live/path for path in paths[:2]]
        original = bad.read_bytes()
        bad.write_bytes(b'x'*len(original))
        missing.unlink()
        scrub.step(self.db,self.live,NOW)
        result = scrub.status(self.db)
        self.assertEqual((result['checked'],result['failed'],result['open']),(3,2,2))
        self.assertEqual(result['bytes'],(self.live/paths[2]).stat().st_size)
        self.assertEqual({i['reason'] for i in result['issues']},{'文件缺失','SHA-256 校验不符'})
        issue = next(i for i in result['issues'] if i['path']==paths[0])
        (snapshot/paths[2]).write_bytes(b'unrelated damage')
        with self.assertRaises(ValueError):
            scrub.restore(snapshot,paths[0],target,'a'*64)
        self.assertFalse(target.exists())
        result = scrub.restore(snapshot,paths[0],target,issue['checksum'])
        self.assertEqual(result['rows'],1)
        self.assertFalse((target/paths[0]).samefile(snapshot/paths[0]))
        self.assertEqual((target/paths[0]).read_bytes(),original)
        self.assertEqual(bad.read_bytes(),b'x'*len(original))
        self.assertFalse(missing.exists())
        # Simulate an operator's offline recovery, then explicitly re-run the audit.
        bad.write_bytes(original)
        missing.write_bytes((snapshot/paths[1]).read_bytes())
        self.submit(NOW+5)
        scrub.step(self.db,self.live,NOW+6)
        self.assertFalse(scrub.has_faults(self.db))
        self.assertEqual(scrub.status(self.db)['state'],'done')
        self.assertEqual(self.db.execute('SELECT count(*) FROM archive_faults WHERE resolved=?',(NOW+6,)).fetchone(),(2,))

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_concurrent_compaction_is_not_reported_as_data_loss(self):
        for n in range(2):
            self.add(n,True)
        with self.db:
            self.db.execute('UPDATE archive_parts SET created_ms=0')
        other = storage.database(self.live/backup.DB)
        self.addCleanup(other.close)
        check = scrub._check

        def concurrent(part, root):
            self.assertFalse(self.db.in_transaction)
            if other.execute('SELECT count(*) FROM archive_parts').fetchone()[0] == 2:
                self.assertTrue(compaction.compact_once(other,root))
            return check(part,root)

        with patch.object(scrub,'_check',side_effect=concurrent):
            scrub.step(self.db,self.live,NOW)
        self.assertFalse(scrub.has_faults(self.db))
        self.assertEqual(scrub.status(self.db)['checked'],0)
        self.submit(NOW+1)
        scrub.step(self.db,self.live,NOW+2)
        self.assertEqual(scrub.status(self.db)['checked'],1)

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_recovery_rejects_invalid_paths_catalog_and_file_damage(self):
        path = self.add(1,True)
        snapshot, dest = self.base/'snapshot', self.base/'dest'
        backup.create(self.live,snapshot)
        with patch.object(scrub,'DATA',self.live):
            for where in (self.live/'new',self.live,snapshot/'new'):
                with self.assertRaises(ValueError):
                    scrub.restore(snapshot,path,where)
        for relative in ('../market.sqlite3',backup.DB,'/tmp/x'):
            with self.assertRaises(ValueError):
                scrub.restore(snapshot,relative,dest)
        file = snapshot/path
        saved = file.rename(snapshot/'saved')
        file.symlink_to(saved)
        with self.assertRaises(ValueError):
            scrub.restore(snapshot,path,dest)
        file.unlink()
        file.write_bytes(b'damaged')
        with self.assertRaises(ValueError):
            scrub.restore(snapshot,path,dest)
        (snapshot/backup.DB).write_bytes(b'damaged')
        with self.assertRaisesRegex(ValueError,'数据库'):
            scrub.restore(snapshot,path,dest)
        self.assertFalse(dest.exists())
