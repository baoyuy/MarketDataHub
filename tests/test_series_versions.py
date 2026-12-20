import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import lab_factors
import series_quality
import storage
from lab_inputs import Bar


BTC = 'BTCUSDT'
START = 1_735_689_600_000
STEP = storage.WIDTH['5m']
STAMP = START+6*STEP
ENTRY = STAMP+2*STEP
OI = 'openInterestHist'
WINDOW = [Bar(START+i*STEP, 100, 110, 90, 100+i, 1000, 0) for i in range(7)]


class SeriesVersionTests(unittest.TestCase):
    def setUp(self):
        self.db = storage.database(Path(':memory:'), initialize=True)
        self.addCleanup(self.db.close)

    def put(self, amount, at, name=OI, stamp=STAMP):
        key = {OI:'sumOpenInterest', 'fundingRate':'fundingRate'}.get(name, 'longShortRatio')
        with patch.object(storage, 'now_ms', return_value=at):
            storage.sample(self.db, BTC, name, stamp, {key:amount})

    def load(self, mode='asof', days=1):
        digest = hashlib.sha256()
        opts = dict(symbol=BTC, start=START, end=START+days*storage.DAY, step=STEP, frame='5m', mode=mode)
        ctx = lab_factors.load(self.db, opts, digest)
        return ctx, digest.hexdigest()

    def test_oi_before_and_after_revision_strict_cutoff_and_read_only(self):
        self.put(200, STAMP, stamp=STAMP-STEP)
        self.put(210, STAMP+1)
        self.put(220, ENTRY)
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        before = self.db.total_changes
        ctx, _ = self.load(days=90)
        self.assertEqual(ctx.values(WINDOW, ENTRY, START)['持仓量变化率'], .05)
        self.assertEqual(ctx.values(WINDOW, ENTRY+1, START)['持仓量变化率'], .1)
        self.assertEqual(self.load('aligned')[0].values(WINDOW, ENTRY, START)['持仓量变化率'], .1)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.total_changes, before)

    def test_aba_duplicates_and_equal_receipts_keep_last_write_order(self):
        self.put(210, STAMP)
        self.put(220, STAMP+1)
        self.put(210, STAMP+2)
        self.put(230, STAMP+2)
        ctx, digest = self.load()
        self.put(230, STAMP+3)
        self.assertEqual(digest, self.load()[1])
        self.assertEqual([ctx._get(OI, STAMP, STAMP+i) for i in range(4)], [None,210,220,230])
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 4)
        self.assertEqual(self.db.execute('SELECT count(*) FROM series_links').fetchone()[0], 3)
        series_quality.initialize(self.db)
        self.assertEqual(digest, self.load()[1])

    def test_funding_and_all_account_ratios_use_their_own_receipts(self):
        self.put(.001, STAMP, 'fundingRate', STAMP-STEP)
        self.put(.002, STAMP+1, 'fundingRate')
        self.put(.004, ENTRY+1, 'fundingRate')
        for name in lab_factors.RATIOS.values():
            self.put(1.25, STAMP, name)
            self.put(.75, ENTRY+1, name)
        strict = self.load()[0].values(WINDOW, ENTRY, START)
        current = self.load('aligned')[0].values(WINDOW, ENTRY, START)
        self.assertAlmostEqual(strict['结算费率偏离'], .001)
        self.assertAlmostEqual(current['结算费率偏离'], .003)
        for label in lab_factors.RATIOS:
            self.assertEqual((strict[label],current[label]), (.25,-.25))

    def test_legacy_correction_never_receives_a_fictitious_start_time(self):
        self.db.execute('INSERT INTO series VALUES(?,?,?,?)', (BTC, OI, STAMP, '{"sumOpenInterest":200}'))
        self.put(210, ENTRY)
        self.put(220, ENTRY+1)
        ctx, _ = self.load()
        self.assertEqual([ctx._get(OI, STAMP, ENTRY+i) for i in range(3)], [None,210,220])

    def test_unversioned_writer_replace_and_expiry_cannot_reconnect_old_chain(self):
        self.put(210, STAMP)
        self.put(220, ENTRY)
        self.db.execute('UPDATE series SET payload=payload')
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY+1))
        # A v1.9.0 writer may supply a new stamp but no link to the old value.
        self.db.execute('INSERT INTO series_receipts VALUES(?,?,?,?)', (BTC,OI,STAMP,ENTRY))
        self.put(230, ENTRY+1)
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY))
        self.db.execute('INSERT OR REPLACE INTO series VALUES(?,?,?,?)',
                        (BTC,OI,STAMP,json.dumps({'sumOpenInterest':230})))
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY+2))
        self.put(240, ENTRY+2)
        self.put(250, ENTRY+3)
        self.db.execute('DELETE FROM series')
        self.put(250, ENTRY+3)
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY+3))
        self.assertEqual(self.db.execute('SELECT count(*) FROM series_heads').fetchone()[0], 0)

    def test_bad_revision_is_a_barrier_and_clock_regression_is_ambiguous(self):
        self.put(210, STAMP)
        self.put('NaN', STAMP+1)
        self.put(220, STAMP+2)
        ctx, _ = self.load()
        self.assertEqual([ctx._get(OI, STAMP, STAMP+i) for i in range(1,4)], [210,None,220])
        self.put(240, STAMP+1)
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY))
        self.assertEqual(self.load('latest')[0]._get(OI, STAMP, ENTRY),240)

    def test_missing_link_rejected_and_asof_fingerprint_includes_prior_proof(self):
        self.put(210, STAMP)
        self.put(220, ENTRY)
        before, latest = self.load()[1], self.load('latest')[1]
        self.db.execute('UPDATE series_links SET prior_received=prior_received+1')
        self.assertNotEqual(self.load()[1], before)
        self.assertEqual(self.load('latest')[1], latest)
        self.db.execute('DELETE FROM series_links')
        self.assertIsNone(self.load()[0]._get(OI, STAMP, ENTRY))

    def test_excessive_chains_are_not_silently_truncated(self):
        for i in range(5):
            self.put(200+i, STAMP+i)
        for limit in ('MAX_CHAIN','MAX_REVISIONS'):
            with self.subTest(limit=limit), patch.object(lab_factors,limit,3):
                with self.assertRaisesRegex(ValueError,'修订过多'):
                    self.load()
                self.assertEqual(self.load('aligned')[0]._get(OI,STAMP,ENTRY),204)
