import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import replay
import insights
import storage
from evaluation import classify
from test_futures_analysis import END, NOW, STEP, SYMBOL, analyze, forecast, sample


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.folder = self.root/'klines'/SYMBOL
        self.raw = sample()
        self.report = analyze.summarize(self.raw, SYMBOL, NOW)
        self.issue(NOW)

    def issue(self, stamp, unit='1h'):
        self.record = forecast.forecast(self.report, stamp)
        item = self.record['horizons'][unit]
        self.due = item['dueMs']
        self.prediction = self.folder/'predictions'/f'{stamp:015d}.json'
        self.verification = self.folder/'reports'/f'{stamp:015d}.{unit}.json'
        price = item['lower']-1 if item['direction'] == '上涨' else item['upper']+1
        self.saved = dict(symbol=SYMBOL, snapshotMs=stamp, unit=unit, result=classify(item, price))
        storage.atomic_json(self.prediction, self.record)
        storage.atomic_json(self.verification, self.saved)
        self.args = dict(symbol=SYMBOL, unit=unit, snapshotMs=str(stamp))

    def query(self, **kwargs):
        return replay.query(self.db, self.root, {**self.args, **kwargs}, self.due)

    def bar(self, end, close):
        row = [end-STEP, close, close+1, close-1, close, 10, end-1, 100, 1, 2, 20, 0]
        with self.db:
            storage.save_bars(self.db, SYMBOL, '5m', [row], end)

    def test_only_issue_evidence_at_zero_and_gaps_stay_empty(self):
        self.bar(END, 777)  # A corrected close cannot masquerade as an original snapshot.
        self.bar(END+STEP, 102)
        self.bar(END+3*STEP, 103)
        self.bar(self.due, 555)
        self.bar(self.due+STEP, 888)
        self.db.execute('PRAGMA query_only=ON')
        before = {p:p.read_bytes() for p in (self.verification, self.prediction)}
        blind = self.query()
        self.assertEqual(blind['snapshotMs'], NOW)
        self.assertEqual(blind['steps'], 13)
        self.assertEqual(blind['dueMs'], END+13*STEP)
        self.assertEqual(blind['price'], self.record['price'])
        self.assertEqual(blind['score'], self.record['horizons']['1h']['score'])
        self.assertEqual({f['key']:f['weight'] for f in blind['factors']}, self.record['weights'])
        self.assertFalse(blind['points'] or blind['context'])
        for key in ('result', 'correct', 'actual', 'review', 'close'):
            self.assertNotIn(key, blind)
        early = self.query(step='2')
        self.assertEqual(early['points'], [dict(t=END+STEP, close=102), dict(t=END+2*STEP, close=None)])
        self.assertNotIn('result', early)
        end = self.query(step='13')
        self.assertEqual(end['points'][-1], dict(t=self.due, close=555))
        self.assertEqual(end['result']['close'], self.saved['result']['close'])
        self.assertFalse(end['result']['correct'])
        self.assertTrue(end['result']['review'])
        self.assertEqual({p:p.read_bytes() for p in before}, before)
        self.assertEqual(self.query(), blind)

    def test_exact_snapshot_only_and_no_open_candles(self):
        name = datetime.fromtimestamp(NOW/1000, timezone.utc).strftime('%Y%m%dT%H%M%S%fZ.json')
        self.raw[SYMBOL+'_5m'].append([END, 100, 999, 1, 999, 15, END+STEP-1, 20, 2, 7, 10, 0])
        storage.atomic_json(self.folder/name, self.raw)
        data = self.query()['context']
        self.assertEqual(len(data), 12)
        self.assertEqual(data[-1], dict(t=END, close=100))
        self.raw['time']['serverTime'] = NOW+1
        storage.atomic_json(self.folder/name, self.raw)
        self.assertEqual(self.query()['context'], [])

    def test_unavailable_history_does_not_invent_verification_path(self):
        for unit, steps in [('15m', 3), ('1h', 12), ('4h', 48)]:
            self.issue(END, unit)
            self.assertEqual(self.query()['steps'], steps)
            result = replay.query(None, self.root, dict(self.args, step=str(steps)), self.due)
            self.assertEqual(len(result['points']), steps)
            self.assertTrue(all(point['close'] is None for point in result['points']))
            self.assertEqual(result['result']['actual'], self.saved['result']['actual'])

    def test_strict_inputs_and_no_early_answers(self):
        for args in [dict(step='14'), dict(step='01'), dict(step='-1'), dict(unit='1d'), dict(extra='yes'),
                     dict(symbol='../ETHUSDT'), dict(symbol='ETHUSDT'), dict(snapshotMs='-5'), dict(step=True)]:
            with self.assertRaises(ValueError):
                self.query(**args)
        with self.assertRaises(ValueError):
            replay.query(self.db, self.root, self.args, self.due-1)
        self.saved['result']['correct'] = True
        storage.atomic_json(self.verification, self.saved)
        with self.assertRaises(ValueError):
            self.query()

    def test_bad_or_replaced_files_refused(self):
        self.record['horizons']['1h']['dueMs'] += STEP
        storage.atomic_json(self.prediction, self.record)
        with self.assertRaises(ValueError):
            self.query()
        self.issue(NOW)
        target = self.verification.rename(self.root/'redirect.json')
        self.verification.symlink_to(target)
        with self.assertRaises(ValueError):
            self.query()

    def test_matched_files_with_shortened_horizon_are_not_verified(self):
        self.record['horizons']['1h']['dueMs'] = self.saved['result']['dueMs'] = END+STEP
        storage.atomic_json(self.prediction, self.record)
        storage.atomic_json(self.verification, self.saved)
        with self.assertRaises(ValueError):
            self.query(step='1')
        review = insights.review(self.folder, self.due, '1h')
        self.assertTrue(review['warning'])
        self.assertEqual(review['total'], 0)
        self.assertEqual(review['performance']['unverified'], 1)

    def test_invalid_revised_candle_is_a_gap_not_a_result(self):
        with self.db:
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)', (SYMBOL, '5m', END, '[]'))
        self.assertEqual(self.query(step='1')['points'][0]['close'], None)
