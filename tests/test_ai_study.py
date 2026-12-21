import argparse
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import ai_market
import storage


SCRIPT = Path(__file__).resolve().parents[1]/'skills/marketdatahub-analyst/scripts/study.py'
SPEC = importlib.util.spec_from_file_location('mdh_study', SCRIPT)
study = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(study)
END = 20_000*storage.DAY
AT = END+20_000
STEP = 15*storage.MINUTE
COUNT = 200
START = END-COUNT*STEP


class LocalStudy(unittest.TestCase):
    def setUp(self):
        parser = argparse.ArgumentParser()
        study.add_commands(parser.add_subparsers(dest='command'))
        self.parse = lambda *opts: parser.parse_args(['study', 'btc', *opts])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.saved = self.folder/'observations.json'
        self.rows = [dict(t=t, received=t+STEP+10, open=100, high=102, low=99, close=100.05, flow=.2, quote=1000)
                     for t in range(START, END, STEP)]
        self.data = dict(symbol='BTCUSDT', frame='15m', asOf=AT, mode='asof', step=STEP,
                         start=START, end=END, rows=self.rows, warnings=[])
        self.client = Mock()
        self.client.get.return_value = self.data

    def check_flow(self, *flags):
        args = self.parse('--rule', 'flow', '--bars', str(COUNT), *flags)
        result = study.run(args, self.client)
        return json.loads(json.dumps(result, allow_nan=False))

    def test_real_read_model_one_request_asof_and_fees_can_reverse_a_gain(self):
        db = storage.database(self.folder/'market.sqlite3', initialize=True)
        self.addCleanup(db.close)
        storage.put(db, '', 'clock', AT, dict(offset=0))
        for row in self.rows:
            t = row['t']
            candle = [t, 100, 102, 99, 100.05, 10, t+STEP-1, 1000, 1, 6, 600, 0]
            storage.save_bars(db, 'BTCUSDT', '15m', [candle], AT, received=row['received'])
        self.client.get.side_effect = lambda name, args: ai_market.query(db, self.folder, name, args, AT)
        result = self.check_flow('--at', str(AT))
        self.client.get.assert_called_once_with('candles', dict(symbol='BTCUSDT', frame='15m', limit='200', at=str(AT)))
        self.assertEqual(result['asOf'], AT)
        self.assertFalse(result['fundingIncluded'])
        self.assertEqual(result['coverage']['pct'], 100)
        self.assertEqual(result['split'], START+140*STEP)
        self.assertEqual((result['train']['count'], result['test']['count']), (34, 14))
        trades = result['test']['recent']
        self.assertTrue(all(r['knownMs'] < r['entryMs'] and r['entryMs']-r['signalEnd'] == STEP for r in trades))
        self.assertTrue(all(r['endMs'] <= n['entryMs'] for r, n in zip(trades, trades[1:])))
        self.assertLessEqual(result['train']['recent'][-1]['endMs'], result['split'])
        self.assertGreaterEqual(trades[0]['entryMs'], result['split']+4*STEP)
        self.assertGreater(trades[0]['grossPct'], 0)
        self.assertAlmostEqual(trades[0]['netPct'], 100*(.0005-.0006*2.0005))
        self.assertLess(result['test']['netPct'], 0)
        self.assertGreater(result['test']['drawdownPct'], 0)
        self.assertGreater(self.check_flow('--fee', '0', '--slippage', '0')['test']['netPct'], 0)

    def test_exclude_revision_received_exactly_at_entry_and_preserve_time_grid(self):
        baseline = self.check_flow()
        self.rows[2]['received'] = START+4*STEP
        self.rows[8]['flow'] = None
        self.rows[13]['flow'] = -.2
        del self.rows[20]
        result = self.check_flow()
        self.assertEqual(result['coverage']['missing'], 1)
        self.assertEqual(result['train']['slots'], baseline['train']['slots'])
        self.assertEqual(result['test'], baseline['test'])
        self.assertEqual(result['train']['skipped'], dict(lateRevision=1, missingInput=1, missingOutcome=1,
                                                         noTrigger=1, missingFeature=1, stopped=0))
        self.assertEqual(result['train']['count']+sum(result['train']['skipped'].values()), result['train']['slots'])
        self.assertNotEqual(result['fingerprint'], baseline['fingerprint'])

    def test_independent_side_accounts_use_every_slot_and_replay_both_samples(self):
        # Alternate long and short signals. Both encounter the same +1% move.
        for start, end in [(0, 140), (140, 200)]:
            for i, entry in enumerate(range(start+4, end, 4)):
                if i % 2:
                    for row in self.rows[entry-4:entry-1]:
                        row.update(flow=-.2, close=99.9)
                self.rows[entry+3]['close'] = 101
        result = self.check_flow('--save', str(self.saved))
        self.assertEqual(study.run(self.parse('--replay', str(self.saved)), None), result)
        for key, n in [('train', 17), ('test', 7)]:
            sample = result[key]
            self.assertEqual(len(sample['recent']), 10)
            self.assertEqual(sample['count'], 2*n)
            buy, sell = (sample['bySide'][side] for side in ('long', 'short'))
            self.assertEqual((buy['count'], sell['count']), (n, n))
            self.assertEqual((buy['winPct'], sell['winPct'], sample['winPct']), (100, 0, 50))
            self.assertAlmostEqual(buy['equity'], (1.01-.0006*2.01)**n)
            self.assertAlmostEqual(sell['equity'], (.99-.0006*2.01)**n)
            self.assertEqual(buy['drawdownPct'], 0)
            self.assertAlmostEqual(sell['drawdownPct'], -sell['netPct'])
            self.assertAlmostEqual(sample['equity'], buy['equity']*sell['equity'])

    def test_combined_wipeout_never_stops_the_other_direction(self):
        for row in self.rows[:3]:
            row.update(close=99.9, flow=-.2)
        self.rows[7].update(close=250, high=250)
        result = self.check_flow()
        train = result['train']
        self.assertTrue(train['stopped'])
        self.assertEqual((train['count'], train['skipped']['stopped']), (1, 33))
        self.assertEqual(train['bySide']['short']['netPct'], -100)
        self.assertEqual(train['bySide']['short']['drawdownPct'], 100)
        self.assertEqual(train['bySide']['long']['count'], 33)
        self.assertFalse(train['bySide']['long']['stopped'])
        self.assertEqual(result['test']['bySide']['short'], dict(count=0, equity=1, stopped=False,
                         netPct=None, winPct=None, drawdownPct=None))

    def test_local_mirror_requires_cutoff_and_never_calls_server_not_even_on_error(self):
        mirror = Mock()
        mirror.load.return_value = self.data
        opts = ['--mirror', str(self.folder), '--bars', str(COUNT), '--rule', 'flow']
        with patch.dict(sys.modules, {'local_bars': mirror}):
            with self.assertRaisesRegex(ValueError, '--at'):
                study.run(self.parse(*opts), None)
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                self.parse(*opts, '--replay', str(self.saved))
            mirror.load.assert_not_called()
            args = self.parse(*opts, '--at', str(AT), '--save', str(self.saved))
            self.assertEqual(args.mirror, self.folder)
            result = study.run(args, None)
            mirror.load.assert_called_once_with(self.folder, 'BTCUSDT', result['config'], AT)
            self.assertEqual(study.run(self.parse('--replay', str(self.saved)), None), result)
            mirror.load.side_effect = ValueError('无本地镜像')
            with self.assertRaisesRegex(ValueError, '无本地镜像'):
                study.run(args, self.client)
        self.client.get.assert_not_called()

    def test_breakout_needs_volume_and_direction_and_hides_empty_sets(self):
        args = self.parse('--bars', '200')
        plain = study.run(args, self.client)
        self.assertIsNone(plain['train']['netPct'])
        self.assertIsNone(plain['test']['winPct'])
        self.rows[20].update(close=103, high=104, quote=1500)
        self.rows[160].update(close=98, low=97, quote=1499)
        breakout = study.run(args, self.client)
        self.assertEqual(breakout['train']['recent'][0]['side'], 'long')
        self.assertEqual(breakout['test']['count'], 0)
        self.rows[160]['quote'] = 1500
        short = study.run(args, self.client)['test']['recent'][0]
        self.assertEqual(short['side'], 'short')
        self.assertEqual(short['entryMs'], START+162*STEP)
        self.assertLess(short['grossPct'], 0)

    def test_offline_replay_private_immutable_file_and_fingerprint(self):
        self.data['unrelated'] = 'should not survive'
        baseline = self.check_flow('--hold', '3', '--save', str(self.saved))
        self.assertEqual(self.saved.stat().st_mode & 0o077, 0)
        self.assertNotIn('unrelated', self.saved.read_text())
        replay = self.parse('--replay', str(self.saved))
        self.assertEqual(study.run(replay, None), baseline)
        with self.assertRaises(FileExistsError):
            self.check_flow('--save', str(self.saved))
        replay.symbol = 'eth'
        with self.assertRaises(ValueError):
            study.run(replay, None)
        replay.symbol = 'BTCUSDT'
        replay.fee = 1
        with self.assertRaises(ValueError):
            study.run(replay, None)
        replay.fee = None
        saved = json.loads(self.saved.read_bytes())
        saved['data']['rows'][0]['high'] += 1
        self.saved.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, '指纹'):
            study.run(replay, None)
        link = self.folder/'link'
        link.symlink_to(self.saved)
        with self.assertRaisesRegex(ValueError, '普通'):
            study.run(self.parse('--replay', str(link)), None)

    def test_invalid_inputs_do_not_issue_requests_or_accept_future_data(self):
        for key, value in [('bars', '1001'), ('fee', 'nan'), ('slippage', '-1'), ('hold', '25'), ('at', '1')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.check_flow('--'+key, value)
        self.client.get.assert_not_called()
        for bad in [dict(symbol='ETHUSDT'), dict(step=0), dict(asOf=AT-1), dict(start=START+STEP),
                    dict(mode='latest'), dict(rows=self.rows+[self.rows[-1]]),
                    dict(rows=[dict(self.rows[0], received=AT)]), dict(rows=[dict(self.rows[0], high=float('inf'))])]:
            self.client.get.return_value = dict(self.data, **bad)
            with self.assertRaises(ValueError):
                self.check_flow('--at', str(AT))
