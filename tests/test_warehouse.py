import csv
import importlib.util
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import archive
import compaction
import storage
import warehouse as wh


ARROW = importlib.util.find_spec('pyarrow') is not None
SYMBOL = 'BTCUSDT'
DAY, MINUTE = storage.DAY, storage.MINUTE
T = 20_000*DAY
NOW = T+DAY


class WarehouseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path, initialize=True)
        self.addCleanup(self.db.close)
        wh.initialize(self.db)

    def event(self, kind, payload, stamp, *, symbol=SYMBOL, market='futures', source='websocket', received=None):
        with self.db:
            storage.queue_event(self.db, source, market, symbol, kind, stamp, received or stamp+1, payload)

    def trade(self, uid, t=T, price='100', sell=False, event=None, **options):
        self.event('aggTrade', dict(T=t,p=price,q='2',a=uid,m=sell), event or t, **options)

    def drain(self, now=NOW):
        for _ in range(64):
            if not wh.step(self.db,self.root,now):
                return wh.status(self.db,now)
        self.fail('projection did not settle')

    def page(self, view='minutes', db=None, **kw):
        args = dict(symbol=SYMBOL,day=storage.event_day(T),view=view)
        return wh.query(db or self.db, {**args,**kw}, NOW, self.root)

    def test_old_schema_empty_state_and_bad_arguments(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        old.execute('PRAGMA query_only=ON')
        self.assertEqual(wh.status(None,NOW),wh.query(old,{},NOW))
        self.assertEqual(wh.features(old,SYMBOL,T,NOW,MINUTE),{})
        with self.assertRaises(ValueError):
            self.page(db=old)
        self.assertEqual(self.drain()['state'],'idle')
        self.assertEqual(self.page()['rows'],[])
        for args in ({'cursor':str(2**63)}, {'cursor':'-1'}, {'day':'2026-02-30'}, {'symbol':'../BTCUSDT'},
                     {'path':'archive'}, {'market':'both'}, {'view':'depth'}, {'format':'csv'}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.page(**args)

    def test_observed_slots_only_receipt_time_and_csv_snapshot(self):
        with self.db:
            self.db.executemany('INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,?,?)', [
                ('futures',SYMBOL,T,5,1,0,0,2,0,T+1), ('futures',SYMBOL,T+MINUTE,0,2,0,0,1,1,T+DAY),
                ('spot',SYMBOL,T,0,10,0,0,2,0,T+1)])
            self.db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (SYMBOL,T,T+59000,T+58000,100.,50.,60.,20.,.5333,2.3))
            self.db.execute('INSERT INTO warehouse_force VALUES(?,?,?,?,?,?)',(SYMBOL,T,T+1234,5.,1.,2))
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        item = wh.features(self.db,SYMBOL,T,NOW,5*MINUTE)[T]
        self.assertTrue(self.db.in_transaction)
        self.assertEqual((item['cvd'],item['tradeMinutes'],item['tradeReceived'],item['conflicts']),(2,2,T+DAY,1))
        self.assertEqual((item['snapshots'],item['forceMinutes'],item['longUsd']),(2,1,5))
        self.assertIsNone(item['bids'])  # no last-minute snapshot, no carry forward
        with patch.object(wh,'PAGE',1):
            first = self.page()
            self.assertFalse(self.db.in_transaction)
            self.assertAlmostEqual(first['rows'][0]['imbalance'],1/3)
            self.assertEqual(first['next'],str(T+MINUTE))
            self.assertIsNone(self.page(cursor=first['next'])['next'])
            name, mime, data = self.page(format='csv',snapshot=first['snapshot'])
            self.assertIn('futures-minutes',name)
            self.assertIn('csv',mime)
            self.assertEqual(next(csv.DictReader(io.StringIO(data.decode('utf-8-sig'))))['trades'],'2')
            with self.assertRaisesRegex(ValueError,'已更新'):
                self.page(format='csv',snapshot='0'*64)
        spot = self.page(market='spot')['rows'][0]
        self.assertEqual(spot['cvd'],-10)
        self.assertIsNone(spot['snapshots'])

    def test_worker_slows_and_pauses_for_disk_and_queue(self):
        for level, queued, expected in ((0,0,0.2),(1,0,0.8),(2,0,5),(3,0,5),(0,50000,5)):
            with self.subTest(level=level,queued=queued), self.db:
                self.db.execute('UPDATE queue_totals SET rows=?',(queued,))
            stop = Mock()
            stop.is_set.side_effect = [False,True]
            with patch.dict('sys.modules',pressure=Mock(level=Mock(return_value=level))), \
                    patch.object(wh,'database',side_effect=lambda: storage.database(self.path)), \
                    patch.object(wh,'step',return_value=True) as project:
                wh.run(stop)
            stop.wait.assert_called_once_with(expected)
            self.assertEqual(project.called,expected<5)
            self.assertEqual(wh.status(self.db,NOW)['state']=='waiting',expected==5)

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_late_repairs_cross_utc_day_conflicts_and_other_markets(self):
        last = NOW-10
        self.trade(17,last,price='50000',event=NOW+10)
        self.trade(17,last,market='spot')
        self.trade(17,last,symbol='ETHUSDT')
        archive.archive_once(self.db,self.root)
        self.assertEqual(self.drain()['processed'],3)
        original = self.page('trades')
        self.assertEqual(original['rows'][0]['received'],NOW+11)
        self.trade(17,last,price='50000.00',source='rest-repair',received=NOW+200)
        self.trade(18,last,price='5',sell=True,source='daily-repair',received=NOW+300)
        self.trade(18,last,price='5.00',sell=True)
        archive.archive_once(self.db,self.root)
        self.drain()
        rows = self.page('trades')['rows']
        self.assertEqual(rows[0]['sources'],['websocket','rest-repair'])
        self.assertEqual(rows[1]['sources'],['websocket','daily-repair'])
        self.assertFalse(any(r['conflict'] for r in rows))
        for _ in range(2):
            self.trade(17,last,sell=True,source='daily-repair',received=NOW+500)
            archive.archive_once(self.db,self.root)
            wh.initialize(self.db)
            self.drain()
        item = self.page()['rows'][0]
        self.assertEqual((item['trades'],item['largeBuys'],item['cvd'],item['conflicts']),(2,100000,99990,1))
        self.assertEqual(item['tradeReceived'],NOW+300)
        self.assertTrue(self.page('trades')['rows'][0]['conflict'])
        self.assertEqual(self.page('trades',day=storage.event_day(NOW))['rows'],[])
        self.assertEqual(self.page(market='spot')['rows'][0]['buys'],200)
        self.assertEqual(self.page(symbol='ETHUSDT')['rows'][0]['buys'],200)
        with self.assertRaisesRegex(ValueError,'已更新'):
            self.page('trades',format='csv',snapshot=original['snapshot'])

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_legacy_seed_interleaved_ids_and_resume_after_compaction(self):
        with self.db:
            self.db.execute('DROP TRIGGER warehouse_notify')  # legacy catalog
        for i in range(2):
            for uid in range(i*100,(i+1)*100):
                self.trade(uid)
                self.trade(uid,symbol='ETHUSDT')
            archive.archive_once(self.db,self.root)
        wh.initialize(self.db)
        with patch.object(wh,'SEED_BATCH',1):
            self.assertTrue(wh.step(self.db,self.root,NOW))
        self.assertEqual(wh.status(self.db,NOW)['processed'],200)
        with self.db:
            self.db.execute('UPDATE archive_parts SET created_ms=1')
        with patch.object(compaction,'RESERVE',0):
            self.assertTrue(compaction.compact_once(self.db,self.root))
        self.assertEqual(self.drain()['processed'],400)
        self.assertEqual(self.db.execute('SELECT count(*) FROM warehouse_runs').fetchone(),(4,))
        self.trade(2**63-1)
        archive.archive_once(self.db,self.root)
        self.drain()
        reader = storage.database(self.path)
        self.addCleanup(reader.close)
        reader.execute('PRAGMA query_only=ON')
        reader.execute('BEGIN')
        read = compaction.Part.read

        def checked(part,root):
            self.assertFalse(reader.in_transaction)
            return read(part,root)

        with patch.object(compaction.Part,'read',checked):
            first = self.page('trades',db=reader)
        self.assertEqual([r['id'] for r in first['rows']],[str(i) for i in range(200)])
        self.assertEqual(first['next'],str(2**63-1))
        last = self.page('trades',cursor=first['next'])
        self.assertEqual(last['rows'][0]['id'],str(2**63-1))
        self.assertIsNone(last['next'])
        self.assertEqual(self.page('trades',cursor='90')['rows'][0]['id'],'90')
        with patch.object(wh,'MAX_READ_PARTS',1):
            self.assertEqual(self.page('trades',cursor='199')['next'],str(2**63-1))
        self.assertEqual(self.page()['rows'][0]['trades'],201)

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_merge_between_catalog_seeks_then_restart_mid_part(self):
        for batch in ([1],[2,3,4,5],[6,7]):
            for uid in batch:
                self.trade(uid)
            self.event('ticker',{},T)  # IDs interleave, so the next seek is in a gap
            archive.archive_once(self.db,self.root)
        wh.step(self.db,self.root,NOW)
        other = storage.database(self.path)
        self.addCleanup(other.close)
        merged = []

        def race(sql):
            if 'WHERE path BETWEEN' in sql and 'ORDER BY path LIMIT' in sql and not merged:
                merged.append(compaction.compact_once(other,self.root))

        with patch.object(compaction,'RESERVE',0), patch.object(compaction,'MAX_FILES',2):
            self.db.set_trace_callback(race)
            try:
                wh.step(self.db,self.root,NOW)
            finally:
                self.db.set_trace_callback(None)
        self.assertEqual(merged,[True])
        self.assertEqual(wh.status(self.db,NOW)['processed'],1)
        self.assertFalse(wh.status(self.db,NOW)['failed'])
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with patch.object(wh,'WRITE_BATCH',2), patch.object(wh,'_pressure',return_value=0):
            wh.step(self.db,self.root,NOW,stop)
        self.assertEqual(wh.status(self.db,NOW)['processed'],3)
        wh.initialize(self.db)
        self.assertEqual(self.drain()['processed'],7)
        self.assertEqual([r['id'] for r in self.page('trades')['rows']],[str(i) for i in range(1,8)])

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_duplicate_proof_io_cap_yields_without_skipping_or_double_counting(self):
        for uid in (1,2,3):
            self.trade(uid)
            archive.archive_once(self.db,self.root)
        self.drain()
        for uid in (3,1,2,4,4):
            self.trade(uid,source='rest-repair',sell=uid==2)
        archive.archive_once(self.db,self.root)
        with patch.object(wh,'MAX_READ_PARTS',1):
            self.assertEqual(self.drain()['processed'],8)
        rows = self.page('trades')['rows']
        self.assertEqual([r['id'] for r in rows],['1','2','3','4'])
        self.assertEqual([r['conflict'] for r in rows],[False,True,False,False])
        self.assertEqual(self.page()['rows'][0]['buys'],800)

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_terminal_depth_and_force_snapshot_identity_ignore_invalid(self):
        book = dict(b=[['100','1'],['90','1']],a=[['101','1']])
        for ms in (50_000,55_000,56_000):
            self.event('depth20',book,T+ms)
        self.event('depth20',book,T+45_000,symbol='DOGEUSDT')
        self.event('depth20',dict(b=[],a=[]),T+115_000)
        self.event('aggTrade',dict(a=1,p='0'),T)
        for side in ('SELL','BUY','SELL'):
            self.event('forceOrder',dict(E=T+51,o=dict(s=SYMBOL,S=side,T=T+50,ap='11',z='2')),T+51)
        archive.archive_once(self.db,self.root)
        report = self.drain()
        self.assertEqual((report['processed'],report['invalid']),(9,2))
        item, = self.page()['rows']
        self.assertEqual((item['depthReceived'],item['bids'],item['asks'],item['bidWall']),(T+55001,190,101,100))
        self.assertAlmostEqual(item['spreadBps'],20000/201)
        self.assertAlmostEqual(item['concentration'],201/291)
        self.assertEqual((item['longUsd'],item['shortUsd'],item['snapshots']),(22,22,2))
        self.assertEqual(self.page(symbol='DOGEUSDT')['rows'][0]['depthReceived'],T+45001)
        self.assertIsNone(item['cvd'])

    @unittest.skipUnless(ARROW,'requires pyarrow')
    def test_rollback_and_corrupt_part_does_not_block_other_groups(self):
        self.trade(1)
        self.trade(2,market='spot')
        archive.archive_once(self.db,self.root)
        target = self.db.execute("SELECT path FROM archive_parts WHERE market='spot'").fetchone()[0]
        raw = (self.root/target).read_bytes()
        with self.db:
            self.db.execute('UPDATE archive_parts SET bytes=bytes+1 WHERE path=?',(target,))
        write = wh._write_trades

        def abort(*args):
            write(*args)
            raise RuntimeError('simulate interruption')

        with patch.object(wh,'_write_trades',side_effect=abort), self.assertLogs(level='ERROR'):
            self.assertEqual(self.drain()['failed'],2)
        self.assertFalse(self.page()['rows'])
        with self.assertLogs(level='ERROR'):
            self.assertEqual(self.drain(NOW+wh.RETRY)['failed'],1)
        self.assertEqual(self.page()['rows'][0]['trades'],1)
        with self.db:
            self.db.execute('UPDATE archive_parts SET bytes=bytes-1 WHERE path=?',(target,))
        self.assertEqual(self.drain(NOW+wh.RETRY*2)['processed'],2)
        self.assertEqual((self.root/target).read_bytes(),raw)
        with self.db:
            self.db.execute('UPDATE archive_parts SET checksum=? WHERE path=?',('0'*64,target))
        with self.assertRaisesRegex(ValueError,'校验失败'):
            self.page('trades',market='spot')
