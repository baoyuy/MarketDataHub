import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import experiments
import lab
import storage


BTC = 'BTCUSDT'
START = 1_735_689_600_000
END = START+storage.DAY
STEP = storage.WIDTH['5m']
ARGS = dict(symbol=BTC, frame='5m', days='1', strategy='trend', hold='1', oos='50', fee='0', slippage='0')


def payload(result):
    return {key: result[key] for key in ('args', 'asOf', 'fingerprint')}


class ExperimentsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = storage.database(Path(folder.name)/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def bar(self, i, close=None, received=None):
        t = START+i*STEP
        price = 100+i if close is None else close
        row = [t, 100, max(101, price), min(99, price), price, 10, t+STEP-1, 1000, 3, 5, 500, 0]
        storage.save_bars(self.db, BTC, '5m', [row], END, received=received or t+STEP+300, source='websocket')

    def query(self, mode='asof', **options):
        result = lab.query(self.db, dict(ARGS, mode=mode, **options), END+10)
        json.dumps(result, allow_nan=False)
        return result

    def test_an_unrelated_archive_partition_does_not_invalidate_an_experiment(self):
        with self.db:
            self.db.execute('UPDATE warehouse_state SET seed=NULL')
            for i in range(12):
                self.bar(i)
        run = self.query()
        with self.db:
            self.db.execute("INSERT INTO warehouse_groups(day,market,kind,horizon) VALUES('2020-01-01','spot','aggTrade',1)")
        checked, _ = experiments.verify(self.db,payload(run),END+100)
        self.assertNotEqual(run['warehouseState'],checked['warehouseState'])
        self.assertEqual(checked['fingerprint'],run['fingerprint'])

    def test_point_in_time_uses_previous_payload_and_strict_receipt_cutoff(self):
        for i in range(9):
            self.bar(i)
        self.bar(6, 80, START+8*STEP)  # revision exactly at the simulated entry
        self.bar(6, 70, END)
        strict, = self.query()['train']['trades']
        delayed, = self.query('aligned')['train']['trades']
        self.assertEqual((strict['entryMs'], strict['knownMs']), (START+8*STEP, START+7*STEP+300))
        self.assertEqual((strict['side'], delayed['side']), ('long','short'))
        self.assertEqual(strict['entryMs'], delayed['entryMs'])
        self.assertAlmostEqual(strict['netPct'], -delayed['netPct'])
        self.assertEqual(self.query('latest')['train']['trades'][-1]['entryMs'], START+7*STEP)

    def test_delayed_grid_does_not_shift_with_a_future_backfill(self):
        for i in range(1,19):
            self.bar(i)
        first = self.query(hold='3')['train']
        self.assertGreater(first['count'], 0)
        self.bar(0, received=END)
        second = self.query(hold='3')['train']
        self.assertEqual(first['trades'], second['trades'])
        self.assertEqual(second['skipped'], 1)
        # Aligned can additionally use the backfilled first signal; all
        # remaining entry times must still match despite different equity.
        aligned = self.query('aligned',hold='3')['train']
        self.assertEqual([t['entryMs'] for t in aligned['trades']], [START+i*STEP for i in (14,11,8)])
        self.assertEqual([t['entryMs'] for t in second['trades']], [START+i*STEP for i in (14,11)])

    def test_legacy_or_out_of_order_writes_do_not_create_proof(self):
        for i in range(10):
            self.bar(i)
        baseline = self.query()
        t = START
        old = self.db.execute('SELECT payload FROM candles WHERE opened=?', (t,)).fetchone()[0]
        for raw in ('[]',old):
            self.db.execute('UPDATE candles SET payload=? WHERE opened=?', (raw,t))
        result = self.query()
        self.assertNotEqual(result['fingerprint'], baseline['fingerprint'])
        self.assertEqual(result['train']['skipped'], 1)
        with self.assertRaisesRegex(ValueError,'变化'):
            experiments.verify(self.db, payload(baseline), END+100)
        self.bar(1, 95, START+2*STEP+5)
        self.assertEqual(self.query()['train']['skipped'], 2)
        self.db.execute('DELETE FROM candle_revisions')
        self.assertEqual(self.query()['train']['count'], 0)
        self.assertEqual(self.query('latest')['train']['count'], 3)

    def test_funding_charged_once_with_signed_benchmark_and_no_guessing(self):
        for i in range(9):
            self.bar(i)
        ts = START+8*STEP+10
        storage.sample(self.db, BTC, 'fundingRate', ts, dict(fundingTime=ts, fundingRate='0.01', markPrice='200'))
        long = self.query(funding='observed')['train']
        short = self.query(funding='observed', strategy='reversal')['train']
        self.assertAlmostEqual(long['netPct'], 6)
        self.assertAlmostEqual(short['netPct'], -6)
        self.assertAlmostEqual(short['benchmarkPct'], 6)
        self.assertAlmostEqual(short['trades'][0]['fundingPct'], -2)
        self.assertEqual(long['risk']['funding']['applied'], 1)
        self.assertAlmostEqual(self.query()['train']['netPct'], 8)

    def test_series_receipt_survives_duplicates_but_not_rollbacks_or_expiry(self):
        key = BTC, 'openInterestHist', START
        get = lambda: self.db.execute('SELECT received FROM series_receipts').fetchone()
        with patch('storage.now_ms', return_value=START+1):
            storage.sample(self.db,*key,dict(sumOpenInterest='10'))
        with patch('storage.now_ms', return_value=START+4):
            storage.sample(self.db,*key,dict(sumOpenInterest='10'))
            self.assertEqual(get(), (START+1,))
            storage.sample(self.db,*key,dict(sumOpenInterest='15'))
            self.assertEqual(get(), (START+4,))
        self.db.execute("UPDATE series SET payload='{}'")
        self.assertIsNone(get())
        storage.sample(self.db,*key,dict(sumOpenInterest='25'))
        self.db.execute('INSERT OR REPLACE INTO series VALUES(?,?,?,?)', (*key,'{}'))
        self.assertIsNone(get())
        storage.sample(self.db,*key,dict(sumOpenInterest='35'))
        self.db.execute('DELETE FROM series')
        self.assertIsNone(get())

    def test_walk_expands_by_time_with_independent_lookbacks(self):
        for i in range(288):
            self.bar(i, 100+i/100)
        result = self.query()
        self.assertEqual(len(result['walkForward']),3)
        for i, fold in enumerate(result['walkForward']):
            train, test = fold['train'], fold['test']
            self.assertEqual(train['start'], START)
            self.assertEqual(train['end'], test['start'])
            self.assertEqual(test['start'], START+(144+48*i)*STEP)
            self.assertEqual(test['end'], test['start']+48*STEP)
            self.assertEqual(test['count'], 48-8)
        self.assertEqual(result['train']['netPct'], result['walkForward'][0]['train']['netPct'])
        self.assertEqual(len(result['test']['extraFactors']), 11)
        self.assertIsNone(result['test']['extraFactors'][-1]['hitPct'])

    def test_exact_snapshot_retries_capacity_and_reopening_after_revision(self):
        for i in range(10):
            self.bar(i)
        first = self.query()
        fixed = dict(first['args'], start='2025-01-01', end='2025-01-01')
        del fixed['days']
        second = lab.query(self.db, fixed, END+10)
        self.assertEqual(first['fingerprint'], second['fingerprint'])
        self.assertEqual(experiments.read(self.db,{})['items'], [])
        with patch.object(experiments,'LIMIT',2):
            for run, expected in [(first,1),(second,2),(first,1)]:
                verified = experiments.verify(self.db,payload(run),END+100)
                self.assertEqual(experiments.save(self.db,verified,END+200), {'id':expected})
            third = self.query(hold='2')
            with self.assertRaisesRegex(ValueError,'上限'):
                experiments.save(self.db,experiments.verify(self.db,payload(third),END+100),END+200)
        self.bar(0, 150, END)
        self.assertEqual(experiments.read(self.db,{'id':'1'})['result'],first)
        self.assertEqual(experiments.read(self.db,{'id':'2'})['result'],second)
        self.assertEqual([x['id'] for x in experiments.read(self.db,{})['items']],[2,1])

    def test_no_client_metrics_stale_fingerprints_or_bad_modes(self):
        for i in range(9):
            self.bar(i)
        run = payload(self.query())
        for changes in [dict(result={}),dict(fingerprint='0'*64),dict(asOf=END+101),dict(asOf=START),
                        dict(args=dict(ARGS,mode='raw')),dict(args=dict(ARGS,funding='future'))]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                experiments.verify(self.db,dict(run,**changes),END+100)
        self.assertFalse(experiments.read(self.db,{})['items'])
