import json
import sqlite3
import unittest

import lab
import storage


BTC = 'BTCUSDT'
START = 1_735_689_600_000  # 2025-01-01 00:00 UTC
STEP = storage.WIDTH['5m']
END = START+storage.DAY
SPLIT = START+storage.DAY//2


class LabTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('''CREATE TABLE candles(symbol TEXT, frame TEXT, opened INTEGER, payload TEXT,
                           PRIMARY KEY(symbol,frame,opened)) WITHOUT ROWID''')

    def query(self, **extra):
        args = dict(symbol=BTC, frame='5m', days='1', strategy='trend', hold='1', oos='50', fee='0', slippage='0')
        result = lab.query(self.db, {**args, **extra}, END+100)
        json.dumps(result, allow_nan=False)
        return result

    def add(self, i, op=100, close=None, buy=500, base=START):
        t = base+i*STEP
        close = 100+i if close is None else close
        row = [t, op, max(op, close), min(op, close), close, 10, t+STEP-1, 1000, 10, buy/100, buy, 0]
        self.db.execute('INSERT OR REPLACE INTO candles VALUES(?,?,?,?)', (BTC, '5m', t, storage.encode(row)))

    def test_bounds_and_calendar(self):
        for args in [{}, {'symbol': None}, {'symbol':'BTC/USDT'}, {'invalid':'1'}, {'frame':'1m'},
                     {'strategy':'fit'}, {'hold':'49'}, {'hold':3}, {'days':'0'}, {'days':'91'},
                     {'oos':'10'}, {'slippage':'1.001'}, {'fee':'-1'}, {'fee':'101'}, {'fee':'NaN'},
                     {'fee':'1e3'}, {'start':'2025-01-01'}, {'start':'2024-01-01','end':'2025-01-01'},
                     {'start':'2025-01-01','end':'2025-01-01','days':'2'}, {'start':'2025-01-02','end':'2025-01-01'},
                     {'start':'2024-11-31','end':'2025-01-01'}, {'start':'2025-01-01','end':'2025-01-03'}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                lab.query(None, {'symbol':BTC, **args} if args else args, END)
        self.assertEqual(self.query(days='90')['expected'], 90*288)
        result = lab.query(None, dict(symbol=BTC, frame='1h', start='2025-01-01', end='2025-01-02'),
                           END+7*3600_000+12345)
        self.assertEqual((result['start'], result['expected'], result['missing']), (START, 31, 31))
        self.assertEqual(result['split'], START+21*3600_000)
        self.assertIsNone(result['test']['netPct'])
        self.assertFalse(result['train']['equity'])
        self.assertTrue(result['warnings'])

    def test_fill_next_open_not_signal_close_and_charge_each_leg(self):
        for i in range(7):
            self.add(i)
        self.add(7, 200, 180)
        self.add(8, 180, 220)
        for strategy, sign in [('trend',1), ('reversal',-1)]:
            result = self.query(strategy=strategy, hold='2', fee='5.25', slippage='2.75')['train']
            trade, = result['trades']
            self.assertEqual((trade['signalMs'], trade['entryMs'], trade['exitMs']),
                             (START+7*STEP-1, START+7*STEP, START+9*STEP-1))
            self.assertEqual((trade['entry'], trade['exit']), (200,220))
            self.assertEqual(trade['side'], 'long' if sign == 1 else 'short')
            self.assertAlmostEqual(result['grossPct'], sign*10)
            self.assertAlmostEqual(result['netPct'], sign*10-2.1*.08)
            self.assertAlmostEqual(result['benchmarkPct'], 10-2.1*.08)
            self.assertAlmostEqual(trade['netPct'], result['netPct'])

    def test_compounding_and_drawdown_use_closed_positions(self):
        for i in range(7):
            self.add(i)
        self.add(7, 100, 110)
        self.add(8, 110, 88)
        result = self.query()['train']
        self.assertEqual((result['count'], result['winPct']), (2, 50))
        self.assertAlmostEqual(result['netPct'], -12)
        self.assertAlmostEqual(result['drawdownPct'], 20)
        self.assertAlmostEqual(result['equity'][-1]['drawdownPct'], 20)
        self.assertLess(result['trades'][1]['exitMs'], result['trades'][0]['entryMs'])

    def test_decimal_midpoints_cannot_create_directional_hits(self):
        for i in range(14):
            t = START+i*STEP
            row = [t, '100.10','100.30','100.10','100.20', 10, t+STEP-1, 1000, 10, 5, 500, 0]
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)', (BTC,'5m',t,storage.encode(row)))
        position = self.query()['train']['factors'][1]
        self.assertEqual((position['n'], position['signals'], position['hitPct']), (7, 0, None))

    def test_equity_never_restarts_after_a_wipeout(self):
        for i in range(7):
            self.add(i)
        self.add(7, 100, 201)
        self.add(8, 201, 102)
        result = self.query(strategy='reversal')
        train = result['train']
        self.assertTrue(train['stopped'])
        self.assertEqual((train['count'], train['netPct'], train['drawdownPct']), (1,-100,100))
        self.assertEqual(train['factors'][0]['n'], 2)
        self.assertTrue(any('权益归零' in text for text in result['warnings']))

    def test_split_by_clock_with_independent_lookbacks_and_no_unclosed_bar(self):
        for i in range(8):
            self.add(i, base=SPLIT-8*STEP)
        for i in range(9):
            self.add(i, base=SPLIT)
        self.add(0, base=END)
        self.add(1, base=END)
        result = self.query(hold='2')
        self.assertEqual((result['bars'], result['split']), (17,SPLIT))
        self.assertEqual(result['train']['count'], 0)
        self.assertEqual(result['test']['count'], 1)
        self.assertEqual(result['test']['trades'][0]['entryMs'], SPLIT+7*STEP)
        self.db.execute('DELETE FROM candles WHERE opened<?', (SPLIT,))
        self.assertEqual(self.query(hold='2')['test'], result['test'])

    def test_gaps_and_invalid_candles_reset_warmup(self):
        for i in range(18):
            if i != 8:
                self.add(i)
        self.db.execute("UPDATE candles SET payload='[1,false]' WHERE opened=?", (START+7*STEP,))
        result = self.query(hold='2')['train']
        self.assertEqual((result['bars'], result['segments'], result['count']), (16,2,1))
        self.assertEqual(result['trades'][0]['entryMs'], START+16*STEP)
        self.assertEqual(result['factors'][0]['n'], 1)

    def test_factor_matches_forward_not_simultaneous_move(self):
        for i in range(14):
            self.add(i, close=101 if i%2 else 99, buy=0 if i%2 else 1000)
        result = self.query()['train']
        self.assertEqual(result['count'], 0)  # zero six-bar momentum, but valid factor pairs
        momentum, location, flow, volume = result['factors']
        self.assertEqual((momentum['n'],momentum['signals'],momentum['ic'],momentum['hitPct']), (7,0,None,None))
        self.assertAlmostEqual(flow['ic'], 1)
        self.assertEqual((flow['hitPct'], location['hitPct'], volume['hitPct']), (100,0,0))
        self.assertAlmostEqual(location['ic'], -1)
        self.assertIsNone(self.query(hold='2')['train']['factors'][2]['ic'])

    def test_readonly_and_summary_stays_exact_when_downsampling(self):
        base = END-6*storage.DAY
        for i in range(860):
            self.add(i, op=100, close=70 if i == 678 else 100+i/1000, base=base)
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        before = self.db.total_changes
        result = self.query(days='6')['train']
        self.assertEqual(before, self.db.total_changes)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(result['count'], 853)
        self.assertEqual(len(result['trades']), 100)
        self.assertLessEqual(len(result['equity']), lab.MAX_POINTS)
        self.assertEqual(result['equity'][0]['netPct'], 0)
        self.assertAlmostEqual(result['equity'][-1]['netPct'], result['netPct'])
        self.assertEqual(max(p['drawdownPct'] for p in result['equity']), result['drawdownPct'])
