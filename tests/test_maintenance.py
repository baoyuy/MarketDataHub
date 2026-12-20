import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import backup
import maintenance as ops
import storage
import web


T = storage.DAY*20_000


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.live, self.disk = base/'live', base/'backups'
        self.disk.mkdir()
        self.db = storage.database(self.live/backup.DB, initialize=True)
        self.addCleanup(self.db.close)
        self.stop = threading.Event()

    def inventory(self):
        ops.inventory(self.db,self.live,self.disk,T)

    def submit(self, action, **fields):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            ops.change(self.db, dict(action=action, **fields), T)

    def status(self, now=T):
        return ops.status(self.db,self.live,now)

    def work(self):
        return ops.execute_one(self.db,self.live,self.disk,self.stop)

    def test_rolling_upgrade_and_stale_inventory_fail_closed(self):
        self.assertFalse(ops.status(None,self.live,T)['backup']['configured'])
        with self.assertRaises(ValueError):
            self.submit('full')
        ops.inventory(self.db,self.live,self.live,T)
        self.assertFalse(self.status()['backup']['configured'])
        self.inventory()
        self.assertTrue(self.status()['backup']['configured'])
        self.assertFalse(self.status(T+91000)['backup']['configured'])
        for action, fields in [('full',{'path':'/backups'}),('restore',{}),('schedule',{'mode':'auto'}),
                               ('drill',{'snapshot':'../live'}),('verify',{'snapshot':'2025-03-01'})]:
            with self.assertRaises(ValueError):
                self.submit(action,**fields)
        self.assertFalse(self.status()['backup']['jobs'])

    @patch.object(backup,'RESERVE',0)  # tests run on a 32 MiB tmpfs; deployment keeps its 1 GiB reserve
    def test_real_manual_backup_and_isolated_drill_do_not_replay_old_actions(self):
        self.inventory()
        self.submit('schedule',mode='manual')
        self.submit('full')
        with self.assertRaises(ValueError):
            self.submit('incremental')
        self.assertIn('activeJob',ops.backup_summary(self.db,self.live))
        self.assertTrue(self.work())
        self.assertFalse(self.work())
        self.inventory()
        name = self.status()['backup']['snapshots'][0]['name']
        self.assertEqual(self.status()['backup']['jobs'][0]['state'],'done')
        saved = web.overview(self.live,include_coverage=True)['integrity']['backup']
        self.assertTrue(saved['manual'])
        self.assertIsNone(saved['scheduledDay'])
        for action in ('verify','drill'):
            self.submit(action,snapshot=name)
            self.work()
            self.assertEqual(self.status()['backup']['jobs'][0]['state'],'done')
        self.assertEqual([f.name for f in self.disk.iterdir()],[name])
        self.assertEqual(ops.backup_summary(self.db,self.live)['lastSuccess'],saved['lastSuccess'])
        target = self.live.parent/'copy'
        backup.restore(self.disk/name,target)
        restored = storage.database(target/backup.DB,initialize=True)
        self.addCleanup(restored.close)
        ops.recover(restored,storage.now_ms())
        info = ops.status(restored,target,storage.now_ms())['backup']
        self.assertEqual(info['mode'],'manual')
        self.assertFalse(info['configured'])
        self.assertEqual(info['jobs'][0]['state'],'error')
        self.assertFalse(ops.execute_one(restored,target,self.disk,self.stop))

    def test_retry_on_writer_lock_does_not_run_the_backup_twice(self):
        self.inventory()
        self.submit('incremental')
        self.db.execute('PRAGMA busy_timeout=1')
        other = storage.database(self.live/backup.DB)
        self.addCleanup(other.close)

        def execute(*args):
            self.assertFalse(self.db.in_transaction)
            other.execute('BEGIN IMMEDIATE')
            return dict(name='2026-12-01',rows=3)

        with patch.object(backup,'execute',side_effect=execute) as run, self.assertLogs(level='ERROR'), \
                patch.object(self.stop,'wait',side_effect=lambda _: other.rollback()) as wait:
            self.work()
        run.assert_called_once()
        wait.assert_called_once()
        self.assertEqual(self.status()['backup']['jobs'][0]['state'],'done')
        self.submit('full')
        ops.recover(self.db,T)
        self.assertFalse(self.work())

    def test_job_error_is_redacted_and_history_bounded(self):
        self.inventory()
        self.submit('full')
        with self.assertLogs(level='ERROR'), patch.object(backup,'execute',side_effect=OSError('private-path')):
            self.work()
        self.assertNotIn('private-path',json.dumps(self.status()))
        self.assertEqual(self.status()['backup']['jobs'][0]['state'],'error')
        with self.db:
            for n in range(550):
                ops.log(self.db,'测试','info',T+n,str(n))
        self.assertEqual(self.db.execute('SELECT count(*) FROM ops_log').fetchone(),(500,))
        self.assertEqual(len(self.status()['logs']),200)
        self.assertEqual(self.status()['logs'][0]['message'],'549')

    def test_flow_staleness_and_service_transitions(self):
        with self.db:
            storage.put(self.db,'','archive',T-45000,dict(error='confidential'))
            storage.put(self.db,'','collector',T,dict(failed=['confidential']))
            for n in range(100):
                storage.queue_event(self.db,'rest','spot','BTCUSDT','bookTicker',T+n,T,{})
        ops.sample(self.db,self.live,T)
        ops.sample(self.db,self.live,T+1000)
        self.assertEqual(len(self.status()['logs']),2)
        self.assertNotIn('confidential',json.dumps(self.status()))
        with self.db:
            self.db.execute('DELETE FROM raw_events WHERE id<=60')
            self.db.execute('UPDATE archive_totals SET rows=rows+80')
            storage.put(self.db,'','archive',T+11000,dict(lastBatchRows=80))
            storage.put(self.db,'','collector',T+11000,dict(failed=[]))
        ops.sample(self.db,self.live,T+11000)
        result = self.status(T+11000)
        self.assertEqual(result['flow'],dict(pending=40,inRate=2,outRate=8,drainSeconds=7))
        self.assertEqual(len(result['logs']),4)
        self.assertIsNone(self.status(T+91000)['flow']['outRate'])
        self.assertGreater(result['files']['db'],0)
        empty = sqlite3.connect(':memory:')
        self.addCleanup(empty.close)
        self.assertFalse(ops.status(empty,self.live,T)['logs'])
