import csv
import hashlib
import io
import json
import math
import tempfile
import unittest
from pathlib import Path

import factors
import portfolio
import storage
import web


BTC, ETH, SOL = storage.CORE
END = 1_735_776_000_000
START = END-storage.DAY
STEP = storage.WIDTH['5m']
OPTIONS = dict(symbols=BTC+','+ETH,days='1',frame='5m',oos='50',horizon='3')


class StudioTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = storage.database(self.root/'market.sqlite3',initialize=True)
        self.addCleanup(self.db.close)

    def candle(self,s,i,change=0,received=None):
        t = START+i*STEP
        p = 1000+i
        c = p+i%3+change
        row = [t,p,max(p,c)+2,min(p,c)-1,c,10,t+STEP-1,10000,12,7,7000,0]
        storage.save_bars(self.db,s,'5m',[row],END,received=received or t+STEP+1,source='websocket')

    def seed(self):
        with self.db:
            for i in range(288):
                self.candle(BTC,i)
                self.candle(ETH,i,-2)

    def query(self,**kwargs):
        return factors.query(self.db,{**OPTIONS,**kwargs},END)

    def test_bounded_options_and_nulls(self):
        self.assertEqual(len({f['key'] for f in factors.query(None,{},END)['catalog']}),38)
        for args in [dict(symbols=BTC+','+BTC),dict(symbols='BTC'),dict(symbols=''),dict(days='90'),
                     dict(factor='random'),dict(at=str(END+1)),dict(horizon='4'),dict(mode='latest'),
                     dict(mode=''),dict(frame='2m'),dict(oos='75'),dict(format='csv'),dict(extra='x')]:
            with self.subTest(args=args),self.assertRaises(ValueError):
                self.query(**args)
        result = self.query()
        self.assertEqual(result['breadth']['valid'],0)
        self.assertIsNone(result['stats'][0]['test']['ic'])
        self.assertTrue(all(v is None for v in result['matrix'][0]['values'].values()))
        json.dumps(result,allow_nan=False)

    def test_shared_grid_read_snapshot_rank_ties_and_no_out_of_sample_leak(self):
        self.seed()
        read = web.open_database(self.root)
        self.addCleanup(read.close)
        result = factors.query(read,OPTIONS,END)
        self.assertFalse(read.in_transaction)
        self.assertEqual(result['correlations']['counts'][0][0],136)
        self.assertEqual(result['stats'][0]['train']['expected'],134)
        self.assertEqual([m['n'] for m in result['stats'][0]['decay']],[136,134,131,125,113])
        self.assertEqual(sum(g['n'] for g in result['stats'][0]['groups']),134)
        self.assertIsNone(result['stats'][1]['test']['rankIc'])  # constant taker flow
        self.assertEqual(factors._ranks([2,1,1,1,3,4]),[3,1,1,1,4,5])
        for metric in ('ic','rankIc'):
            self.assertTrue(-1<=result['stats'][0]['test'][metric]<=1)
        self.assertEqual(result['breadth']['valid'],2)
        self.assertEqual(set(m['t'] for m in result['matrix']),{END-2*STEP})
        self.assertIsNone(result['matrix'][0]['values']['btcCorr'])
        self.assertTrue(math.isfinite(result['matrix'][1]['values']['btcCorr']))
        self.assertTrue(math.isfinite(result['matrix'][1]['values']['volRank']))
        self.assertEqual(self.query(symbols=BTC+','+SOL)['matrix'][0]['values']['breadth'],None)
        _,_,raw = self.query(format='csv',at=str(END),snapshot=result['fingerprint'])
        rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
        test = [r for r in rows if r['sample']=='test']
        self.assertEqual(min(int(r['entry_ms']) for r in test),result['split']+8*STEP)
        self.assertEqual(test[-1]['forward_pct'],'')
        self.assertEqual(test[-1]['oi'],'')
        self.candle(ETH,120,change=20,received=END+200)
        with self.assertRaisesRegex(ValueError,'变化'):
            self.query(format='csv',snapshot=result['fingerprint'])

    def test_late_revisions_and_exact_receipt_do_not_change_strict_signals(self):
        self.seed()
        before = self.query()['matrix'][0]
        self.candle(BTC,286,change=20,received=END)
        self.assertEqual(before['values'],self.query()['matrix'][0]['values'])
        self.assertNotEqual(before['values']['momentum'],self.query(mode='aligned')['matrix'][0]['values']['momentum'])
        self.assertEqual(self.query(at=str(END-STEP))['matrix'][0]['t'],END-3*STEP)
        for i in range(288):
            self.candle(SOL,i,received=END)
        strict = self.query(symbols=SOL)['matrix'][0]
        self.assertIsNone(strict['changePct'])
        self.assertEqual(strict['test']['n'],0)
        self.assertIsNotNone(self.query(symbols=SOL,mode='aligned')['matrix'][0]['changePct'])

    def test_a_late_wait_bar_does_not_turn_a_past_signal_on(self):
        for i in (*range(7),8,9):
            self.candle(BTC,i)
        args = dict(symbols=BTC,frame='5m',days='1',hold='2',mode='asof',oos='50')
        before = portfolio.query(self.db,args,END)['train']
        self.candle(BTC,7,received=END)
        after = portfolio.query(self.db,args,END)['train']
        self.assertEqual(before['count'],1)
        self.assertEqual(before['trades'],after['trades'])

    def test_decimal_cancellation_does_not_create_a_phantom_trade(self):
        self.assertEqual(factors._spread(102.01,101,101,100),0)
        self.assertEqual(factors._spread(1.01,1,101,100),0)
        self.assertGreater(factors._spread(1.010000000000001,1,101,100),0)
        for i in range(10):
            t = START+i*STEP
            row = [t,'1','2','0.5','1','0.3',t+STEP-1,'0.3',3,'0.1','0.1' if i%2 else '0.2',0]
            storage.save_bars(self.db,BTC,'5m',[row],END,received=t+STEP+1,source='websocket')
        args = dict(symbols=BTC,frame='5m',days='1',hold='2',mode='asof',oos='50',factors='cvd:1')
        self.assertEqual(portfolio.query(self.db,args,END)['train']['count'],0)
        t = START+6*STEP
        row = [t,'1','2','0.5','1','0.3',t+STEP-1,'0.3',3,'0.1','0.200000000001',0]
        storage.save_bars(self.db,BTC,'5m',[row],END,received=t+STEP+10,source='rest')
        self.assertEqual(portfolio.query(self.db,args,END)['train']['count'],1)

    def test_no_incomplete_forward_targets_or_overlap_across_split(self):
        for i in range(144):
            if i != 10:
                self.candle(BTC,i)
        c = factors._options(OPTIONS,END)
        panel = factors.load(self.db,c,hashlib.sha256())
        _,labels = factors._labels(panel[BTC],START,c['split'],STEP,3)
        self.assertNotIn(START+8*STEP,labels)
        self.assertIn(START+11*STEP,labels)  # missing wait bar is not a missing target
        self.assertNotIn(c['split']-2*STEP,labels)
        self.assertNotIn(c['split'],panel[BTC]['signals'])
