import argparse
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_archive
import ai_market
import archive
import storage


SCRIPTS = Path(__file__).resolve().parents[1]/'skills/marketdatahub-analyst/scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    import local_bars
    import mirror
    import study


END = 20_000 * storage.DAY
AT = END+20_000
SYMBOL = 'BTCUSDT'
COUNT = 200
CONFIG = dict(frame='15m', bars=COUNT)
STEP = storage.WIDTH['15m']
START = END-COUNT*STEP
FIRST = storage.event_day(START)
PARQUET = all(importlib.util.find_spec(mod) for mod in ('pyarrow','duckdb'))


def candle(t, step=STEP, close='100.5'):
    return [t,'100','102','98',close,'10',t+step-1,'1000',1,'6','600','0']


class Validation(unittest.TestCase):
    def test_refuse_online_invalid_ranges_and_bad_symbols_before_reading(self):
        with patch.object(local_bars, '_files', side_effect=AssertionError('unexpected read')):
            for root, symbol, conf, at in [('https://hub.example', SYMBOL, CONFIG, AT), ('/', 'BTC', CONFIG, AT),
                    ('/', SYMBOL, {'bars':201,'frame':'1m'}, AT), ('/', SYMBOL, dict(CONFIG,bars=1001), AT),
                    ('/', SYMBOL, dict(CONFIG,bars=199), AT), ('/', SYMBOL, CONFIG, None),
                    ('/', SYMBOL, CONFIG, 10**13-1), ('/', SYMBOL, CONFIG, AT//1000)]:
                with self.subTest(symbol=symbol, conf=conf, at=at), self.assertRaises(ValueError):
                    local_bars.load(root, symbol, conf, at)


@unittest.skipUnless(PARQUET, 'DuckDB and PyArrow required')
class MirroredCandles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.live = Path(temp.name)/'live'
        self.root = Path(temp.name)/'mirror'
        self.db = storage.database(self.live/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.times = {}

    def get(self, view, args, *, binary=False):
        return ai_archive.query(self.db, self.live, view, args, self.times.get(args['day'], AT+60_000))

    def sync(self):
        self.db.commit()
        archive.archive_once(self.db, self.live)
        for day, in self.db.execute('SELECT DISTINCT day FROM archive_parts').fetchall():
            mirror.sync(self, self.root, day)

    def save(self, t, *, frame='15m', received=None, source='websocket', close='100.5', symbol=SYMBOL):
        step = storage.WIDTH[frame]
        storage.save_bars(self.db, symbol, frame, [candle(t,step,close)], AT+step,
                          source=source, received=received if received is not None else t+step+10)

    def load(self, config=CONFIG, at=AT):
        with patch('socket.create_connection', side_effect=AssertionError('offline only')):
            result = local_bars.load(self.root, SYMBOL, config, at)
        study._candles(result, SYMBOL, config, at)
        return json.loads(json.dumps(result, allow_nan=False))

    def test_multiday_parquet_matches_same_point_in_time_on_original_closes(self):
        for t in range(START, END, STEP):
            self.save(t, source='websocket' if t%(2*STEP) else 'rest')
        self.save(START, symbol='SOLUSDT')
        self.save(END)  # the current forming bar at AT
        storage.queue_event(self.db, 'websocket', 'futures', SYMBOL, '15m', START, START+STEP+11, {})
        storage.queue_event(self.db, 'candle', 'spot', SYMBOL, '15m', START, START+STEP+11, {})
        self.times[FIRST] = END-storage.DAY-1000
        self.sync()
        result = self.load()
        self.assertEqual(result['missing'], 0)
        self.assertEqual(result['rows'], ai_market._candles(self.db, SYMBOL, {'frame':'15m','limit':'200'}, AT)['rows'])
        self.assertIn('不含此后补写', ''.join(result['warnings']))
        self.assertAlmostEqual(result['rows'][0]['flow'], .2)
        self.assertEqual(result['rows'][-1]['received'], END+10)
        self.assertEqual(self.load(at=END+10)['missing'], 1)

    def test_all_four_intervals_sparse_days_and_missing_frame(self):
        with self.assertRaisesRegex(ValueError, '没有对应周期'):
            self.load()
        for frame, step in study.STEPS.items():
            self.save(END-step, frame=frame)
        self.save(START, frame='5m')
        self.sync()
        for frame, step in study.STEPS.items():
            result = self.load(dict(frame=frame,bars=1000))
            self.assertEqual(result['rows'][-1]['t'], END-step)
            self.assertIn('缺少', ''.join(result['warnings']))
            self.assertLessEqual(max(map(len, result['warnings'])), 512)
        self.assertEqual(self.load()['missing'], 199)

    def test_study_from_verified_files_can_replay_without_any_mirror(self):
        for t in range(START, END, STEP):
            self.save(t)
        self.sync()
        parser = argparse.ArgumentParser()
        study.add_commands(parser.add_subparsers(dest='command'))
        saved = self.root.parent/'input.json'
        args = parser.parse_args(['study','BTC','--mirror',str(self.root),'--at',str(AT),'--save',str(saved),
                                  '--frame','15m','--bars',str(COUNT),'--rule','flow'])
        result = study.run(args, None)
        self.assertEqual(result['coverage']['observed'], COUNT)
        self.assertEqual((result['train']['count'],result['test']['count']), (34,14))
        self.root.rename(self.root.parent/'offline')
        replay = parser.parse_args(['study','BTC','--replay',str(saved)])
        self.assertEqual(study.run(replay, None), result)

    def test_late_repair_revision_conflict_and_ambiguous_version_never_fill_gaps(self):
        ts = [START+i*STEP for i in range(10)]
        for t in ts[:3]:
            self.save(t)
        self.save(ts[0], received=AT, close='101')  # not visible by cutoff, original is usable
        self.save(ts[1], received=AT-1, close='101')
        self.save(ts[1], received=AT-1, close='100.5')  # A→B→A
        other = candle(ts[2],close='101')
        storage.queue_event(self.db, 'candle', 'futures', SYMBOL, '15m', ts[2], ts[2]+STEP+10, other,
                            storage.content_key(ts[2],other)+':r0:rest')
        self.save(ts[3], source='daily')
        self.save(ts[4], source='rest-repair')
        self.save(ts[5], received=ts[5]+2*STEP)
        self.save(ts[6], received=ts[6]+STEP-2)
        self.save(ts[7], received=AT)
        self.save(ts[8])
        self.db.execute('UPDATE raw_events SET event_key=NULL WHERE event_time=?', (ts[8],))
        self.save(ts[9])
        self.db.execute('UPDATE raw_events SET payload=? WHERE event_time=?', (storage.encode(other),ts[9]))
        self.sync()
        result = self.load()
        self.assertEqual([(r['t'],r['close']) for r in result['rows']], [(START,100.5)])
        self.assertIn('排除 8 格', ''.join(result['warnings']))
        self.assertEqual(self.load(at=AT+1)['rows'], [])

    def test_explicit_files_only_read_budget_and_broken_manifest_fail_closed(self):
        self.save(START)
        self.sync()
        (self.root/FIRST/'old.parquet').write_bytes(b'never scan by glob')
        self.assertEqual(self.load()['missing'], 199)
        with patch.object(local_bars, 'MAX_BYTES', 1), patch.object(mirror, 'verified_files') as verify:
            with self.assertRaisesRegex(ValueError,'预算'):
                self.load()
            verify.assert_not_called()
        _, files = mirror.verified_files(self.root, FIRST, 'futures', '15m')
        path = Path(files[0])
        path.write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.load()
        path.rename(self.live/'damaged')
        with self.assertRaises(FileNotFoundError):
            self.load()
