"""Durable handoff from the Go pipe to the single market writer.

One FIFO consumer, one durable acknowledgement in the *market* transaction.
Removing a spool row is safe only after that transaction has committed.
"""

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from storage import now_ms


ACK = 'stream_batch_committed'
IDLE = 20
BUFFER = 64 * 1024**2


class Pulse:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = dict(started=now_ms(), read=None, committed=None, received=0, processed=0,
                         waiting=0, waitingSince=None, retries=0, restarts=0, stalled=False, lastRestart=None)

    def update(self, **fields):
        with self.lock:
            self.data.update(fields)

    def increment(self, key, amount=1):
        with self.lock:
            self.data[key] += amount

    def snapshot(self, now, enabled):
        with self.lock:
            state = self.data.copy()
        age = now - (state['read'] or state['started'])
        state['enabled'] = enabled
        state['stalled'] = bool(enabled and (state['stalled'] or age > IDLE*1000))
        state['blocked'] = bool(state['waitingSince'] and now-state['waitingSince'] > 15000)
        return state


class Spool:
    """Independent WAL: a long write transaction in market.sqlite3 cannot block staging."""

    def __init__(self, db, pulse):
        self.market = db
        self.pulse = pulse
        root = Path(db.execute('PRAGMA database_list').fetchone()[2]).parent
        self.queue = sqlite3.connect(root/'stream-spool.sqlite3', timeout=2)
        self.queue.execute('PRAGMA journal_mode=WAL')
        self.queue.execute('PRAGMA synchronous=FULL')
        self.queue.execute('''CREATE TABLE IF NOT EXISTS inbox(
            id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, received INTEGER NOT NULL,
            events INTEGER NOT NULL, batch BLOB NOT NULL)''')
        self.resume = 0
        self.pending, self.size, since = self.queue.execute(
            'SELECT coalesce(sum(events),0),coalesce(sum(length(batch)),0),min(received) FROM inbox').fetchone()
        self.pulse.update(waiting=self.pending, waitingSince=since)

    def close(self):
        self.queue.close()

    def stage(self, line, received, token=None):
        payload = json.loads(line)
        if not payload:
            return
        # Even if the disk call fails transiently, keep the original input and
        # stable receipt time until we have an acknowledgement from the spool.
        count = len(payload)
        with self.queue:
            self.queue.execute('''INSERT INTO inbox(token,received,events,batch) VALUES(?,?,?,?)
                                  ON CONFLICT(token) DO NOTHING''',
                               (token or uuid.uuid4().hex, received, count, line))
        self.pulse.increment('received', count)
        if not self.pending:
            self.pulse.update(waitingSince=received)
        self.pending += count
        self.size += len(line)
        self.pulse.update(waiting=self.pending)

    def flush(self, apply):
        while self.pending:
            key, token, stamp, count, line = self.queue.execute(
                'SELECT * FROM inbox ORDER BY id LIMIT 1').fetchone()
            with self.market:
                if not self.market.in_transaction:
                    self.market.execute('BEGIN IMMEDIATE')
                done = self.market.execute('SELECT value FROM settings WHERE key=?', (ACK,)).fetchone()
                if done != (token,):
                    self.market.execute('SAVEPOINT apply_batch')
                    apply(self.market, line, stamp)
                    self.market.execute('RELEASE apply_batch')
                    self.market.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (ACK, token))
            # A crash after commit but before this delete is handled by the token,
            # even if raw_events has already been drained into a Parquet file.
            with self.queue:
                self.queue.execute('DELETE FROM inbox WHERE id=?', (key,))
            self.pending -= count
            self.size -= len(line)
            self.pulse.increment('processed', count)
            since = self.queue.execute('SELECT received FROM inbox ORDER BY id LIMIT 1').fetchone()
            self.pulse.update(committed=now_ms(), waiting=self.pending, waitingSince=since[0] if since else None)

    def deliver(self, line, apply, stop, stamp):
        self.pulse.update(read=stamp, stalled=False)
        token = uuid.uuid4().hex
        staged = False
        delay = .1
        while True:
            try:
                if not staged:
                    self.stage(line, stamp, token)
                    staged = True
                if not stop.is_set() and (self.size >= BUFFER or time.perf_counter() >= self.resume):
                    self.flush(apply)
                return
            except sqlite3.OperationalError:
                self.pulse.increment('retries')
                logging.warning('stream handoff busy; retaining input for retry', exc_info=True)
                if staged and self.size < BUFFER:
                    # Go emits an empty line batch every 250 ms. Continue staging
                    # while the market database is busy, then apply in FIFO order.
                    self.resume = time.perf_counter()+1
                    return
                if stop.wait(delay):
                    if not staged:
                        raise
                    return  # replay all remaining durable batches on startup
                delay = min(2, 2*delay)


def batches(process, pulse, stop):
    """Watch only time spent reading, never kill a healthy pipe during an SQL retry."""
    closed = threading.Event()
    reading = [None]

    def guard():
        while not closed.wait(.5):
            since = reading[0]
            if stop.is_set() or (since is not None and time.perf_counter()-since > IDLE):
                if not stop.is_set():
                    pulse.update(stalled=True, lastRestart=now_ms())
                    pulse.increment('restarts')
                    logging.error('Go stream stopped sending heartbeats; restarting')
                process.terminate()
                if not closed.wait(3):
                    process.kill()
                return

    watcher = threading.Thread(target=guard, daemon=True, name='stream-read-watchdog')
    watcher.start()
    try:
        lines = iter(process.stdout)
        while True:
            reading[0] = time.perf_counter()
            line = next(lines, None)
            reading[0] = None
            if line is None:
                return
            yield line
    finally:
        closed.set()
        watcher.join(timeout=1)
