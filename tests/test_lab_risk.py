import hashlib
import json
import math
import sqlite3
import statistics
import unittest

import lab
import lab_risk


CONFIG = dict(symbol='BTCUSDT', start=100, end=10000, funding='observed')


def bar(t, high=100, low=100, close=100):
    return lab.Bar(t, 100, high, low, close, None, None)


def window(*closes):
    return [bar(i, max(x, 100), min(x, 100), x) for i, x in enumerate(closes)]


UP = window(94, 95, 96, 97, 98, 99, 100)
DOWN = window(106, 105, 104, 103, 102, 101, 100)
CHOP = window(99, 104, 99, 101, 98, 101, 100)


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('''CREATE TABLE series(symbol TEXT, name TEXT, observed INTEGER, payload TEXT,
                           PRIMARY KEY(symbol,name,observed)) WITHOUT ROWID''')

    def insert(self, ts, payload, name='fundingRate', symbol='BTCUSDT'):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        self.db.execute('INSERT INTO series VALUES(?,?,?,?)', (symbol, name, ts, raw))

    def load(self, funding='observed'):
        digest = hashlib.sha256()
        data = lab_risk.load(self.db, dict(CONFIG, funding=funding), digest)
        return data, digest.hexdigest()

    def test_open_excluded_close_included_and_cash_flow_uses_settlement_mark(self):
        self.insert(300, dict(fundingTime=300, fundingRate='-.002', markPrice='90'))
        self.insert(100, dict(fundingRate='0.99', markPrice='100'))
        self.insert(101, dict(symbol='BTCUSDT', fundingRate='0.01', markPrice='120'))
        self.insert(301, dict(fundingRate='-0.99', markPrice='100'))
        self.insert(302, dict(fundingRate='0', markPrice='100'))
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        data, _ = self.load()
        self.assertTrue(self.db.in_transaction)
        fees = data.cost(100, 300, 100)
        self.assertEqual((fees['observed'], fees['applied'], fees['state']), (2, 2, 'observed'))
        self.assertAlmostEqual(fees['longCost'], .0102)
        zero = data.cost(301, 302, 100)
        self.assertEqual((zero['applied'], zero['longCost'], zero['state']), (1, 0, 'observed'))
        self.assertEqual(data.cost(302, 303, 100)['state'], 'unknown')

    def test_partial_invalid_missing_and_unknown_never_substitute_marks(self):
        self.insert(101, dict(fundingRate='.01', markPrice=120))
        self.insert(102, dict(fundingRate='.02'))
        self.insert(103, dict(fundingRate='.03', markPrice=''))
        bad = ['{', '[]', 'x'*4097, dict(fundingRate='.02', markPrice=100, text='x'*4097),
               dict(fundingRate='inf', markPrice=100),
               dict(fundingRate=True, markPrice=100), dict(fundingRate=.03, markPrice='0'),
               dict(fundingRate=.01, markPrice='NaN'), dict(fundingRate=.01, markPrice=120, symbol='OTHER'),
               dict(fundingRate=.02, markPrice=120, fundingTime=0)]
        for i, value in enumerate(bad):
            self.insert(104+i, value)
        data, _ = self.load()
        fees = data.cost(100, 200, 100)
        self.assertEqual((fees['state'], fees['applied'], fees['missingMark'], fees['invalid']),
                         ('partial', 1, 2, len(bad)))
        self.assertAlmostEqual(fees['longCost'], .012)
        self.assertEqual(data.cost(101, 200, 100)['state'], 'unknown')
        risk = lab_risk.Risk()
        trade = risk.add(UP, [bar(100)], -1, .012, 1, 0, fees)
        self.assertEqual((trade['fundingState'], trade['fundingApplied']), ('partial', 1))
        self.assertAlmostEqual(trade['fundingPct'], -1.2)
        self.assertAlmostEqual(risk.summary()['funding']['costPct'], -1.2)

    def test_off_missing_table_and_no_database(self):
        self.db.execute('DROP TABLE series')
        for db in (None, self.db):
            for mode, state in (('observed', 'unknown'), ('off', 'off')):
                risk = lab_risk.Risk(mode)
                empty = risk.summary()
                self.assertIsNone(empty['maxMaePct'])
                self.assertIsNone(empty['profitFactor'])
                self.assertEqual(empty['funding']['state'], state)
                data = lab_risk.load(db, dict(CONFIG, funding=mode), hashlib.sha256())
                detail = data.cost(100, 200, 100)
                trade = risk.add(UP, [bar(100)], 1, 0, 1, 0, detail)
                self.assertEqual(trade['fundingState'], state)
                self.assertIsNone(trade['fundingPct'])
                self.assertIsNone(risk.summary()['funding']['costPct'])
                self.assertEqual(risk.summary()['funding']['unknownTrades'], int(mode == 'observed'))

    def test_fingerprint_tracks_only_selected_inputs_and_mode(self):
        _, empty = self.load()
        _, off = self.load('off')
        self.assertNotEqual(off, empty)
        row = dict(fundingRate='0.01', markPrice='100')
        self.insert(99, row)
        self.insert(10000, row)
        self.insert(201, row, symbol='OTHER')
        self.insert(202, row, name='openInterest')
        self.assertEqual(self.load()[1], empty)
        self.insert(300, row)
        self.insert(200, dict(fundingRate='.03', markPrice='120'))
        _, digest = self.load()
        self.assertNotEqual(digest, empty)
        self.db.execute('UPDATE series SET payload=? WHERE observed=300', (json.dumps(dict(markPrice=100, fundingRate=.01)),))
        self.assertEqual(self.load()[1], digest)
        self.db.execute('UPDATE series SET payload=? WHERE observed=300', (json.dumps(dict(row, markPrice=101)),))
        self.assertNotEqual(self.load()[1], digest)
        self.assertEqual(self.load('off')[1], off)

    def test_funding_overflow_is_explicit_not_truncated(self):
        self.db.executemany("INSERT INTO series VALUES('BTCUSDT','fundingRate',?,'{}')",
                            [(100+i,) for i in range(lab_risk.MAX_SETTLEMENTS+1)])
        with self.assertRaisesRegex(ValueError, '资金费记录'):
            self.load()
        self.assertEqual(self.load('off')[0].cost(100, 500, 100)['state'], 'off')

    def test_excursions_do_not_infer_the_order_of_the_high_and_low(self):
        data, _ = self.load('off')
        fees = data.cost(100, 200, 100)
        for direction, expected in ((1, (20, 12)), (-1, (12, 20))):
            risk = lab_risk.Risk('off')
            trade = risk.add(UP, [bar(100, 112, 80, 105)], direction, .05*direction, 1, 0, fees)
            self.assertEqual((trade['maePct'], trade['mfePct']), expected)
            self.assertAlmostEqual(trade['intratradeDrawdownPct'], expected[0])
            self.assertEqual(trade['regime'], '上行趋势')
            self.assertAlmostEqual(risk.summary()['intratradeDrawdownPct'], expected[0])
        loss = risk.add(DOWN, [bar(200, 225)], -1, -1.25, .95, 0, fees)
        self.assertEqual(loss['maePct'], 125)
        self.assertEqual(loss['intratradeDrawdownPct'], 100)
        self.assertAlmostEqual(risk.summary()['regimes'][1]['netPct'], -95)

    def test_open_cost_and_previously_observed_charges_only_at_extreme(self):
        self.insert(150, dict(fundingRate=.01, markPrice=100))
        self.insert(250, dict(fundingRate=.05, markPrice=100))
        data, _ = self.load()
        risk = lab_risk.Risk()
        detail = data.cost(100, 299, 100)
        trade = risk.add(UP, [bar(100), bar(200, 110, 80, 110)], 1, .0379, 1, .001, detail)
        self.assertAlmostEqual(trade['intratradeDrawdownPct'], 21.1)
        self.assertAlmostEqual(trade['fundingPct'], 6)
        second = risk.add(DOWN, [bar(300)], 1, -.002, 1.0379, .001, data.cost(300, 399, 100))
        self.assertAlmostEqual(second['intratradeDrawdownPct'], .2)
        fees = risk.summary()['funding']
        self.assertEqual((fees['state'], fees['applied'], fees['unknownTrades']), ('partial', 2, 1))
        self.assertAlmostEqual(fees['costPct'], 6)

    def test_equity_weighted_funding_and_realized_profit_factor(self):
        self.insert(150, dict(fundingRate=.01, markPrice=100))
        self.insert(250, dict(fundingRate=.01, markPrice=100))
        data, _ = self.load()
        risk = lab_risk.Risk()
        risk.add(UP, [bar(100, 111, 100, 111)], 1, .1, 1, 0, data.cost(100, 199, 100))
        risk.add(DOWN, [bar(200, 121, 100, 121)], -1, -.2, 1.1, 0, data.cost(200, 299, 100))
        summary = risk.summary()
        self.assertAlmostEqual(summary['funding']['costPct'], -.1)
        self.assertEqual(summary['funding']['state'], 'observed')
        self.assertAlmostEqual(summary['profitFactor'], .1/.22)
        self.assertAlmostEqual(sum(row['netPct'] for row in summary['regimes']), -12)
        self.assertIsNone(summary['sharpe'])
        self.assertIsNone(summary['sortino'])

    def test_ratios_regimes_and_reset_on_flat(self):
        fees = self.load('off')[0].cost(100, 200, 100)
        for returns in ((.1, -.2, -.3, 0, -.1, .2), (.1,)*6, (-.1,)*6, (0,)*6):
            risk = lab_risk.Risk('off')
            equity = 1.0
            for r in returns:
                close = 100*(1+r)
                risk.add(CHOP, [bar(100, max(100, close), min(100, close), close)], 1, r, equity, 0, fees)
                equity *= 1+r
            summary = risk.summary()
            json.dumps(summary, allow_nan=False)
            regime, = summary['regimes']
            self.assertEqual(regime['name'], '震荡')
            self.assertAlmostEqual(regime['netPct'], 100*(equity-1))
            if min(returns) != max(returns):
                self.assertAlmostEqual(summary['sharpe'], statistics.mean(returns)/statistics.stdev(returns))
                self.assertAlmostEqual(summary['sortino'], statistics.mean(returns)/math.sqrt(.14/6))
                self.assertEqual(summary['maxLossStreak'], 2)
            else:
                self.assertIsNone(summary['sharpe'])
                if returns[0] < 0:
                    self.assertEqual(summary['maxLossStreak'], 6)
                    self.assertAlmostEqual(summary['sortino'], -1)
                else:
                    self.assertIsNone(summary['profitFactor'])
                    self.assertIsNone(summary['sortino'])
