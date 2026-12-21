import argparse
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_archive
import archive
import compaction
import storage


SPEC = importlib.util.spec_from_file_location('mdh_mirror', Path(__file__).resolve().parents[1]/
                                             'skills/marketdatahub-analyst/scripts/mirror.py')
mirror = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mirror)
NOW = 20_000*storage.DAY + 200_000
DAY = storage.event_day(NOW)
DUCK = importlib.util.find_spec('duckdb') is not None
ARROW = importlib.util.find_spec('pyarrow') is not None


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.local = self.root/'mirror'
        self.live = self.root/'live'
        self.db = storage.database(self.live/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        self.manifest = self.local/DAY/'manifest.json'
        self.copies = 0

    def get(self, view, args, *, binary=False):
        if binary:
            self.copies += 1
        return ai_archive.query(self.db, self.live, view, args, NOW)

    def add(self, i, content=None):
        data = content or str(i).encode()
        part = compaction.Part(archive.part_path((DAY,'spot','1m'),i,i), DAY, 'spot', '1m', i, i,
                               1, len(data), hashlib.sha256(data).hexdigest(), NOW)
        path = part.file(self.live)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        with self.db:
            self.db.execute('INSERT INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)', part)
        return path

    def test_registered_only_day_validation_and_limits(self):
        path = self.add(1)
        args = dict(day=DAY,market='spot',kind='1m',first='1',last='1',sha256=hashlib.sha256(b'1').hexdigest())
        self.assertEqual(self.get('part',args), b'1')
        self.assertNotIn(str(path), json.dumps(self.get('manifest',{'day': DAY})))
        for bad in ({'day':'2024-02-30'}, {'day':'../'}, {'day':'9999-01-01'}, {'day':DAY,'file':'x'}):
            with self.assertRaises(ValueError):
                self.get('manifest',bad)
        for bad in ({'market':'../'}, {'kind':'../1m'}, {'first':'0'}, {'day':'2024-01-01'},
                    {'last':'2'}, {'sha256':'f'*64}, {'path':str(path)}):
            with self.assertRaises(ValueError):
                self.get('part',dict(args,**bad))
        with patch.object(ai_archive, 'MAX_PARTS', 0), self.assertRaises(ValueError):
            self.get('manifest',{'day':DAY})
        moved = path.rename(self.live/'unregistered')
        path.symlink_to(moved)
        with self.assertRaises(ValueError):
            self.get('part',args)

    def test_dry_run_reuse_corruption_and_resume(self):
        self.add(1)
        preview = mirror.sync(self,self.local,DAY,True)
        self.assertEqual(preview['downloadBytes'], 1)
        self.assertFalse(self.local.exists())
        mirror.sync(self,self.local,DAY)
        self.assertEqual(mirror.sync(self,self.local,DAY)['downloads'],0)
        self.assertEqual(self.copies,1)
        old = self.manifest.read_bytes()
        self.add(2)
        third = self.add(3)
        third.write_bytes(b'4')
        with self.assertRaises(ValueError):
            mirror.sync(self,self.local,DAY)
        self.assertEqual(self.manifest.read_bytes(),old)
        third.write_bytes(b'3')
        result = mirror.sync(self,self.local,DAY)
        self.assertEqual((result['downloads'],result['reused']), (1,2))
        old = self.manifest.read_bytes()
        with self.db:
            self.db.execute('DELETE FROM archive_parts WHERE first_id=2')
        with self.assertRaisesRegex(ValueError, '缺少已有'):
            mirror.sync(self,self.local,DAY)
        self.assertEqual(self.manifest.read_bytes(),old)

    def test_no_unchecked_files_or_unsafe_local_names(self):
        self.add(1)
        mirror.sync(self,self.local,DAY)
        _, files = mirror.verified_files(self.local, DAY, 'spot', '1m')
        Path(files[0]).write_bytes(b'2')
        with self.assertRaisesRegex(ValueError,'SHA-256'):
            mirror.verified_files(self.local, DAY, 'spot', '1m')
        with self.assertRaises(ValueError):
            mirror.sync(self,self.local,DAY)
        for bad in ('../x','2024-01-32','20240101'):
            with self.assertRaises(ValueError):
                mirror.sync(self,self.local,bad)
        payload = json.loads(self.manifest.read_bytes())
        payload['parts'][0]['sha256'] = '../x'
        with patch.object(self, 'get',return_value=payload), self.assertRaises(ValueError):
            mirror.sync(self,self.local,DAY)
        self.assertFalse((self.local/'x.parquet').exists())

    def test_day_range_and_private_mirror_survive_midflight_catalog_change(self):
        self.add(1)
        mirror.sync(self,self.local,DAY)
        self.add(2)
        old = self.manifest.read_bytes()
        read = self.get

        def on_read(view, args, *, binary=False):
            if binary:
                with self.db:
                    self.db.execute('DELETE FROM archive_parts WHERE first_id=2')
            return read(view,args,binary=binary)

        with patch.object(self,'get',side_effect=on_read), self.assertRaisesRegex(ValueError,'变化'):
            mirror.sync(self,self.local,DAY)
        self.assertEqual(self.manifest.read_bytes(),old)
        parser = argparse.ArgumentParser()
        mirror.add_commands(parser.add_subparsers(dest='command'))
        args = parser.parse_args(['sync-day',DAY,'--dry-run','--days','2','--root',str(self.local)])
        manifest = json.loads(old)
        previous = storage.event_day(NOW-storage.DAY)
        with patch.object(self,'get',side_effect=[manifest,dict(manifest,day=previous)]):
            result = mirror.run(args,self)
            self.assertEqual([d['day'] for d in result['days']], [DAY,previous])
            self.assertEqual(result['downloadBytes'],1)
        args.days = 32
        with self.assertRaises(ValueError):
            mirror.run(args,self)

    def enqueue(self, uid, stamp, source='websocket', price='10', maker=False, symbol='BTCUSDT', received=None):
        data = dict(a=uid, T=stamp, p=price, q='2', m=maker)
        with self.db:
            storage.queue_event(self.db,source,'futures',symbol,'aggTrade',stamp,received or stamp,data,uid)
        with patch.object(archive,'now_ms',return_value=NOW-compaction.HOUR):
            archive.archive_once(self.db,self.live)

    @unittest.skipUnless(DUCK and ARROW,'DuckDB and PyArrow required')
    def test_real_merges_late_repair_receipt_cutoff_and_conflicts(self):
        self.enqueue(100,NOW-5000)
        self.enqueue(102,NOW-3000,maker=True)
        self.enqueue(101,NOW-4000,symbol='ETHUSDT')
        mirror.sync(self,self.local,DAY)
        before = mirror.offline(self.local,DAY,'BTC')
        self.assertEqual((before['rows'],before['missingIds'],before['flow']), (2,1,None))
        self.assertEqual(before['gaps'][0]['first'],'101')
        with patch.object(compaction,'now_ms',return_value=NOW),patch.object(compaction,'RESERVE',0):
            self.assertTrue(compaction.compact_once(self.db,self.live))
        self.enqueue(101,NOW-4000,'rest-repair',received=NOW)
        self.enqueue(100,NOW-5000,'rest-repair',received=NOW)
        mirror.sync(self,self.local,DAY)
        self.assertEqual(len(list(self.manifest.parent.glob('*.parquet'))),6)
        self.assertEqual(mirror.offline(self.local,DAY,'BTC',cutoff=NOW-1)['missingIds'],1)
        result = mirror.offline(self.local,DAY,'BTCUSDT')
        self.assertEqual((result['rows'],result['duplicates'],result['uniqueIds']), (4,1,3))
        self.assertEqual(result['flow'],dict(buyUSDT=40,sellUSDT=20,netUSDT=20))
        self.enqueue(100,NOW-5000,'daily-repair',price='11',received=NOW)
        mirror.sync(self,self.local,DAY)
        result = mirror.offline(self.local,DAY,'BTCUSDT')
        self.assertEqual((result['conflicts'],result['flow']), (1,None))

    @unittest.skipUnless(DUCK and ARROW,'DuckDB and PyArrow required')
    def test_cli_generic_offline_and_no_online_client(self):
        with self.db:
            storage.queue_event(self.db,'websocket','spot','SOLUSDT','depth20',NOW,NOW,{'ok':1})
        archive.archive_once(self.db,self.live)
        parser=argparse.ArgumentParser()
        mirror.add_commands(parser.add_subparsers(dest='command'))
        options=[DAY,'--root',str(self.local)]
        mirror.run(parser.parse_args(['sync-day',*options]),self)
        result = mirror.run(parser.parse_args(['offline',*options,'--market','spot','--symbol','sol',
                                               '--kind','depth20']),None)
        self.assertEqual((result['rows'],result['firstMs']), (1,NOW))

    @unittest.skipUnless(DUCK and ARROW,'DuckDB and PyArrow required')
    def test_invalid_or_empty_not_treated_as_balanced_and_preserves_decimal_conflicts(self):
        self.enqueue(1,NOW,price='1.000000000000000000001')
        self.enqueue(1,NOW,'rest-repair',price='1.000000000000000000002')
        self.enqueue(2,NOW,price='NaN')
        mirror.sync(self,self.local,DAY)
        self.assertIsNone(mirror.offline(self.local,DAY,'SOL')['flow'])
        result = mirror.offline(self.local,DAY,'BTC')
        self.assertEqual((result['conflicts'],result['invalid'],result['flow']), (1,1,None))
