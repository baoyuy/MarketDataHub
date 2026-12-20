import json
import io
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import backup
import collector
import compaction
import ingress
import storage


def batch(*ids):
    stamp = storage.now_ms()
    return json.dumps([dict(kind='aggTrade', symbol='BTCUSDT', data=dict(
        a=n, T=stamp, E=stamp, p='100000', q='2', m=False)) for n in ids]).encode()+b'\n'


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)
        self.pulse = ingress.Pulse()
        self.spool = ingress.Spool(self.db, self.pulse)
        self.addCleanup(self.spool.close)

    def ids(self):
        return [int(k) for k, in self.db.execute('SELECT event_key FROM raw_events ORDER BY id')]

    def test_locked_database_can_stage_later_batches_and_replay_after_restart(self):
        self.db.execute('PRAGMA busy_timeout=1')
        with closing(storage.database(self.path)) as writer, self.assertLogs(level='WARNING'):
            writer.execute('BEGIN IMMEDIATE')
            for line in (batch(1, 2), batch(3)):
                self.spool.deliver(line, collector.consume_batch, threading.Event(), storage.now_ms())
            self.assertEqual(self.spool.pending, 3)
            self.assertEqual(self.ids(), [])
            self.assertTrue(self.pulse.snapshot(storage.now_ms()+20000, True)['blocked'])
        self.spool.close()
        with closing(ingress.Spool(self.db, self.pulse)) as replay:
            replay.flush(collector.consume_batch)
            self.assertEqual(self.ids(), [1, 2, 3])
            self.assertEqual((replay.pending, replay.size), (0, 0))

    def test_commit_before_queue_cleanup_never_duplicates_drained_batch(self):
        self.spool.stage(batch(4), storage.now_ms())
        self.spool.queue.execute("CREATE TRIGGER interrupt BEFORE DELETE ON inbox BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.spool.flush(collector.consume_batch)
        self.assertEqual(self.ids(), [4])
        with self.db:
            self.db.execute('DELETE FROM raw_events')
        self.spool.queue.execute('DROP TRIGGER interrupt')
        self.spool.flush(collector.consume_batch)
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.spool.pending, 0)

    def test_empty_heartbeat_writer_lock_does_not_disconnect_or_skip_next_watch_edit(self):
        self.db.execute('PRAGMA busy_timeout=1')
        process = Mock(stdin=io.BytesIO())
        with closing(storage.database(self.path)) as writer:
            def lines():
                writer.execute('BEGIN IMMEDIATE')
                yield b'[]\n'
                writer.rollback()
                yield batch(7)
            with patch.object(ingress,'batches',return_value=lines()), self.assertLogs(level='WARNING'), \
                    patch.object(collector.time,'monotonic',side_effect=[1,3]):
                collector._follow(self.db,process,('BTCUSDT',),self.spool)
        self.assertEqual(self.ids(),[7])
        self.assertEqual(json.loads(process.stdin.getvalue()),list(storage.DEFAULT_WATCH))
        process.terminate.assert_not_called()

    def test_rollback_cannot_ack_a_partly_processed_batch(self):
        self.spool.stage(batch(5, 6), storage.now_ms())
        self.db.execute("CREATE TRIGGER fail BEFORE INSERT ON alert_tape BEGIN SELECT RAISE(ROLLBACK,'fail'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.spool.flush(collector.consume_batch)
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.spool.pending, 2)
        self.assertIsNone(self.db.execute('SELECT value FROM settings WHERE key=?',(ingress.ACK,)).fetchone())
        self.db.execute('DROP TRIGGER fail')
        self.spool.flush(collector.consume_batch)
        self.assertEqual(self.ids(), [5, 6])

    def test_snapshot_must_wait_for_a_durable_unacknowledged_batch(self):
        self.spool.stage(batch(7), storage.now_ms())
        with patch('backup.time.sleep'), self.assertRaisesRegex(ValueError, '缓冲'):
            backup._pin_ingress(self.root, self.db, None)
        self.spool.flush(collector.consume_batch)
        backup._pin_ingress(self.root, self.db, None)
        self.db.rollback()
        with self.db:
            self.db.execute('UPDATE queue_totals SET rows=0')
        with self.assertRaisesRegex(ValueError, '计数'):
            compaction.verify(self.root)

    def test_stuck_pipe_is_restarted_but_empty_batches_are_real_heartbeats(self):
        release = threading.Event()
        def lines():
            yield b'[]\n'
            release.wait(2)
        process = Mock(stdout=lines())
        process.terminate.side_effect = release.set
        with patch.object(ingress, 'IDLE', .1), self.assertLogs(level='ERROR'):
            for line in ingress.batches(process, self.pulse, threading.Event()):
                self.spool.deliver(line, collector.consume_batch, threading.Event(), storage.now_ms())
        self.assertEqual(self.pulse.data['restarts'], 1)
        self.assertEqual(self.pulse.data['received'], 0)
        self.assertIsNotNone(self.pulse.data['read'])
        self.assertFalse(self.pulse.snapshot(storage.now_ms(), False)['stalled'])

    def test_shutdown_drains_remaining_lines_into_restartable_buffer(self):
        proc = Mock(stdout=io.BytesIO(batch(8)+batch(9)), stdin=None)
        event = threading.Event()
        event.set()
        with patch.object(collector, 'STOP', event):
            collector.stop_stream(self.db, proc, self.spool)
        self.assertEqual(self.spool.pending, 2)
        self.spool.flush(collector.consume_batch)
        self.assertEqual(self.ids(), [8, 9])
