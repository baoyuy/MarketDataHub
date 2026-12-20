import csv
import importlib.util
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import archive
import compaction
import history
import storage


DAY = storage.DAY
START = 1782864000000  # 2026-07-01 UTC
TODAY = storage.event_day(START)
NOW = START+DAY
HAS_ARROW = importlib.util.find_spec('pyarrow') is not None


class HistoryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        path = self.root/'market.sqlite3'
        self.db = storage.database(path, initialize=True)
        self.addCleanup(self.db.close)
        self.reader = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
        self.reader.execute('PRAGMA query_only=ON')
        self.addCleanup(self.reader.close)

    def page(self, **params):
        self.reader.execute('BEGIN')
        try:
            return history.query(self.reader, self.root, {'start': TODAY, 'symbol': 'ADAUSDT', **params}, NOW)
        finally:
            self.reader.rollback()

    def bars(self):
        for frame, value in [('1m', '0.210000'), ('spot_1m', '0.2200')]:
            rows = [[t, value, '1.30', '0.10', '0.40', '100', t+59999, '96.50', 60, '43', '32', '0']
                    for t in (START-60000, START, START+120000, NOW-60000, NOW)]
            self.db.executemany('INSERT INTO candles VALUES(?,?,?,?)',
                                [('ADAUSDT', frame, row[0], storage.encode(row)) for row in rows])
        self.db.commit()

    def test_unwatched_history_utc_boundaries_gaps_and_spot(self):
        self.bars()
        result = self.page(frame='1m', end=storage.event_day(NOW))
        self.assertEqual([row['openMs'] for row in result['rows']], [START, START+120000, NOW-60000])
        self.assertEqual(result['gaps'], 1437)
        self.assertEqual(result['rows'][0]['open'], '0.210000')
        self.assertEqual(result['rows'][0]['takerBuyQuoteVolume'], '32')
        self.assertIsNone(result['next'])
        self.assertEqual(self.page(market='spot', frame='1m')['rows'][0]['open'], '0.2200')
        self.assertEqual(self.page(frame='1m', symbol='ETHUSDT')['rows'], [])
        self.assertEqual(self.page(frame='1m', start=storage.event_day(NOW))['rows'], [])

    def test_whole_day_coverage_counts_both_edges_once_even_in_partial_export(self):
        with self.db:
            self.db.execute("INSERT INTO coverage_windows VALUES('ADAUSDT','futures',?,NULL)", (START,))
            for m in range(720, 780):
                t = START+m*60000
                bar = [t, '1', '2', '1', '2', '5', t+59999, '8', 10, '4', '6']
                self.db.execute("INSERT INTO candles VALUES('ADAUSDT','1m',?,?)", (t, storage.encode(bar)))
        first = self.page(frame='1m')
        self.assertEqual(first['gaps'], 0)
        self.assertEqual(first['coverage'], dict(closed=1440, present=60, gaps=1380, leadingGaps=720,
            trailingGaps=660, expected=1440, covered=60, missing=1380, unknown=0, afterCutoff=0,
            windowsLimited=False))
        with patch.object(history, 'BAR_LIMIT', 2):
            args = self.batch('2', frame='1m')
            with patch.object(history, '_coverage', wraps=history._coverage) as summarize:
                preview = self.page(**args)
                self.assertEqual(summarize.call_count, 1)
            self.assertEqual(preview['coverage'], first['coverage'])
            self.assertFalse(preview['includesAllRows'])
            self.assertEqual(preview['rows'], 4)
            after = self.page(frame='1m', cursor=str(preview['next']), until=str(preview['until']))
            self.assertEqual(after['coverage'], first['coverage'])
            with self.db:
                self.db.execute('UPDATE coverage_windows SET end=?', (NOW-60000,))
            # A revised expected range must invalidate even a byte-identical page's ZIP preview.
            with self.assertRaisesRegex(ValueError, '重新查询'):
                self.page(**args, digest=preview['digest'], format='csv')

    def test_coverage_uses_only_whole_known_periods_and_honors_snapshot_cutoff(self):
        self.bars()
        with self.db:
            self.db.executemany("INSERT INTO coverage_windows VALUES('ADAUSDT','futures',?,?)",
                                [(START+1, START+4*60000-1), (START+5*60000, None)])
        q = dict(frame='1m', until=str(START+6*60000))
        result = self.page(**q)['coverage']
        self.assertEqual(result, dict(closed=6, present=2, gaps=4, leadingGaps=0, trailingGaps=3,
            expected=3, covered=1, missing=2, unknown=3, afterCutoff=1434, windowsLimited=False))
        with patch.object(history, 'WINDOW_LIMIT', 1):
            limited = self.page(**q)['coverage']
            self.assertTrue(limited['windowsLimited'])
            self.assertIsNone(limited['missing'])
        spot = self.page(**q, market='spot')['coverage']
        self.assertEqual(spot['unknown'], 6)
        self.assertIsNone(spot['expected'])
        self.assertIsNone(spot['missing'])
        with self.db:
            self.db.execute('DROP TABLE coverage_windows')  # Legacy volume.
        self.assertEqual(self.page(**q)['coverage'], spot)

    def test_weekly_coverage_selects_monday_opens_and_requires_a_full_known_week(self):
        monday = START-9*DAY
        with self.db:
            self.db.execute("INSERT INTO coverage_windows VALUES('ADAUSDT','futures',?,?)",
                            (monday, monday+7*DAY))
        query = dict(frame='1w', start=storage.event_day(monday))
        empty = self.page(**query)['coverage']
        self.assertEqual((empty['closed'], empty['expected'], empty['missing']), (1, 1, 1))
        self.assertIsNone(empty['leadingGaps'])  # All empty: no anchor, no double counting.
        self.assertIsNone(empty['trailingGaps'])
        current = self.page(**query, end=TODAY)['coverage']
        self.assertEqual((current['closed'], current['afterCutoff']), (1, 1))
        midweek = self.page(frame='1w', start=storage.event_day(monday+DAY))['coverage']
        self.assertEqual((midweek['closed'], midweek['afterCutoff']), (0, 0))
        with self.db:
            self.db.execute('UPDATE coverage_windows SET end=end-1')
        self.assertIsNone(self.page(**query)['coverage']['missing'])

    def test_paging_and_csv_are_scoped_to_same_page(self):
        self.bars()
        with patch.object(history, 'BAR_LIMIT', 2):
            first = self.page(frame='1m')
            args = dict(frame='1m', cursor=str(first['next']), until=str(first['until']))
            second = self.page(**args)
            self.assertIsNone(second['next'])
            self.assertEqual(second['boundaryGaps'], 1436)
            self.assertEqual(second['gaps'], 0)
            self.assertEqual(self.page(**dict(args, cursor=str(START+60000)))['boundaryGaps'], 0)
            self.assertEqual([row['openMs'] for row in second['rows']], [NOW-60000])
            filename, mime, data = self.page(**args, format='csv')
        self.assertTrue(filename.endswith('.csv'))
        self.assertIn('text/csv', mime)
        rows = list(csv.DictReader(io.StringIO(data.decode('utf-8-sig'))))
        self.assertEqual(rows, [{k: str(v) for k, v in row.items()} for row in second['rows']])

    def test_validation_and_no_database(self):
        for params in [dict(frame='2d'), dict(frame='1h', market='spot'), dict(symbol='../../foo'),
                       dict(market='us'), dict(start='2026-02-29'), dict(start='20260201'),
                       dict(start='2021-01-01', end=TODAY), dict(end='2020-01-01'),
                       dict(cursor='-1'), dict(until='9999999999999999999'), dict(source='archive_parts'),
                       dict(source='events', kind='../file'), dict(source='events', end=storage.event_day(NOW)),
                       dict(format='jsonl'), dict(file='a'), dict(format='csv')]:
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.page(**params)
        self.assertRaisesRegex(ValueError, '未挂载', history.query, None, self.root, {}, NOW)
        self.assertEqual(history.query(None, self.root, {'source': 'options'}, NOW)['symbols'], [])

    def test_export_uses_the_displayed_batch_or_requests_a_refresh(self):
        self.bars()
        page = self.page(frame='1m')
        args = dict(frame='1m', format='csv', snapshot=page['snapshot'], until=str(page['rows'][-1]['openMs']+1))
        self.assertIn(b'0.210000', self.page(**args)[2])
        with self.db:
            self.db.execute("UPDATE candles SET payload=replace(payload,'0.210000','0.220000') WHERE opened=?", (START,))
        with self.assertRaisesRegex(ValueError, '重新查询'):
            self.page(**args)
        self.assertEqual(self.page(frame='1m', cursor=str(2**63-1))['rows'], [])

    def batch(self, count='8', **params):
        page = self.page(**params)
        return dict(params, until=str(page['until']), snapshot=page['snapshot'], batch=count)

    def test_csv_bundle_is_bounded_and_has_resume_cursor_and_gaps(self):
        self.bars()
        with patch.object(history, 'BAR_LIMIT', 1):
            args = self.batch('2', frame='1m')
            preview = self.page(**args)
            self.assertEqual(preview['rows'], 2)
            self.assertEqual(preview['coverage']['present'], 3)
            self.assertFalse(preview['includesAllRows'])
            self.assertEqual(preview['pages'][1]['boundaryGaps'], 1)
            self.assertEqual(preview['next'], START+120000)
            name, mime, data = self.page(**args, digest=preview['digest'], format='csv')
            self.assertTrue(name.endswith('-csv.zip'))
            self.assertEqual(mime, 'application/zip')
            with zipfile.ZipFile(io.BytesIO(data)) as volume:
                self.assertEqual(volume.namelist(), ['01.csv', '02.csv', 'manifest.json'])
                self.assertEqual(json.loads(volume.read('manifest.json')), dict(preview, format='csv'))
                opens = [int(next(csv.DictReader(io.StringIO(volume.read(f).decode('utf-8-sig'))))['openMs'])
                         for f in volume.namelist()[:-1]]
                self.assertEqual(opens, [START, START+120000])
            after = self.page(frame='1m', cursor=str(preview['next']), until=str(preview['until']))
            self.assertEqual([r['openMs'] for r in after['rows']], [NOW-60000])
            self.assertIsNone(after['next'])

    def test_batch_refuses_later_page_revision_and_unsafe_bounds(self):
        self.bars()
        with patch.object(history, 'BAR_LIMIT', 2):
            args = self.batch(frame='1m')
            preview = self.page(**args)
            export = dict(args, format='csv', digest=preview['digest'])
            for updates in [dict(batch='0'), dict(batch='9'), dict(batch='20000000000000000000'),
                            dict(format='json'), dict(format='xml'), dict(source='options'), dict(digest='wrong')]:
                with self.subTest(updates=updates), self.assertRaises(ValueError):
                    self.page(**dict(export, **updates))
            for key in ('until', 'snapshot', 'digest', 'batch'):
                with self.subTest(missing=key), self.assertRaises(ValueError):
                    self.page(**{k: v for k, v in export.items() if k != key})
            with patch.object(history, 'BUNDLE_BUDGET', 100), self.assertRaisesRegex(ValueError, '过大'):
                self.page(**export)
            with self.db:
                self.db.execute("UPDATE candles SET payload=replace(payload,'0.210000','0.220000') WHERE opened=?", (NOW-60000,))
            with self.assertRaisesRegex(ValueError, '重新查询'):
                self.page(**export)
            with self.assertRaisesRegex(ValueError, '重新查询'):
                self.page(**dict(args, snapshot='stale'))

    def test_candle_preview_pins_one_snapshot_until_last_page(self):
        self.bars()
        real = history._bars
        revised = False

        def revise(*args, **kwargs):
            nonlocal revised
            result = real(*args, **kwargs)
            if not revised:
                with self.db:
                    self.db.execute("UPDATE candles SET payload=replace(payload,'0.210000','0.230000') WHERE opened=?", (NOW-60000,))
                revised = True
            return result

        with patch.object(history, 'BAR_LIMIT', 2):
            args = self.batch(frame='1m')
            original = self.page(**args)
            self.assertTrue(original['includesAllRows'])
            with patch.object(history, '_bars', side_effect=revise):
                self.assertEqual(self.page(**args), original)
            self.assertNotEqual(self.page(**args), original)

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_parquet_returns_typed_closed_rows(self):
        import pyarrow.parquet as pq
        self.bars()
        filename, mime, data = self.page(frame='1m', format='parquet')
        self.assertTrue(filename.endswith('.parquet'))
        self.assertEqual(mime, 'application/vnd.apache.parquet')
        self.assertEqual(pq.ParquetFile(io.BytesIO(data)).read().to_pylist(), self.page(frame='1m')['rows'])

    def archive(self, symbol='ADAUSDT', market='futures'):
        with self.db:
            for index in range(3):
                storage.queue_event(self.db, 'websocket', market, symbol, 'aggTrade', START+index, NOW,
                                    {'id': index, 'payload': '原始值'}, '=1+2' if not index else None)
        archive.archive_once(self.db, self.root)

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_exchange_wide_symbols_can_be_queried_without_subscribing(self):
        self.archive('中文USDT')
        self.assertIn('中文USDT', self.page(source='options')['symbols'])
        args = dict(source='events', symbol='中文USDT', kind='aggTrade')
        self.assertEqual(len(self.page(**args)['rows']), 3)
        self.assertTrue(self.page(**args, format='csv')[0].startswith('中文USDT-'))

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_raw_cursor_survives_compaction_and_late_arrivals(self):
        self.archive()
        self.archive('ETHUSDT')
        self.archive()
        self.archive(market='spot')
        args = dict(source='events', kind='aggTrade')
        with patch.object(history, 'EVENT_LIMIT', 2):
            first = self.page(**args)
        self.assertEqual([row['id'] for row in first['rows']], [1, 2])
        self.assertEqual(first['until'], 9)
        self.archive()
        parts = [p for p in compaction._catalog(self.db, '') if p.market == 'futures']
        with patch.object(compaction, 'RESERVE', 0):  # the test tmpfs may be smaller than the production reserve
            compaction._merge(self.db, self.root, parts, False)
        csv_bytes = self.page(**args, until='2', snapshot=first['snapshot'], format='csv')[2]
        self.assertEqual(len(list(csv.DictReader(io.StringIO(csv_bytes.decode('utf-8-sig'))))), 2)
        second = self.page(**args, cursor=str(first['next']), until=str(first['until']))
        self.assertEqual([row['id'] for row in second['rows']], [3, 7, 8, 9])
        self.assertIsNone(second['next'])
        self.assertEqual(len(self.page(**args, market='spot')['rows']), 3)
        self.assertEqual(self.page(source='options')['kinds']['futures'], ['aggTrade'])
        self.assertIn('ADAUSDT', self.page(source='options')['symbols'])
        original = self.page(**args)['rows']
        parquet = self.page(**args, format='parquet')[2]
        self.assertEqual(archive.read_table(parquet).to_pylist(), original)
        data = self.page(**args, format='csv')[2].decode('utf-8-sig')
        row = next(csv.DictReader(io.StringIO(data)))
        self.assertEqual(row['event_key'], "'=1+2")
        self.assertEqual(json.loads(row['payload'])['payload'], '原始值')

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_raw_sparse_pages_and_bad_files(self):
        self.archive('ETHUSDT')
        self.archive()
        args = dict(source='events', kind='aggTrade')
        with patch.object(history, 'PART_LIMIT', 1):
            first = self.page(**args)
            second = self.page(**args, cursor=str(first['next']))
        self.assertFalse(first['rows'])
        self.assertEqual(first['next'], 3)
        self.assertEqual(len(second['rows']), 3)
        part = next(compaction._catalog(self.db, ''))
        path = part.file(self.root)
        backup = path.rename(self.root/'backup.parquet')
        with self.assertRaisesRegex(ValueError, '校验失败'):
            self.page(**args)
        path.symlink_to(backup)
        with self.assertRaisesRegex(ValueError, '校验失败'):
            self.page(**args)
        self.assertEqual(self.page(**args, market='spot')['rows'], [])

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_parquet_bundle_crosses_sparse_pages_and_detects_compaction(self):
        self.archive('ETHUSDT')
        self.archive()
        self.archive('ETHUSDT')
        self.archive()
        with patch.object(history, 'PART_LIMIT', 1):
            args = self.batch(source='events', kind='aggTrade')
            preview = self.page(**args)
            self.assertEqual([p['rows'] for p in preview['pages']], [0, 3, 0, 3])
            self.assertIsNone(preview['next'])
            self.assertEqual(preview['until'], 12)
            self.archive()  # Late arrival in the same UTC partition is not part of this query.
            export = dict(args, digest=preview['digest'], format='parquet')
            name, mime, data = self.page(**export)
            self.assertTrue(name.endswith('-parquet.zip'))
            with zipfile.ZipFile(io.BytesIO(data)) as volume:
                self.assertEqual(volume.namelist(), ['02.parquet', '04.parquet', 'manifest.json'])
                self.assertEqual(json.loads(volume.read('manifest.json')), dict(preview, format='parquet'))
                ids = [r['id'] for f in volume.namelist()[:-1] for r in archive.read_table(volume.read(f)).to_pylist()]
                self.assertEqual(ids, [4,5,6,10,11,12])
            parts = list(compaction._catalog(self.db, ''))
            with patch.object(compaction, 'RESERVE', 0):
                compaction._merge(self.db, self.root, parts, False)
            with self.assertRaisesRegex(ValueError, '重新查询'):
                self.page(**export)

    @unittest.skipUnless(HAS_ARROW, 'pyarrow is installed in the container and CI')
    def test_merge_during_catalog_seek_cannot_turn_a_partial_volume_into_complete(self):
        for _ in range(3):
            self.archive()
        scans = 0

        def merge_during_scan(sql):
            nonlocal scans
            if 'AND last_id>' not in sql:
                return
            scans += 1
            # A merge moves the third page below the path returned by the
            # preceding seek. Old files are retired before the query reads them.
            if scans == 3:
                compaction._merge(self.db, self.root, list(compaction._catalog(self.db, '')), False)

        with patch.object(compaction, 'RESERVE', 0), patch.object(history, 'PART_LIMIT', 1):
            args = self.batch(source='events', kind='aggTrade')
            self.reader.set_trace_callback(merge_during_scan)
            with self.assertRaisesRegex(ValueError, '校验失败'):
                self.page(**args)
            self.assertEqual(scans, 3)
            self.assertEqual(len(list(compaction._catalog(self.db, ''))), 1)
