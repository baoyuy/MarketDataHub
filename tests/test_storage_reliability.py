import importlib.util
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import archive
import storage


OPEN = 1_800_000_000_000
END = OPEN + 60_000
PAIR = 'TESTUSDT'


def bar(price):
    return [OPEN, '100', '103', '97', price, '5', END-1, '500', 7, '2', '200', '0']


def queue(db):
    status = storage.archive_status(db)
    return status['pendingRows'], status['pendingOldestMs'], status['pendingNewestMs']


class StorageReliabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root/'market.sqlite3'

    def connect(self):
        db = storage.database(self.path, initialize=True)
        self.addCleanup(db.close)
        return db

    def corrections(self, db):
        with db, patch.object(storage, 'now_ms', side_effect=[END+300, END+400, END+500]):
            storage.save_bars(db, PAIR, '1m', [bar('101')], END, source='websocket', received=END+11)
            for price in ('101', '99', '101'):
                storage.save_bars(db, PAIR, '1m', [bar(price)], END)

    def test_same_price_return_is_a_revision_not_a_repeat(self):
        db = self.connect()
        self.corrections(db)
        records = db.execute('SELECT revision,received,source,previous FROM candle_revisions ORDER BY revision')
        self.assertEqual(records.fetchall(), [(0, END+11, 'websocket', None),
                                               (1, END+400, 'rest', storage.encode(bar('101'))),
                                               (2, END+500, 'rest', storage.encode(bar('99')))])
        rows = db.execute('SELECT received,event_key,payload FROM raw_events ORDER BY id').fetchall()
        self.assertEqual([t for t, _, _ in rows], [END+11, END+400, END+500])
        self.assertEqual([key.rsplit(':', 2)[1:] for _, key, _ in rows],
                         [['r0', 'websocket'], ['r1', 'rest'], ['r2', 'rest']])
        self.assertEqual([json.loads(raw)[4] for _, _, raw in rows], ['101', '99', '101'])
        self.assertEqual(json.loads(rows[-1][2]), storage.tail(db, PAIR, '1m', END, 1)[0])
        storage.save_bars(db, PAIR, '1m', [bar('99')], END)
        self.assertEqual(queue(db), (4, OPEN, OPEN))
        db.rollback()
        self.assertEqual(queue(db), (3, OPEN, OPEN))
        with self.connect() as reopened:
            storage.save_bars(reopened, PAIR, '1m', [bar('99')], END)
            storage.save_bars(reopened, PAIR, 'spot_1m', [bar('99')], END)
            self.assertEqual(reopened.execute('''SELECT frame,max(revision) FROM candle_revisions
                GROUP BY frame ORDER BY frame''').fetchall(), [('1m', 3), ('spot_1m', 0)])

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'PyArrow unavailable')
    def test_parquet_round_trip_preserves_change_order_after_restart(self):
        db = self.connect()
        self.corrections(db)
        self.assertEqual(archive.archive_once(db, self.root), 3)
        self.assertEqual(queue(db), (0, None, None))
        path, = db.execute('SELECT path FROM archive_parts').fetchone()
        rows = archive.read_table((self.root/path).read_bytes()).to_pylist()
        self.assertEqual([json.loads(row['payload'])[4] for row in rows], ['101', '99', '101'])
        self.assertEqual(len({row['event_key'] for row in rows}), 3)
        with self.connect() as reopened:
            storage.save_bars(reopened, PAIR, '1m', [bar('101')], END)
            self.assertEqual(queue(reopened), (0, None, None))

    def test_old_candles_are_not_rewritten_and_downgrade_keeps_revision_order(self):
        with closing(sqlite3.connect(self.path)) as old, old:
            old.execute('''CREATE TABLE candles(symbol TEXT,frame TEXT,opened INTEGER,payload TEXT NOT NULL,
                         PRIMARY KEY(symbol,frame,opened)) WITHOUT ROWID''')
            old.execute('INSERT INTO candles VALUES(?,?,?,?)', (PAIR, '1m', OPEN, storage.encode(bar('101'))))
        db = self.connect()
        self.assertEqual(db.execute('SELECT count(*) FROM candle_revisions').fetchone(), (0,))
        with db:
            storage.save_bars(db, PAIR, '1m', [bar('99')], END)
        with closing(sqlite3.connect(self.path)) as old, old:
            old.execute('UPDATE candles SET payload=?', (storage.encode(bar('100')),))
        with db:
            storage.save_bars(db, PAIR, '1m', [bar('101')], END)
        history = db.execute('SELECT revision,source,received,previous FROM candle_revisions ORDER BY revision')
        self.assertEqual([(i, s, t is None, json.loads(p)[4]) for i, s, t, p in history],
                         [(1, 'rest', False, '101'), (2, 'legacy', True, '99'), (3, 'rest', False, '100')])

    def test_upgrade_and_rollback_writer_keep_exact_count_and_out_of_order_extrema(self):
        with closing(sqlite3.connect(self.path)) as old, old:
            old.executescript('''CREATE TABLE raw_events(id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT,source TEXT,market TEXT,symbol TEXT,kind TEXT,event_time INTEGER,received INTEGER,
                event_key TEXT,payload TEXT);
                CREATE TABLE archive_parts(path TEXT PRIMARY KEY, day TEXT, market TEXT, kind TEXT,
                first_id INTEGER, last_id INTEGER, rows INTEGER, bytes INTEGER, checksum TEXT, created_ms INTEGER);
            ''')
            for ts in (10, 30, 5):
                storage.queue_event(old, 'websocket', 'spot', PAIR, 'aggTrade', ts, END, {}, ts)
            self.assertEqual(queue(old), (3, 5, 30))
        db = self.connect()
        self.assertEqual(queue(db), (3, 5, 30))
        with closing(sqlite3.connect(self.path)) as old, old:
            old.execute('DELETE FROM raw_events WHERE id<=2')
            for ts in (5, 12, 11):  # The first event is still pending; ignore its duplicate.
                storage.queue_event(old, 'websocket', 'spot', PAIR, 'aggTrade', ts, END, {}, ts)
            self.assertEqual(queue(old), (3, 5, 12))
            self.assertEqual(queue(db), (3, 5, 30))
        self.assertEqual(queue(self.connect()), (3, 5, 12))
        db.execute('DELETE FROM raw_events')
        self.assertEqual(queue(db), (0, None, None))
        db.rollback()
        self.assertEqual(queue(db), (3, 5, 12))

    def test_migration_rolls_back_as_one_unit(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE raw_events(event_time INTEGER)')
            db.set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_CREATE_TRIGGER
                              else sqlite3.SQLITE_OK)
            with self.assertRaises(sqlite3.DatabaseError):
                storage._initialize_queue(db)
            db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
            self.assertEqual(db.execute('SELECT name FROM sqlite_master').fetchall(), [('raw_events',)])
            storage._initialize_queue(db)
            db.execute('INSERT INTO raw_events VALUES(123)')
            self.assertEqual(db.execute('SELECT rows FROM queue_totals').fetchone(), (1,))

    def test_backlog_status_has_bounded_query_work(self):
        db = self.connect()
        with db:
            db.execute('''WITH RECURSIVE seq(n) AS (VALUES (1) UNION ALL SELECT n+1 FROM seq WHERE n<50000)
                INSERT INTO raw_events(day,source,market,symbol,kind,event_time,received,payload)
                SELECT '2027-01-15','websocket','futures',?,'ticker',?-n,?,'{}' FROM seq''', (PAIR, END, END))
        db.execute('PRAGMA query_only=ON')
        # Abort after 2,000 SQLite VM instructions. Scanning even a covering
        # index for min() and max() together would exceed this by two orders.
        db.set_progress_handler(lambda: 1, 2000)
        self.assertEqual(queue(db), (50000, END-50000, END-1))
