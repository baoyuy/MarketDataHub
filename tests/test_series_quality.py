import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import archive
import collector
import research
import series_quality as quality
import storage


SYMBOL = 'BTCUSDT'
NOW = 1800000000000
STEP = quality.STEP
OI = 'openInterestHist'
TAKER = 'takerlongshortRatio'


def observation(t, value='100'):
    return dict(symbol=SYMBOL, timestamp=t, sumOpenInterest=value, buySellRatio='1.00')


class SeriesQualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)

    def status(self):
        return quality.status(self.db, NOW)

    def poll(self, stamps, now=NOW, name=OI):
        with patch.object(collector, 'now_ms', return_value=now), \
                patch.object(collector, 'request', return_value=[observation(t) for t in stamps]) as call, self.db:
            collector.collect_symbol(self.db, SYMBOL, name)
        return call.call_args.kwargs

    def repair(self, rows, now=NOW):
        with patch.object(collector, 'now_ms', return_value=now), \
                patch.object(collector, 'request', side_effect=[rows]) as call, self.db:
            collector.collect_global(self.db, 'series_repair', [SYMBOL])
        return call.call_args.kwargs if call.called else None

    def test_legacy_database_coverage_and_idempotent_upgrade(self):
        legacy = sqlite3.connect(':memory:')
        self.addCleanup(legacy.close)
        self.assertEqual(quality.status(None, NOW), quality.status(legacy, NOW))
        self.assertFalse(legacy.execute('SELECT name FROM sqlite_master').fetchall())
        # Old collectors already populated a series before coverage tracking.
        for i in (-60, -58, -1):
            storage.sample(self.db, SYMBOL, OI, NOW+i*STEP, observation(NOW+i*STEP))
        self.poll([NOW-2*STEP, NOW-STEP, NOW])
        self.assertEqual((self.status()['open'], self.status()['missing']), (2, 56))
        before = self.status()
        quality.initialize(self.db)
        self.poll([NOW-STEP, NOW])
        self.assertEqual(self.status(), before)

    def test_changed_historical_value_is_current_and_all_revisions_are_preserved(self):
        for index, rate in enumerate(('0.001', '0.001', '0.002', '0.001')):
            row = {'fundingRate': rate, 'fundingTime': NOW}
            with patch.object(storage, 'now_ms', return_value=NOW+index):
                storage.sample(self.db, SYMBOL, 'fundingRate', NOW, dict(reversed(list(row.items()))) if index == 1 else row)
            current = research.query(self.db, self.root, SYMBOL, 'derivatives', 1, NOW+index)
            self.assertEqual(current['funding'][0]['ratePct'], 100*float(rate))
        self.assertEqual(self.status()['revisions'], 2)
        raw = self.db.execute('SELECT received,payload FROM raw_events ORDER BY id').fetchall()
        self.assertEqual([r[0] for r in raw], [NOW, NOW+2, NOW+3])
        self.assertEqual([json.loads(r[1])['fundingRate'] for r in raw], ['0.001', '0.002', '0.001'])

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'PyArrow installed in Docker and CI')
    def test_identical_settlements_not_rearchived_across_queue_batches(self):
        rows = [dict(symbol=SYMBOL, fundingTime=NOW-i*8*3600000, fundingRate='0.001') for i in range(92, -1, -1)]
        for cycle in (0, 1):
            now = NOW+cycle*3600000
            with self.db, patch.object(collector, 'now_ms', return_value=now), \
                    patch.object(collector, 'request', return_value=rows) as call:
                storage.put(self.db, SYMBOL, 'fundingInfo', now, [])
                collector.collect_symbol(self.db, SYMBOL, 'fundingRate')
            self.assertEqual(call.call_args.kwargs['startTime'], NOW-(1 if cycle else 31)*storage.DAY)
            self.assertEqual(archive.archive_once(self.db, self.root), 0 if cycle else len(rows))
        self.assertEqual(storage.archive_status(self.db)['archivedRows'], len(rows))

    def test_sampled_summaries_never_replace_or_drop_raw_depth(self):
        for kind in ('depth20', 'spot_depth20'):
            for i in range(10):
                t = NOW+i*500
                row = dict(E=t, s=SYMBOL, u=i, b=[[100, i+1]], a=[[101, 1]])
                collector.stream_event(self.db, dict(kind=kind, symbol=SYMBOL, data=row), t)
        counts = dict(self.db.execute('SELECT kind,count(*) FROM raw_events GROUP BY kind'))
        self.assertEqual(counts, {'depth20': 20, 'depth': 1, 'spot:depth': 1})
        self.assertEqual(storage.recent_series(self.db, SYMBOL, 'depth', 1)[0]['bids'], 100)
        self.assertEqual(self.status()['revisions'], 0)

    def test_cleanup_preserves_pending_or_unverifiable_spot_data(self):
        old = NOW-8*storage.DAY
        for key in ('depth', 'spot:depth', OI):
            storage.sample(self.db, SYMBOL, key, NOW, {'time': NOW})
            storage.sample(self.db, SYMBOL, key, old-1, {'time': old-1})
        with patch.object(collector, 'now_ms', return_value=NOW):
            collector.collect_global(self.db, 'cleanup', [SYMBOL])
            collector.collect_global(self.db, 'cleanup_spot', [SYMBOL])
        self.assertEqual(len(storage.recent_series(self.db, SYMBOL, 'spot:depth', 2)), 2)
        self.assertEqual(storage.recent_series(self.db, SYMBOL, 'depth', 2), [{'time': NOW}])
        self.assertEqual(len(storage.recent_series(self.db, SYMBOL, OI, 2)), 2)
        self.assertEqual(storage.archive_status(self.db)['pendingRows'], 6)

    @unittest.skipUnless(importlib.util.find_spec('pyarrow'), 'PyArrow installed in Docker and CI')
    def test_spot_expiry_is_bounded_resumable_and_byte_exact(self):
        old = NOW-8*storage.DAY
        for i in range(4100):
            storage.sample(self.db, SYMBOL, 'spot:depth', old+i, {'t': old+i})
        storage.sample(self.db, SYMBOL, 'spot:depth', NOW, {'t': NOW})
        self.db.commit()
        self.assertEqual(archive.archive_once(self.db, self.root), 4101)
        self.db.execute('UPDATE series SET payload=? WHERE observed=?', ('{}', old))
        with self.db, patch.object(collector, 'now_ms', return_value=NOW):
            collector.collect_global(self.db, 'cleanup_spot', [SYMBOL])
        self.assertEqual(len(storage.recent_series(self.db, SYMBOL, 'spot:depth', 10)), 6)
        with self.db:
            quality.expire_spot(self.db, NOW)
        self.assertEqual(storage.recent_series(self.db, SYMBOL, 'spot:depth', 10), [{}, {'t': NOW}])
        self.assertEqual(storage.archive_status(self.db)['archivedRows'], 4101)
        self.db.execute("UPDATE archive_parts SET checksum='bad' WHERE day=?", (storage.event_day(old),))
        self.db.commit()
        quality.expire_spot(self.db, NOW)  # Restart the sweep at its first unverified day.
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            quality.expire_spot(self.db, NOW)
        self.assertEqual(storage.recent_series(self.db, SYMBOL, 'spot:depth', 10), [{}, {'t': NOW}])

    def test_missing_middle_persists_until_repair_separate_from_publication_delay(self):
        with self.assertRaises(collector.PublicationPending):
            self.poll([NOW-4*STEP, NOW-3*STEP, NOW-STEP])
        self.assertEqual((self.status()['open'], self.status()['missing']), (1, 1))
        self.poll([NOW-STEP, NOW, NOW+STEP], now=NOW+STEP)
        self.assertEqual(self.status()['missing'], 1)
        call = self.repair([observation(NOW-2*STEP)], now=NOW+STEP)
        self.assertEqual((call['startTime'], call['limit']), (NOW-2*STEP, 1))
        self.assertEqual((self.status()['repaired'], self.status()['missing']), (1, 0))
        self.assertIsNone(self.repair([], now=NOW+2*STEP))

    def test_repair_respects_taker_offset_and_preserves_later_arrival(self):
        self.poll([NOW-5*STEP, NOW-STEP], name=TAKER)
        t = NOW-3*STEP
        with self.db:
            storage.sample(self.db, SYMBOL, TAKER, t, observation(t, '999'))
        call = self.repair([observation(NOW-i*STEP) for i in (4, 3, 2)])
        self.assertEqual((call['startTime'], call['endTime'], call['limit']), (t, NOW-STEP+1, 3))
        self.assertEqual(self.status()['repaired'], 3)
        self.assertEqual(storage.recent_series(self.db, SYMBOL, TAKER, 5)[2]['sumOpenInterest'], '999')

    def test_partial_page_backoff_and_explicit_unavailable_states(self):
        self.poll([NOW-5*STEP, NOW])
        self.repair([observation(NOW-3*STEP)])
        self.assertEqual((self.status()['missing'], self.status()['repaired']), (3, 1))
        self.assertIsNone(self.repair([], now=NOW+10_000))
        self.repair(HTTPError('', 404, 'unsupported', {}, None), now=NOW+STEP)
        self.assertIn('unsupported', {gap['state'] for gap in self.status()['recent']})
        for i in range(1, 5):
            self.repair([], now=NOW+i*storage.DAY)
        self.assertEqual((self.status()['missing'], self.status()['unavailable']), (0, 3))
        self.assertIn('unavailable', {gap['state'] for gap in self.status()['recent']})

    def test_outage_resumes_in_bounded_pages_and_records_expired_portion(self):
        first = NOW-quality.HORIZON-10*STEP
        storage.sample(self.db, SYMBOL, OI, first, observation(first))
        self.poll([NOW])
        self.assertEqual(self.status()['unavailable'], 9)
        start = NOW-quality.HORIZON
        call = self.repair([observation(start+i*STEP) for i in range(quality.PAGE)])
        self.assertEqual(call['limit'], quality.PAGE)
        self.assertEqual(self.status()['repaired'], quality.PAGE)
        self.assertEqual(self.repair([])['startTime'], start+quality.PAGE*STEP)

    def test_malformed_repair_or_rate_limit_never_marks_gap_repaired(self):
        self.poll([NOW-3*STEP, NOW])
        before = self.status()
        malformed = [[dict(timestamp=NOW-STEP)], [observation(NOW-STEP, 'NaN')], [observation(NOW-STEP, '-1')],
                     [observation(NOW)], [observation(NOW-1)], [dict(symbol='ADAUSDT', timestamp=NOW-STEP)],
                     [observation(NOW-STEP), observation(NOW-2*STEP)], HTTPError('', 429, 'retry', {}, None)]
        for i, payload in enumerate(malformed):
            with self.assertRaises((ValueError, HTTPError)):
                self.repair(payload, now=NOW+i*STEP)
            self.assertIsNone(self.repair([], now=NOW+i*STEP+1000))
            self.assertEqual(self.status(), before)

    def test_resume_after_legacy_collector_kept_writing(self):
        self.poll([NOW-STEP, NOW])
        with self.db:
            storage.sample(self.db, SYMBOL, OI, NOW+2*storage.DAY, observation(NOW+2*storage.DAY))
        last = NOW+30*storage.DAY
        self.poll([last], now=last)
        self.assertEqual(self.status()['unavailable'], 0)
        self.assertEqual(self.status()['missing'], quality.HORIZON//STEP-1)
