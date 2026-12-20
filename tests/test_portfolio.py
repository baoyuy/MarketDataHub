import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import lab_risk
import portfolio as pf
import storage
from lab_inputs import Bar


BTC, ETH = 'BTCUSDT', 'ETHUSDT'
DAY, STEP = storage.DAY, storage.WIDTH['5m']
START = 1735689600000
NOW = START+DAY
ARGS = dict(symbols=BTC+','+ETH, weights='1,3', frame='5m', days='1', mode='asof', hold='2',
            stop='10', take='20', trail='0', fee='0', slippage='0', risk='5', oos='50')


def candle(i, op=100, hi=108, lo=98, close=104):
    return Bar(START+i*STEP, op, hi, lo, close, 9000, .2)


def panel():
    return {s:dict(bars={START+i*STEP:candle(i) for i in range(288)},
                   signals={START+i*STEP:dict(momentum=1 if s==BTC else -1, flow=.1) for i in range(288)},
                   funding=lab_risk._Funding(False,[])) for s in (BTC,ETH)}


def submission(result):
    return {k:result[k] for k in ('args','asOf','fingerprint')}


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self.data = panel()
        self.options = pf._options(ARGS,NOW)

    def test_allowlist_bounds_and_calendar(self):
        for invalid in [dict(symbols='BTC'),dict(symbols=BTC+','+BTC),dict(symbols=''),dict(weights='0,1'),
                        dict(weights='2'),dict(weights='1,NaN'), dict(threshold='101'),dict(stop='0'),
                        dict(factors='oi:2,flow:0'),dict(factors='momentum:1,flow:-3,flow:2'),dict(factors='x:1'),
                        dict(days='90'),dict(hold='-2'),dict(hold='49'),dict(mode='latest'),dict(strategy='trend'),
                        dict(funding=''),dict(fee='1.235'),dict(slippage=1),dict(days='0'),dict(frame='1m'),
                        dict(start='2025-01-01',end='2025-01-01'),dict(factors=['x']),dict(risk='-1')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                pf._options(dict(ARGS,**invalid),NOW)
        cfg = pf._options(dict(symbols=BTC,start='2025-01-01',end='2025-01-01',factors='oi:-2,cvd:1'),NOW)
        self.assertEqual((cfg['start'],cfg['end'],cfg['weights'],cfg['mode']),(START,NOW,[1.],'asof'))
        self.assertEqual(cfg['factors'],dict(oi=-2,cvd=1))

    def test_intrabar_stop_precedence_long_short_and_exact_decimal_touches(self):
        both = [candle(0,hi=110,lo=90)]
        for direction, price in ((1,90),(-1,110)):
            self.assertEqual(pf._fill(both,STEP,direction,10,10,0), (price,'stop',START+STEP-1,True,True))
        self.assertEqual(pf._fill([candle(0,hi=110)],STEP,1,10,10,0)[:2],(110,'take'))
        self.assertEqual(pf._fill([candle(0,lo=90)],STEP,-1,10,10,0)[:2],(90,'take'))

    def test_trailing_stop_uses_only_previous_bars_and_gaps(self):
        up = candle(0,hi=120,lo=91,close=119)
        self.assertEqual(pf._fill([up],STEP,1,10,0,10)[:2], (119,'expiry'))
        self.assertEqual(pf._fill([up,candle(1,op=119,hi=120,lo=107)],STEP,1,10,0,10)[:2], (108,'trail'))
        gap = candle(1,op=75,hi=80,lo=70,close=75)
        self.assertEqual(pf._fill([up,gap],STEP,1,10,0,10),(75,'trail',START+STEP,False,False))
        self.assertEqual(pf._fill([candle(0),gap],STEP,-1,10,10,0),(90,'take',START+STEP,False,False))
        down = candle(0,hi=109,lo=80,close=81)
        self.assertEqual(pf._fill([down,candle(1,op=83,hi=93,lo=80)],STEP,-1,10,0,10)[:2], (88,'trail'))

    def test_exact_rebalance_notional_cash_and_roundtrip_costs(self):
        c = dict(self.options,fee=4,slippage=1)
        result = pf._sample(self.data,c,START,START+10*STEP,True)
        self.assertEqual((result['windows'],result['count'],result['winPct']),(1,2,50))
        first, second = result['trades']
        self.assertEqual([first['weightPct'],second['weightPct']],[12.5,37.5])
        self.assertAlmostEqual(result['netPct'],-1-.5*.05*2.04)
        self.assertAlmostEqual(result['benchmarkPct'],2-.5*.05*2.04)
        self.assertEqual(first['entryMs'], START+8*STEP)
        self.assertEqual(first['exitMs'], START+10*STEP-1)
        del self.data[ETH]['signals'][first['entryMs']]
        result = pf._sample(self.data,c,START,START+10*STEP,True)
        self.assertEqual((result['unavailable'],result['count'],result['averagePct']),(1,1,12.5))
        self.assertAlmostEqual(result['netPct'],.125*(4-.05*2.04))

    def test_votes_missing_not_zero_and_unavailable_windows_are_synchronous(self):
        self.assertEqual(pf._score(dict(oi=1,flow=-1),dict(oi=-2,flow=2)), -100)
        self.assertEqual(pf._score(dict(oi=1,flow=0),dict(oi=2,flow=2)), 50)
        self.assertIsNone(pf._score(dict(oi=0),dict(oi=2,flow=2)))
        c = dict(self.options,factors=dict(flow=1,momentum=1))
        del self.data[ETH]['bars'][START+9*STEP]
        result = pf._sample(self.data,c,START,START+12*STEP,True)
        self.assertEqual((result['windows'],result['missing'],result['complete']),(2,1,1))
        self.assertEqual((result['count'],result['neutral']),(1,1))
        self.assertEqual(result['trades'][0]['entryMs'],START+10*STEP)
        self.assertAlmostEqual(result['benchmarkPct'],2)

    def test_settlement_at_entry_excluded_intrabar_credit_not_claimed(self):
        funding = lab_risk._Funding(True,[(START,'applied',1,100),(START+1,'applied',-.1,100),
                                         (START+2,'applied',.02,100)])
        cost, state, uncertain = pf._funding(funding,START,START+STEP-1,100,1,STEP,True)
        self.assertAlmostEqual(cost,.02)
        self.assertEqual((state,uncertain),('observed',True))
        self.assertAlmostEqual(pf._funding(funding,START,START+STEP-1,100,-1,STEP,True)[0],.1)
        self.assertAlmostEqual(pf._funding(funding,START,START+STEP-1,100,1,STEP,False)[0],-.08)

    def test_insolvency_stops_strategy_not_benchmark(self):
        c = dict(self.options,symbols=[BTC],weights=[1],risk=100)
        self.data[BTC]['signals'][START+8*STEP]['momentum'] = -1
        self.data[BTC]['bars'][START+9*STEP] = candle(9,op=240,hi=244,lo=238,close=242)
        result = pf._sample(self.data,c,START,START+15*STEP,True)
        self.assertTrue(result['stopped'])
        self.assertEqual((result['netPct'],result['count'],result['drawdownPct']),(-100,1,100))
        self.assertGreater(result['benchmarkPct'],142)

    def test_read_snapshot_release_independent_folds_and_stress(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        self.assertTrue(db.in_transaction)
        with patch.object(pf,'_load',return_value=self.data):
            result = pf.query(db,dict(ARGS,fee='4'),NOW)
        self.assertFalse(db.in_transaction)
        self.assertEqual(result['train']['count'],2*68)
        self.assertEqual(result['test']['trades'][0]['entryMs'], START+152*STEP)
        self.assertEqual([f['windows'] for f in result['walkForward']],[20,20,20])
        self.assertEqual(result['walkForward'][-1]['end'],NOW)
        stress, tighter, wider = result['sensitivity']
        self.assertLess(stress['netPct'],result['test']['netPct'])
        self.assertGreater(tighter['exposurePct'],wider['exposurePct'])
        json.dumps(result,allow_nan=False)

    def test_exact_idempotent_snapshot_and_server_side_reverification(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.assertFalse(pf.query(db,{},NOW)['items'])
        pf.initialize(db)
        pf.initialize(db)
        with patch.object(pf,'_load',return_value=self.data):
            result = pf.query(db,ARGS,NOW)
            request = submission(result)
            self.assertFalse(pf.query(db,{},NOW)['items'])
            for extra in [dict(test='fake'),dict(args={'id':'1'}),dict(asOf=NOW-DAY-1),dict(asOf=True),dict(asOf=NOW+1),
                          dict(fingerprint='0'*64),dict(args=dict(ARGS,hold='3'))]:
                with self.assertRaises(ValueError):
                    pf.verify(db,dict(request,**extra),NOW)
            ok = pf.verify(db,request,NOW+1)
            with db:
                self.assertEqual(pf.save(db,ok,NOW+2),dict(id=1))
                self.assertEqual(pf.save(db,ok,NOW+3),dict(id=1))
            self.assertEqual(len(pf.query(db,{},NOW)['items']),1)
            del self.data[ETH]['signals'][START+8*STEP]
            with self.assertRaisesRegex(ValueError,'变化'):
                pf.verify(db,request,NOW+10)
            self.assertEqual(pf.query(db,dict(id='1'),NOW)['result'],result)
            with patch.object(pf,'MAX_RAW',100), self.assertRaises(ValueError):
                pf.query(db,dict(id='1'),NOW)
            with self.assertRaises(ValueError):
                pf.query(db,dict(id='1',symbol=BTC),NOW)

    def test_real_strict_signal_and_late_repair(self):
        db = storage.database(Path(':memory:'), initialize=True)
        self.addCleanup(db.close)
        with db:
            for i in range(12):
                t, op = START+i*STEP, 100+i
                row = [t,op,op+2,op-1,op+1,10,t+STEP-1,1000,4,7,700,0]
                storage.save_bars(db,BTC,'5m',[row],NOW,source='websocket',received=NOW if i==0 else t+STEP+1)
        cfg = dict(ARGS,symbols=BTC,weights='1')
        actual = pf.query(db,cfg,NOW)['train']
        revised = pf.query(db,dict(cfg,mode='aligned'),NOW)['train']
        self.assertEqual((actual['count'],actual['unavailable'],revised['count']),(1,1,2))
        self.assertEqual(actual['trades'][0]['entryMs'],START+10*STEP)
