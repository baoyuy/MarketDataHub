import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector
import storage
import workstation


BTC, ETH = 'BTCUSDT', 'ETHUSDT'
STEP, END = workstation.STEP, 20000 * storage.DAY
NOW = END+30_000


class WorkstationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def query(self, **args):
        result = workstation.query(self.db, self.root, {'hours':'1', **args}, NOW)
        json.dumps(result, allow_nan=False)
        return result

    def bars(self, symbol, offsets, *, frame='5m', price=100, move=1):
        for i in offsets:
            t = END - i*STEP
            bar = [t-STEP, price, 300, 10, price+(12-i)*move, 10, t-1, 2000 if not i else 1000,
                   20, 7, 1200 if not i else 600, 0]
            storage.save_bars(self.db, symbol, frame, [bar], NOW)

    def test_strict_bounded_query(self):
        for args in [{}, {'symbol':'BTC/USDT'}, {'symbol':BTC, 'hours':'2'}, {'symbol':BTC, 'x':''},
                     {'symbols':BTC, 'symbol':ETH}, {'symbols':f'{BTC},{BTC}'}, {'symbols':''},
                     {'symbols':','.join(f'X{i}USDT' for i in range(7))}]:
            with self.assertRaises(ValueError):
                self.query(**args)
        for args in [{'symbol':BTC}, {'symbols':ETH}]:
            self.assertTrue(workstation.query(None, self.root, args, NOW)['warnings'])
        points = self.query(symbol=BTC, hours='24')['points']
        self.assertEqual(len(points), 288)
        self.assertTrue(all(set(p) == {'t'} for p in points))

    def test_shared_grid_resets_flow_and_matches_exact_slots_only(self):
        self.bars(BTC, [3, 2, 0])
        self.bars(BTC, [2, 1], frame='spot_5m', move=0)
        storage.sample(self.db, BTC, 'topLongShortPositionRatio', END, {'longShortRatio':'1.3'})
        storage.sample(self.db, BTC, 'openInterestHist', END-STEP, {'sumOpenInterest':'1400'})
        storage.sample(self.db, BTC, 'openInterestHist', END, {'sumOpenInterest':'NaN'})
        storage.sample(self.db, BTC, 'fundingRate', END-STEP+1, {'fundingRate':'-0.001'})
        storage.sample(self.db, BTC, 'fundingRate', END+100, {'fundingRate':'0.002'})
        points = self.query(symbol=BTC)['points']
        self.assertEqual([p.get('cvd') for p in points[-4:]], [200, 400, None, 400])
        self.assertAlmostEqual(points[-3]['basis'], 10)
        self.assertNotIn('basis', points[-2])
        self.assertNotIn('basis', points[-1])
        self.assertEqual(points[-2]['oi'], 1400)
        self.assertNotIn('oi', points[-1])
        self.assertEqual(points[-1]['ratio'], 1.3)
        self.assertEqual(points[-1]['funding'], -.1)
        self.assertEqual(sum('funding' in p for p in points), 1)

    def test_depth_and_liquidation_use_completed_half_open_window(self):
        for t in (END-7_000, END-1_000, END):
            collector.stream_event(self.db, dict(symbol=BTC, kind='depth20', data=dict(
                E=t, u=t, s=BTC, b=[[100, 2]], a=[[101, 3]])), t)
        for t in (END-50, END):
            collector.stream_event(self.db, dict(symbol=BTC, kind='forceOrder', data=dict(
                E=t, o=dict(T=t, s=BTC, S='SELL', ap='100', z='2'))), t)
        point = self.query(symbol=BTC)['points'][-1]
        self.assertEqual((point['long'], point['short']), (200, 0))
        self.assertEqual((point['bid'], point['ask']), (200, 303))
        self.assertEqual(point['book']['t'], END-7_000)
        self.assertEqual(point['depthTime'], END-1_000)

    def test_comparison_endpoints_ratio_and_paired_samples(self):
        self.bars(BTC, range(13))
        self.bars(ETH, range(13), price=200, move=1)
        for i, value in [(12, 200), (0, 250)]:
            storage.sample(self.db, ETH, 'openInterestHist', END-i*STEP, {'sumOpenInterest':value})
        storage.sample(self.db, ETH, 'fundingRate', END, {'fundingRate':'0.0001'})
        with patch.object(workstation.research, '_liquidations', side_effect=AssertionError):
            btc, eth = self.query(symbols=BTC+','+ETH)['pairs']
        self.assertAlmostEqual(btc['change'], 12)
        self.assertAlmostEqual(eth['relative'], -6)
        self.assertEqual(eth['oiChange'], 25)
        self.assertEqual(eth['funding'], .01)
        self.assertEqual((eth['sampleSize'], eth['net'], eth['volumeRatio']), (11, 2600, 2))
        self.assertGreater(eth['correlation'], .99)

    def test_holes_do_not_bridge_or_rebase_comparisons(self):
        self.bars(BTC, range(12), move=0)
        self.bars(ETH, [i for i in range(11) if i != 5])
        btc, eth = self.query(symbols=BTC+','+ETH)['pairs']
        self.assertEqual(eth['sampleSize'], 8)
        self.assertTrue(all(item is None for item in eth['curve']))
        for key in ('change', 'net', 'relative', 'correlation', 'volumeRatio', 'oiChange', 'funding'):
            self.assertIsNone(eth[key])
        self.assertIsNone(btc['correlation'])
        self.assertIsNone(btc['volumeRatio'])
