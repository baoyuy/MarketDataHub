import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import archive_metrics as metrics
import capacity


STEP, DAY = capacity.STEP, capacity.DAY
NOW = 20_000*DAY
MIB, GIB = 1024**2, 1024**3


class CapacityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE archive_totals(bytes INTEGER);
            CREATE TABLE archive_savings(id INTEGER PRIMARY KEY,bytes INTEGER);
            INSERT INTO archive_totals VALUES(0);
            INSERT INTO archive_savings VALUES(1,0);
        ''')
        self.db.execute('UPDATE archive_totals SET bytes=?', (10*GIB,))
        self.db.execute('UPDATE archive_savings SET bytes=?', (5*GIB,))
        metrics.initialize_intake(self.db)
        capacity.initialize(self.db)
        mock = patch.object(capacity.shutil, 'disk_usage', return_value=SimpleNamespace(total=100*GIB, free=50*GIB))
        self.disk = mock.start()
        self.addCleanup(mock.stop)

    def history(self, days, disk=2*MIB, archive=MIB, saved=MIB, exclude=()):
        # Backwards from NOW: no files needed. Steps are independent net changes.
        self.db.executemany('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?,?,?)',
                            ((NOW-i*STEP, 100*GIB, 50*GIB-i*disk, 10*GIB-i*archive,
                              0, 0, 0, 5*GIB-i*saved)
                             for i in range(1, days*DAY//STEP+1) if i not in exclude))
        self.db.commit()

    def sample(self, stamp=NOW):
        capacity.sample(self.db, self.root, stamp)
        return capacity.status(self.db, self.root, stamp)

    def test_real_files_throttle_restart_and_no_invented_history(self):
        for name, size in (('market.sqlite3', 1024), ('market.sqlite3-wal', 200),
                           ('stream-spool.sqlite3', 320), ('stream-spool.sqlite3-wal', 11)):
            (self.root/name).write_bytes(b'x'*size)
        result = self.sample()
        self.assertEqual(self.db.execute('SELECT * FROM capacity_samples').fetchone(),
                         (NOW, 100*GIB, 50*GIB, 10*GIB, 1024, 200, 331, 5*GIB))
        self.assertIsNone(result['dailyBytes'])
        self.assertIsNone(result['remainingDays'])
        self.assertEqual(result['projections'], [])
        capacity.initialize(self.db)
        self.disk.reset_mock()
        capacity.sample(self.db, self.root, NOW+STEP-1)
        self.disk.assert_not_called()
        capacity.sample(self.db, self.root, NOW+STEP)
        self.assertEqual(self.db.execute('SELECT count(*) FROM capacity_samples').fetchone(), (2,))

    def test_net_disk_rate_reserve_projection_and_bounded_history(self):
        self.history(8)
        result = self.sample()
        self.assertEqual(self.db.execute('SELECT count(*) FROM capacity_samples').fetchone(), (7*DAY//STEP+3,))
        self.assertEqual(result['week'], result['day'])
        self.assertEqual(result['day'], dict(diskBytes=576*MIB, dataBytes=288*MIB, archiveBytes=288*MIB,
                                            dbBytes=0, walBytes=0, spoolBytes=0, savedBytes=288*MIB))
        self.assertEqual(result['reserveBytes'], 10*GIB)
        self.assertEqual(result['dailyBytes'], 576*MIB)
        self.assertEqual(result['remainingDays'], 71.1)
        self.assertEqual([p['days'] for p in result['projections']], [30, 90, 180, 365])
        self.assertEqual(result['projections'][0]['shortfallBytes'], 0)
        for p in result['projections']:
            self.assertEqual(p['bytes'],p['days']*576*MIB)
            enlarged = 100*GIB + p['shortfallBytes']
            used = 50*GIB + p['bytes']
            self.assertGreaterEqual(enlarged*9, used*10)
            if p['shortfallBytes']:
                self.assertLess((enlarged-1)*9, used*10)
        self.assertFalse(result['warning'])
        self.disk.return_value.free = 12*GIB
        self.assertIn('7 天', capacity.warning(self.db,self.root,NOW))
        self.disk.return_value.free = GIB
        self.assertIn('磁盘', capacity.warning(self.db,self.root,NOW))
        self.assertEqual(capacity.status(self.db,self.root,NOW)['remainingDays'], 0)

    def test_expansion_honours_minimum_reserve_then_scales_with_larger_volume(self):
        self.disk.return_value = SimpleNamespace(total=8*GIB, free=2*GIB)
        self.history(1, disk=MIB//4, archive=0)
        self.db.execute('UPDATE capacity_samples SET total=?,used=used-?,archive=0', (8*GIB,44*GIB))
        self.db.execute('UPDATE archive_totals SET bytes=0')
        result = self.sample()
        self.assertEqual(result['reserveBytes'], GIB)
        self.assertEqual(result['projections'][0]['shortfallBytes'], 30*72*MIB-GIB)
        later = result['projections'][1]
        self.assertGreater(later['shortfallBytes'], later['bytes']-GIB)
        self.assertGreaterEqual((8*GIB+later['shortfallBytes'])*9, (6*GIB+later['bytes'])*10)

    def test_data_growth_beneath_disk_cleanup_and_short_lived_outlier(self):
        self.history(1, disk=-3*MIB)
        self.db.execute('UPDATE capacity_samples SET used=?, wal=? WHERE stamp=?', (80*GIB,15*GIB,NOW-STEP))
        result = self.sample()
        self.assertIsNone(result['week'])
        self.assertFalse(result['spike'])
        self.assertEqual(result['day']['diskBytes'], -864*MIB)
        self.assertEqual(result['day']['walBytes'], 0)
        self.assertEqual(result['dailyBytes'], 288*MIB)

    def test_decreasing_series_does_not_claim_an_infinite_lifetime(self):
        self.history(1, disk=0, archive=-MIB)
        result = self.sample()
        self.assertEqual(result['day']['dataBytes'], -288*MIB)
        self.assertIsNone(result['remainingDays'])
        self.assertIsNone(result['dailyBytes'])
        self.assertEqual(result['projections'], [])

    def test_stale_resized_and_rewound_cannot_reuse_estimate(self):
        self.history(1)
        self.assertTrue(self.sample()['dailyBytes'])
        self.assertFalse(capacity.status(self.db, self.root, NOW+4*STEP)['projections'])
        self.assertFalse(capacity.status(self.db, self.root, NOW-STEP)['projections'])
        self.disk.return_value.total *= 2
        self.assertFalse(capacity.status(self.db, self.root, NOW)['projections'])
        self.assertIsNone(self.sample(NOW+STEP)['dailyBytes'])
        self.disk.return_value.total //= 2
        self.assertIsNone(self.sample(NOW+2*STEP)['dailyBytes'])
        self.sample(NOW-STEP)
        self.assertEqual(self.db.execute('SELECT stamp FROM capacity_samples').fetchall(), [(NOW-STEP,)])

    def test_lost_hour_and_sparse_samples(self):
        self.history(1, exclude=range(100,112))
        self.assertIsNone(self.sample()['day'])
        self.db.execute('DELETE FROM capacity_samples')
        self.history(1, exclude=range(2,288,3))
        self.assertIsNone(self.sample()['day'])

    def test_coverage_uses_only_intervals_in_window_and_actual_elapsed_time(self):
        # 244 out of 288 in-window intervals is under 85%, even with extra
        # measurements just before the boundary. 245 is sufficient.
        self.history(2, exclude=range(2,266,6))
        self.assertIsNone(self.sample()['day'])
        self.db.execute('DELETE FROM capacity_samples')
        self.history(2, exclude=range(2,260,6))
        self.assertEqual(self.sample()['day']['diskBytes'], 576*MIB)
        jittered = [(NOW-i*313_000, 2*GIB-i*313_000, 0, 0, 0, 0, 0) for i in range(277, -1, -1)]
        self.assertEqual(capacity._trend(jittered,DAY)['diskBytes'], DAY)

    def test_recent_burst_warns_but_week_rate_wins(self):
        self.history(7)
        self.db.execute('UPDATE capacity_samples SET used=used-? WHERE stamp<=?', (GIB, NOW-6*STEP))
        result = self.sample()
        self.assertTrue(result['spike'])
        self.assertIn('突增',result['warning'])
        self.assertLess(result['week']['diskBytes'],result['day']['diskBytes'])
        self.assertEqual(result['dailyBytes'],result['week']['diskBytes'])

    def test_classified_intake_uses_commit_day_and_preserves_byte_totals(self):
        day, prior = metrics._day(NOW), metrics._day(NOW-DAY)
        with self.db:
            metrics.intake(self.db, NOW, 'futures', 'trade', 3, 101, ({'BTC':2,'ETH':1},3,0), event_day=prior)
            metrics.intake(self.db, NOW, 'spot', 'trade', 2, 35, ({'BTC':2},2,0), event_day=day)
            metrics.intake(self.db, NOW, 'spot', 'book', 1, 70, ({'ETH':1},1,0), event_day=day)
        metrics.intake(self.db, NOW, 'spot', 'book', 1, 70, ({'ETH':1},1,0), event_day=prior)
        self.db.rollback()  # the writer failed after updating the metrics
        expected = dict(day=day, rows=6, bytes=206, lateRows=3, lateBytes=101)
        self.assertEqual(self.sample()['days'], [expected])
        self.db.execute('PRAGMA query_only=ON')
        detail = capacity.intake(self.db,NOW,{'day':day})
        self.assertEqual(detail, dict(expected,
            symbols=[dict(name='ETH', rows=2, bytes=104),dict(name='BTC', rows=4, bytes=102)],
            kinds=[dict(name='futures:trade', rows=3, bytes=101),dict(name='spot:book', rows=1, bytes=70),
                   dict(name='spot:trade', rows=2, bytes=35)]))
        self.assertIsNone(capacity.intake(self.db,NOW,{'day':prior})['rows'])

    def test_rolling_upgrade_unknown_classification_and_no_disk_access(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        day = metrics._day(NOW)
        for old in (None, db):
            self.assertFalse(capacity.warning(old,self.root,NOW))
            self.assertEqual(capacity.status(old,self.root,NOW)['days'], [])
            self.assertIsNone(capacity.intake(old,NOW,dict(day=day))['bytes'])
        db.execute('''CREATE TABLE archive_intake(day TEXT,market TEXT,kind TEXT,symbol TEXT,rows INTEGER,
                      bytes INTEGER,PRIMARY KEY(day,market,kind,symbol)) WITHOUT ROWID''')
        with db:
            metrics.intake(db, NOW, 'spot', 'book', 1, 22, ({'BTC':1},1,0))
        db.execute('PRAGMA query_only=ON')
        self.assertIsNone(capacity.status(db,self.root,NOW)['days'][0]['lateBytes'])
        self.assertEqual(capacity.intake(db,NOW,dict(day=day))['bytes'], 22)
        db.execute('PRAGMA query_only=OFF')
        metrics.initialize_intake(db)
        with db:
            metrics.intake(db, NOW, 'spot', 'book', 1, 10, ({'BTC':1},1,0), event_day=day)
        self.disk.side_effect = OSError('no mount')
        result = capacity.status(db,self.root,NOW)
        self.assertIn('无法读取',result['warning'])
        self.assertIsNone(result['freeBytes'])
        self.assertEqual(result['days'], [dict(day=day, rows=2, bytes=32, lateRows=None, lateBytes=None)])
        self.assertIsNone(capacity.intake(db,NOW,dict(day=day))['lateRows'])

    def test_recent_days_range_historical_lookup_and_index_only_refresh(self):
        with self.db:
            for i in range(31):
                stamp = NOW-i*DAY
                metrics.intake(self.db,stamp,'spot','trade',1,i+1,({'BTC':1},1,0),event_day=metrics._day(stamp))
        result = self.sample()
        self.assertEqual([row['day'] for row in result['days']], [metrics._day(NOW-i*DAY) for i in range(30)])
        self.assertEqual(capacity.intake(self.db,NOW,dict(day=metrics._day(NOW-30*DAY)))['bytes'],31)
        for bad in ('2024-02-30', '2024-02-1', metrics._day(NOW+DAY), '2030-01-01', None, 123):
            with self.assertRaises(ValueError):
                capacity.intake(self.db,NOW,dict(day=bad))

        def deny_scans(action, table, *_):
            if action == sqlite3.SQLITE_READ and table not in ('sqlite_master', 'capacity_report'):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(deny_scans)
        self.db.execute('PRAGMA query_only=ON')
        self.assertEqual(capacity.status(self.db,self.root,NOW), result)
        self.assertFalse(capacity.warning(self.db,self.root,NOW))
