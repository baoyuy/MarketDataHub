import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import collector
import gap_jobs
import maintenance
import operations
import pressure
import quality
import storage


class PressureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = storage.database(self.root/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.now = storage.now_ms()

    def test_relative_absolute_thresholds_hysteresis_and_failure(self):
        gib = pressure.GIB
        self.assertEqual([pressure.classify(100*gib, n*gib) for n in (20,19,10,9,5,4)], [0,1,1,2,2,3])
        self.assertEqual(pressure.classify(4*gib, gib-1), 2)
        self.assertEqual(pressure.classify(4*gib, gib//2-1), 3)
        with patch('pressure.shutil.disk_usage') as disk:
            disk.side_effect = [SimpleNamespace(total=100*gib,free=n*gib) for n in (9,10,11,20,21)] + [OSError()]
            self.assertEqual([pressure.level(self.root) for _ in range(6)], [2,2,1,1,0,2])

    def test_live_pause_resume_and_alert_level(self):
        with patch('pressure.shutil.disk_usage') as disk:
            for level,free in ((2,8),(3,4),(0,30)):
                disk.return_value = SimpleNamespace(total=100*pressure.GIB, free=free*pressure.GIB)
                with self.db:
                    storage.put(self.db,'','collector',self.now,dict(diskLevel=level))
                _, issues = operations.conditions(self.db,self.root,self.now)
                self.assertEqual(issues.get('磁盘容量',(0,))[0],level)
                self.assertEqual(bool(gap_jobs._pressure(self.db,self.now)), bool(level))
                info = maintenance.status(self.db,self.root,self.now)
                self.assertEqual(info['capacity']['pressure']['level'],level)
                repair = next(s for s in info['services'] if s['name']=='成交修补')
                self.assertEqual('磁盘保护暂停' in repair['detail'],level==3)
                tasks = {task for _,task,_ in collector.jobs(['BTCUSDT'],self.now,level)}
                self.assertIn('ticker',tasks)
                self.assertEqual('series_repair' in tasks,level<2)

    def test_daily_work_yields_before_recent_repair(self):
        for level,recent,allowed in ((2,False,False),(2,True,True),(3,True,False)):
            stop = Mock()
            stop.is_set.side_effect = [False,True]
            with patch('quality.storage.database',return_value=storage.database(self.root/'market.sqlite3')), \
                 patch('quality.pressure.level',return_value=level), patch('quality.check_one') as daily, \
                 patch('quality.trade_repair.repair_one') as repair:
                quality.run(stop,Mock(),recent)
                daily.assert_not_called()
                self.assertEqual(repair.called,allowed)
