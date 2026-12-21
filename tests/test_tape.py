import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collector
import storage
import tape
import web


NOW = 1_800_000_000_000
PAIR = 'BTCUSDT'


class TapeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def query(self, at=None, now=NOW, symbol=PAIR):
        self.db.commit()
        args = {'symbol':symbol}
        if at is not None:
            args['at'] = str(at)
        db = web.open_database(self.root)
        try:
            data = tape.query(db, self.root, args, now)
            self.assertEqual(db.total_changes, 0)
            self.assertEqual(data['at'], at)
            json.dumps(data, allow_nan=False)
            return data
        finally:
            db.close()

    def trade(self, uid, stamp, *, quantity='1', sell=False, symbol=PAIR, spot=False):
        row = dict(s=symbol, E=stamp, T=stamp, a=uid, p='50000', q=quantity, m=sell)
        collector.stream_event(self.db, dict(kind='spot_aggTrade' if spot else 'aggTrade', symbol=symbol, data=row), stamp)

    def depth(self, stamp, best=100):
        row = dict(E=stamp,s=PAIR,u=stamp, b=[[best-i, 2] for i in range(20)], a=[[best+i+1, 1] for i in range(20)])
        collector.stream_event(self.db,dict(kind='depth20',symbol=PAIR,data=row),stamp)

    def test_validation_absent_db_and_legacy_tables(self):
        for args in ({}, None, {'symbol':PAIR,'x':'1'}, {'symbol':'../BTCUSDT'}, {'symbol':None},
                     *({'symbol':PAIR,'at':v} for v in (True, None, '1', '0', str(NOW+1), str(NOW)+'x', ' '))):
            with self.subTest(args=args), self.assertRaises(ValueError):
                tape.query(None, self.root, args, NOW)
        offline = tape.query(None,self.root,{'symbol':PAIR},NOW)
        self.assertEqual((offline['source'],offline['depth'],offline['trades']), ('snapshot',None,[]))
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        self.assertEqual(tape.query(old,self.root,{'symbol':PAIR},NOW)['trades'], [])

    def test_aggregate_trade_side_cutoff_market_and_unique_large_ids(self):
        self.trade(1,NOW-15,symbol='ETHUSDT',quantity='3')
        self.trade(2,NOW-11,spot=True,quantity='3')
        self.trade(3,NOW-10)
        self.trade(4,NOW-10,sell=True,quantity='2')
        self.trade(4,NOW-10,sell=True,quantity='2')
        self.trade(2**60,NOW,quantity='2.12345678')
        self.trade(2**60+1,NOW+3,quantity='4')
        live = self.query()
        self.assertEqual([t['id'] for t in live['trades']], [str(2**60),'4','3'])
        self.assertEqual([t['side'] for t in live['large']], ['buy','sell'])
        self.assertEqual(live['large'][1]['value'], 100_000)
        history = self.query(NOW)
        self.assertEqual([t['id'] for t in history['trades']], ['4','3'])
        self.assertEqual([t['id'] for t in history['large']], ['4'])
        self.assertEqual(self.query(now=NOW+120_000)['trades'], [])
        self.assertEqual(self.query(now=NOW+1_810_000)['large'], [])

    def test_bounded_queue_and_fallback_after_archive(self):
        self.trade(5,NOW-20,quantity='4')
        self.trade(6,NOW-19)
        for uid in range(1025):
            storage.queue_event(self.db,'websocket','spot','ETHUSDT','aggTrade',NOW,NOW,{},uid)
        self.trade(7,NOW-15)
        live = self.query()
        self.assertEqual([r['id'] for r in live['trades']], ['7','5'])
        self.db.execute('DELETE FROM raw_events')
        self.assertEqual(self.query()['trades'],live['trades'])
        for uid in range(100,190):
            self.trade(uid,NOW)
        self.assertEqual([int(t['id']) for t in self.query()['trades']],list(range(189,149,-1)))

    def test_heat_ignores_current_and_stale_books(self):
        self.depth(NOW-19_000, best=97)
        self.depth(NOW-8_000, best=98)
        self.depth(NOW, best=99)
        book = self.query()['depth']
        self.assertEqual((len(book['bids']),book['asks'][0]),(20,[100,1]))
        self.assertEqual(self.query(NOW)['depth']['bids'][0][0],98)
        self.assertEqual(self.query(NOW-15_000)['depth']['bids'][0][0],97)
        self.assertIsNone(self.query(NOW-20_000)['depth'])
        self.assertIsNone(self.query(now=NOW+21_000)['depth'])

    def test_historical_aggregate_is_exact_one_closed_minute_not_prints(self):
        for t, buys in ((NOW-60_000,11),(NOW,42)):
            self.db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (PAIR,t,t+59_900,t+59_899,30,20,7,3,.2,.1))
            self.db.execute('INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,?,?)',
                            ('futures',PAIR,t,buys,4,0,0,3,0,t+59_900))
        self.depth(NOW+2_000)
        self.trade(1,NOW+1_000)
        result = self.query(NOW,now=NOW+3_600_000)
        self.assertIsNone(result['depth'])
        self.assertFalse(result['trades'])
        self.assertEqual(result['minute']['flow']['buys'],11)
        self.assertEqual(result['minute']['depth']['t'],NOW-101)
        self.assertIsNone(self.query(NOW-60_000)['minute']['depth'])
        self.assertIsNone(self.query(NOW-60_000)['minute']['flow'])

    def test_invalid_or_crossed_data_not_displayed(self):
        storage.put(self.db,PAIR,'depth',NOW,dict(bids=[[2,1]], asks=[[1,100]]))
        storage.put(self.db,PAIR,'aggTrade',NOW,dict(time=NOW, price='nan',quantity='1',maker=True,id=1))
        for item in ({'a':1}, dict(a=1,p='101',q='1000',T=NOW,m=False,s='ETHUSDT')):
            storage.queue_event(self.db,'websocket','futures',PAIR,'aggTrade',NOW,NOW,item)
        result = self.query()
        self.assertIsNone(result['depth'])
        self.assertEqual(result['trades'],[])
