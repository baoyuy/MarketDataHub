import hashlib
import json
import math
import sqlite3
import unittest
from pathlib import Path

import lab
import lab_factors
import storage
from lab_inputs import Bar


START = 1_735_689_600_000
STEP = storage.WIDTH['5m']
ETH = 'ETHUSDT'
SIGNAL = START+6*STEP
END = SIGNAL+STEP


def bars(step=STEP):
    return [Bar(START+i*step, 100, 120, 90, 100+i, 100*i, .5) for i in range(7)]


class FactorTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE series(symbol TEXT,name TEXT,observed INTEGER,payload TEXT,
                                PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID;
            CREATE TABLE series_receipts(symbol TEXT,name TEXT,observed INTEGER,received INTEGER,
                                         PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID;
            CREATE TABLE alert_tape(id INTEGER PRIMARY KEY,kind TEXT,symbol TEXT,market TEXT,
                                    stamp INTEGER,side TEXT,value REAL);
        ''')

    def add(self, name, stamp, symbol=ETH, received=None, **fields):
        self.db.execute('INSERT INTO series VALUES(?,?,?,?)', (symbol, name, stamp, json.dumps(fields)))
        if received is not None:
            self.db.execute('INSERT INTO series_receipts VALUES(?,?,?,?)', (symbol, name, stamp, received))

    def candle_tables(self):
        self.db.executescript('''
            CREATE TABLE candles(symbol TEXT,frame TEXT,opened INTEGER,payload TEXT,
                                PRIMARY KEY(symbol,frame,opened)) WITHOUT ROWID;
            CREATE TABLE candle_revisions(symbol TEXT,frame TEXT,opened INTEGER,revision INTEGER,
                    received INTEGER,source TEXT,previous TEXT,
                    PRIMARY KEY(symbol,frame,opened,revision)) WITHOUT ROWID;
        ''')

    def candle(self, symbol, frame, opened, close, received=None, op=None):
        step = storage.WIDTH[frame.removeprefix('spot_')]
        op = close if op is None else op
        row = [opened, op, max(op, close), min(op, close), close, 1, opened+step-1]
        self.db.execute('INSERT INTO candles VALUES(?,?,?,?)', (symbol, frame, opened, json.dumps(row)))
        if received is not None:
            self.db.execute("INSERT INTO candle_revisions VALUES(?,?,?,0,?,'rest',NULL)",
                            (symbol, frame, opened, received))

    def load(self, mode='latest', frame='5m', symbol=ETH, days=1):
        digest = hashlib.sha256()
        config = dict(mode=mode, frame=frame, symbol=symbol, step=storage.WIDTH[frame], start=START,
                      end=START+days*storage.DAY)
        ctx = lab_factors.load(self.db, config, digest)
        return ctx, digest.hexdigest()

    def test_terminal_ticks_no_forward_fill_and_late_cutoff_not_later_event(self):
        for stamp, oi in [(SIGNAL-STEP, 200), (SIGNAL, 210), (END, 9999)]:
            self.add('openInterestHist', stamp, timestamp=stamp, sumOpenInterest=str(oi))
        self.add('globalLongShortAccountRatio', SIGNAL, longShortRatio=1.25)
        self.add('topLongShortAccountRatio', SIGNAL-STEP, longShortRatio=.3)
        self.add('topLongShortPositionRatio', SIGNAL, longShortRatio=.75)
        self.add('depth', END-5000, time=END-4995, bids='300', asks='100')
        self.add('depth', END, time=END+1, bids='1', asks='100')
        ctx, _ = self.load('aligned')
        values = ctx.values(bars(), END+STEP, START)
        self.assertEqual(tuple(values), lab_factors.NAMES)
        self.assertEqual(values['持仓量变化率'], .05)
        self.assertEqual(values['全市场账户比偏离'], .25)
        self.assertIsNone(values['大户账户比偏离'])
        self.assertEqual(values['大户持仓比偏离'], -.25)
        self.assertEqual(values['盘口失衡'], .5)
        self.assertIsNone(values['强平快照净额'])
        self.assertIsNone(values['期现基差率'])

    def test_asof_requires_current_value_receipt_strictly_before_cutoff(self):
        self.add('openInterestHist', SIGNAL-STEP, received=SIGNAL, sumOpenInterest=100)
        self.add('openInterestHist', SIGNAL, received=END, sumOpenInterest=90)
        self.add('globalLongShortAccountRatio', SIGNAL, longShortRatio=2)
        self.add('topLongShortAccountRatio', SIGNAL, received=END-1, longShortRatio=1)
        self.add('topLongShortPositionRatio', SIGNAL, received=SIGNAL//1000, longShortRatio=1.7)
        self.add('depth', END-5000, received=END+5, time=END-1, bids=300, asks=100)
        ctx, _ = self.load('asof')
        values = ctx.values(bars(), END, START)
        self.assertIsNone(values['持仓量变化率'])
        self.assertIsNone(values['全市场账户比偏离'])
        self.assertEqual(values['大户账户比偏离'], 0)
        self.assertIsNone(values['大户持仓比偏离'])
        self.assertIsNone(values['盘口失衡'])
        later = ctx.values(bars(), END+6, START)
        self.assertEqual(later['持仓量变化率'], -.1)
        self.assertEqual(later['盘口失衡'], .5)
        self.db.execute('DROP TABLE series_receipts')
        ctx, _ = self.load('asof')
        self.assertIsNone(ctx.values(bars(), END+6, START)['盘口失衡'])
        ctx, _ = self.load()
        self.assertEqual(ctx.values(bars(), END, START)['全市场账户比偏离'], 1)

    def test_archived_terminal_depth_and_liquidations_use_actual_receipts_once(self):
        db = storage.database(Path(':memory:'), initialize=True)
        self.addCleanup(db.close)
        self.db = db
        with db:
            db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (ETH,END-60000,END+1,END-500,300,100,80,50,.325,1.5))
            db.execute('INSERT INTO warehouse_force VALUES(?,?,?,?,?,?)',(ETH,SIGNAL,END+1,100,250,2))
            db.execute("INSERT INTO alert_tape VALUES(NULL,'liquidation',?,'futures',?,'short',125,2,250,'demo')",(ETH,SIGNAL))
        ctx, _ = self.load('asof')
        for name,value in [('盘口失衡',.5),('强平快照净额',150)]:
            self.assertIsNone(ctx.values(bars(), END+1, START)[name])
            self.assertEqual(ctx.values(bars(), END+2, START)[name],value)
        self.assertEqual(ctx.coverage(START,END)['depth'],dict(count=1,first=SIGNAL,last=SIGNAL))
        ctx, _ = self.load('latest')
        self.assertEqual(ctx.values(bars(), END, START)['强平快照净额'],150)

    def test_funding_only_on_settlement_and_within_continuous_sample(self):
        # Use actual settlement millisecond offsets, not clock-rounded timestamps.
        for stamp, rate in [(START+1, '.001'), (SIGNAL+57, '-.002'), (END, '1')]:
            self.add('fundingRate', stamp, received=stamp+1, fundingTime=stamp, fundingRate=rate)
        ctx, _ = self.load('asof')
        self.assertAlmostEqual(ctx.values(bars(), END, START)['结算费率偏离'], -.003)
        # A new sample beginning just after the previous settlement cannot reuse it.
        self.db.execute("DELETE FROM series WHERE observed=?", (END,))
        self.add('fundingRate', END+20, fundingTime=END+20, fundingRate=.01)
        shifted = [bar._replace(t=bar.t+STEP) for bar in bars()]
        ctx, _ = self.load()
        self.assertAlmostEqual(ctx.values(shifted, END+STEP, START+STEP)['结算费率偏离'], .012)
        self.db.execute('DELETE FROM series WHERE observed=?', (SIGNAL+57,))
        ctx, _ = self.load()
        self.assertIsNone(ctx.values(shifted, END+STEP, START+STEP)['结算费率偏离'])
        self.assertIsNone(ctx.values(bars(), END, START)['结算费率偏离'])

    def test_funding_invalid_record_breaks_comparison_and_excess_is_bounded(self):
        self.add('fundingRate', START, fundingRate=0)
        self.add('fundingRate', SIGNAL-STEP, fundingRate='NaN')
        self.add('fundingRate', SIGNAL, fundingRate=.001)
        ctx, _ = self.load()
        self.assertIsNone(ctx.values(bars(), END, START)['结算费率偏离'])
        self.db.executemany("INSERT INTO series VALUES(?,'fundingRate',?,'{}')",
                            ((ETH, START+i) for i in range(1, 4095)))
        with self.assertRaisesRegex(ValueError, '结算费率'):
            self.load()

    def test_missing_invalid_and_oversize_are_not_zero(self):
        self.add('openInterestHist', SIGNAL-STEP, sumOpenInterest=0)
        self.add('openInterestHist', SIGNAL, sumOpenInterest='200')
        self.add('globalLongShortAccountRatio', SIGNAL, timestamp=END, longShortRatio=2)
        self.add('topLongShortAccountRatio', SIGNAL, longShortRatio=True)
        self.add('topLongShortPositionRatio', SIGNAL, longShortRatio=1, text='a'*5000)
        self.add('depth', END-5000, time=END, bids=10, asks=10)
        self.add('fundingRate', SIGNAL, fundingRate='NaN')
        ctx, _ = self.load()
        window = bars()
        window[2] = window[2]._replace(flow=None)
        values = ctx.values(window, END, START)
        self.assertEqual([key for key, val in values.items() if val is not None], ['6 根波动率'])
        self.assertTrue(math.isfinite(values['6 根波动率']))
        window[2] = window[2]._replace(t=START)
        self.assertFalse(any(ctx.values(window, END, START).values()))

    def test_cvd_and_population_volatility_without_auxiliary_tables(self):
        ctx = lab_factors.load(None, dict(symbol=ETH, step=STEP, mode='latest'), hashlib.sha256())
        window = bars()
        window[0] = window[0]._replace(flow=None, quote=None)
        values = ctx.values(window, END, START)
        self.assertEqual(values['6 根 CVD'], 1050)
        moves = [1/(100+i) for i in range(6)]
        sigma = math.sqrt(sum((v-sum(moves)/6)**2 for v in moves)/6)
        self.assertAlmostEqual(values['6 根波动率'], sigma)
        self.assertIsNone(values['BTC 收益相关'])
        self.assertFalse(any(ctx.values(window, END-1, START).values()))
        self.assertFalse(any(ctx.values(window, END, START+STEP).values()))

    def test_liquidation_snapshot_net_signed_and_no_asof_claim(self):
        self.db.executemany('INSERT INTO alert_tape VALUES(NULL,?,?,?,?,?,?)', [
            ('liquidation', ETH, 'futures', SIGNAL, 'short', 250),
            ('liquidation', ETH, 'futures', END-1, 'long', 100),
            ('liquidation', ETH, 'futures', END, 'long', 150),
            ('trade', ETH, 'futures', END-1, 'short', 400),
            ('liquidation', 'BTCUSDT', 'futures', END-1, 'short', 500),
            ('liquidation', ETH, 'spot', END-1, 'short', 600),
        ])
        ctx, _ = self.load()
        self.assertEqual(ctx.values(bars(), END+STEP, START)['强平快照净额'], 150)
        ctx, _ = self.load('asof')
        self.assertIsNone(ctx.values(bars(), END+STEP, START)['强平快照净额'])

    def test_long_frame_uses_terminal_grid_and_symbol_depth_cadence(self):
        symbol = 'ADAUSDT'
        hour = storage.WIDTH['1h']
        close = START+7*hour
        for stamp, oi in [(close-hour-STEP, 200), (close-hour, 999), (close-STEP, 220), (close, 1)]:
            self.add('openInterestHist', stamp, symbol, sumOpenInterest=oi)
        self.add('depth', close-15000, symbol, time=close-14000, bids=30, asks=50)
        self.add('depth', close-5000, symbol, time=close-1000, bids=50, asks=30)
        ctx, _ = self.load(frame='1h', symbol=symbol)
        values = ctx.values(bars(hour), close, START)
        self.assertEqual(values['持仓量变化率'], .1)
        self.assertEqual(values['盘口失衡'], -.25)

    def test_btc_requires_whole_window_and_spot_must_share_end(self):
        self.candle_tables()
        hour = storage.WIDTH['1h']
        close = START+7*hour
        for item in bars(hour):
            self.candle('BTCUSDT', '1h', item.t, item.close*10, item.t+hour+15)
        self.candle(ETH, 'spot_5m', close-2*STEP, 90, close-STEP+1)
        self.candle(ETH, 'spot_5m', close-STEP, 100, close+20)
        self.candle(ETH, 'spot_5m', close, 150, close+STEP+1)
        ctx, _ = self.load('asof', '1h')
        values = ctx.values(bars(hour), close+15, START)
        self.assertIsNone(values['BTC 收益相关'])
        self.assertIsNone(values['期现基差率'])
        values = ctx.values(bars(hour), close+21, START)
        self.assertAlmostEqual(values['BTC 收益相关'], 1)
        self.assertEqual(values['期现基差率'], .06)
        self.db.execute('DELETE FROM candles WHERE opened IN (?,?)', (START+2*hour, close-STEP))
        ctx, _ = self.load('latest', '1h')
        values = ctx.values(bars(hour), close+STEP, START)
        self.assertIsNone(values['BTC 收益相关'])
        self.assertIsNone(values['期现基差率'])

    def test_auxiliary_revision_after_cutoff_does_not_replace_known_spot_close(self):
        self.candle_tables()
        self.candle(ETH, 'spot_5m', SIGNAL, 200, END+1)
        old = json.dumps([SIGNAL, 100, 100, 100, 100, 1, END-1])
        self.db.execute("INSERT INTO candle_revisions VALUES(?,?,?,1,?,'rest-repair',?)",
                        (ETH, 'spot_5m', SIGNAL, END+100, old))
        ctx, _ = self.load('asof')
        self.assertEqual(ctx.values(bars(), END+100, START)['期现基差率'], .06)
        self.assertEqual(ctx.values(bars(), END+101, START)['期现基差率'], -.47)
        self.db.execute('DROP TABLE candle_revisions')
        ctx, _ = self.load('asof')
        self.assertIsNone(ctx.values(bars(), END+101, START)['期现基差率'])

    def test_legacy_candles_only_keep_market_features_and_hide_missing_evidence(self):
        self.candle_tables()
        self.db.executescript('DROP TABLE alert_tape; DROP TABLE series; DROP TABLE series_receipts; '
                              'DROP TABLE candle_revisions;')
        self.candle(ETH, 'spot_5m', SIGNAL, 100)
        ctx, _ = self.load()
        values = ctx.values(bars(), END, START)
        self.assertEqual(values['期现基差率'], .06)
        self.assertIsNone(values['持仓量变化率'])
        ctx, _ = self.load('asof')
        self.assertIsNone(ctx.values(bars(), END, START)['期现基差率'])

    def test_btc_is_not_its_own_reference_and_no_constant_series_correlation(self):
        self.candle_tables()
        for item in bars():
            self.candle('BTCUSDT', '5m', item.t, 100)
        ctx, _ = self.load(symbol='BTCUSDT')
        self.assertIsNone(ctx.btc)
        ctx, _ = self.load()
        values = ctx.values(bars(), END, START)
        self.assertIsNone(values['BTC 收益相关'])
        flat = [item._replace(close=100) for item in bars()]
        self.assertEqual(ctx.values(flat, END, START)['6 根波动率'], 0)

    def test_fingerprint_excludes_unrelated_rows_tracks_observations_and_receipts(self):
        self.add('openInterestHist', SIGNAL, received=END-1, sumOpenInterest=120)
        _, first = self.load('asof')
        self.add('openInterestHist', SIGNAL, 'BTCUSDT', received=END-1, sumOpenInterest=99)
        self.add('depth', END-10000, time=END-9999, received=END-1, bids=1, asks=1)
        self.add('fundingRate', START+storage.DAY, received=END, fundingRate=.01)
        self.assertEqual(first, self.load('asof')[1])
        _, latest = self.load()
        self.db.execute('UPDATE series_receipts SET received=? WHERE symbol=?', (END, ETH))
        self.assertNotEqual(first, self.load('asof')[1])
        self.assertEqual(latest, self.load()[1])
        self.db.execute('UPDATE series SET payload=? WHERE name=?', ('{"sumOpenInterest":99}', 'openInterestHist'))
        self.assertNotEqual(latest, self.load()[1])

    def test_full_window_readonly_batched_and_leaves_snapshot_open(self):
        last = START+90*storage.DAY-5000
        for stamp in (START+STEP-5000, START+513*STEP-5000, last):
            self.add('depth', stamp, time=stamp+1, bids=1, asks=2)
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        changes = self.db.total_changes
        ctx, _ = self.load(days=90)
        self.assertEqual(self.db.total_changes, changes)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(len(ctx.series['depth']), 3)
        self.assertIn(last, ctx.series['depth'])

    def test_lab_pairs_lagged_future_returns_and_skips_only_the_unavailable_factor(self):
        self.candle_tables()
        for i in range(17):
            t = START+i*STEP
            self.candle(ETH, '5m', t, 101 if i%2 else 99, t+STEP+5, op=100)
            self.add('globalLongShortAccountRatio', t, longShortRatio=1.5 if i%2 else .5,
                     received=t+2*STEP-(i != 6))
        self.db.commit()
        for mode, expected in [('asof', 8), ('aligned', 9)]:
            report = lab.query(self.db, dict(symbol=ETH, mode=mode, days='1', hold='1'), START+storage.DAY)
            extra = {row['name']: row for row in report['train']['extraFactors']}
            ratio = extra['全市场账户比偏离']
            self.assertEqual((report['train']['candidates'], ratio['n'], ratio['hitPct']), (9, expected, 100))
            self.assertAlmostEqual(ratio['ic'], 1)
            self.assertEqual(extra['6 根波动率']['n'], 9)
            self.assertIsNone(extra['6 根波动率']['hitPct'])
            self.assertIsNone(extra['BTC 收益相关']['signals'])
