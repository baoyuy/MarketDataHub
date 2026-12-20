import sqlite3
import tempfile
import unittest
from pathlib import Path

import quality_evidence as evidence
import storage


S = 'BTCUSDT'
START = storage.frame_start('1w', 20000*storage.DAY)
NOW = START+7*storage.DAY
DAY = storage.event_day(START)


def bar(close='100', opened=START, frame='1m'):
    return [opened,'100','110','90',close,'3',opened+storage.WIDTH[frame]-1,'300',4,'2','200','0']


class QualityEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = storage.database(Path(temp.name)/'market.sqlite3',initialize=True)
        self.addCleanup(self.db.close)
        evidence.initialize(self.db)

    def revisions(self, **args):
        req = dict(view='revisions',symbol=S,market='futures',frame='1m',day=DAY)
        return evidence.query(self.db,NOW,{**req,**args})

    def diff(self, job='1', **args):
        return evidence.query(self.db,NOW,dict(view='diff',id=job,**args))

    def test_numeric_equality_and_job_snapshot(self):
        local = bar('100.0000')
        local[11] = 'anything'
        with self.db:
            self.assertFalse(evidence.record(self.db,1,START,storage.encode(local),bar()))
            local[2],local[4],local[9] = '108','98','1'
            self.assertTrue(evidence.record(self.db,1,START,storage.encode(local),bar()))
            self.assertTrue(evidence.record(self.db,2,START,storage.encode(bar('101')),bar()))
            storage.save_bars(self.db,S,'1m',[bar('102')],NOW)
        self.db.execute('PRAGMA query_only=1')
        self.assertEqual(self.diff()['rows'], [dict(opened=START,local=local,official=bar(),fields=[2,4,9])])
        self.assertEqual(self.diff('2')['rows'][0]['local'][4],'101')
        self.assertEqual(self.diff('3')['total'],0)

    def test_non_finite_malformed_and_precise_inputs_keep_raw_evidence(self):
        json_bar = storage.encode(bar('98'))
        malformed = ['bad', '[]', '[[[]]]', '{"x":1}', '["\\ud800"]', '['*1100+']'*1100,
                     json_bar.replace('"98"','NaN'),json_bar.replace('"98"','1e400'),
                     json_bar.replace('"98"','100.0000000000000000000001')]
        with self.db:
            for k,raw in enumerate(malformed):
                self.assertTrue(evidence.record(self.db,1,START+k,raw,bar()))
        records = self.diff()
        self.assertEqual(records['total'],len(malformed))
        storage.encode(records).encode('utf-8')
        self.assertEqual(records['rows'][-1]['fields'],[4])
        self.assertEqual(records['rows'][-1]['local'][4],'100.0000000000000000000001')
        self.assertEqual(records['rows'][0]['fields'],list(range(11)))
        self.assertEqual([v for v, in self.db.execute('SELECT local FROM official_diffs ORDER BY opened')],malformed)

    def test_evidence_and_job_rollback_together_and_pages_do_not_overlap(self):
        self.db.execute('BEGIN IMMEDIATE')
        evidence.record(self.db,1,START,'broken',bar())
        self.db.rollback()
        self.assertEqual(self.diff()['total'],0)
        with self.db:
            for n in reversed(range(53)):
                t = START+n*storage.MINUTE
                evidence.record(self.db,1,t,storage.encode(bar('98',t)),bar('99',t))
        first,rest = self.diff(),self.diff(offset='50')
        self.assertEqual([first['total'],first['limit'],len(first['rows']),len(rest['rows'])],[53,50,50,3])
        self.assertEqual(rest['rows'][0]['opened'],START+50*storage.MINUTE)

    def test_correction_chain_works_across_page_and_returns_every_version_once(self):
        with self.db:
            for n in range(53):
                storage.save_bars(self.db,S,'1m',[bar(str(100+n%2))],NOW,received=NOW+n)
            storage.save_bars(self.db,S,'1m',[bar('99',START+60000)],NOW)
        self.db.execute('PRAGMA query_only=1')
        first,rest = self.revisions(),self.revisions(offset='50')
        self.assertEqual([first['total'],first['limit'],len(rest['rows'])],[53,50,3])
        for i,row in enumerate(reversed(first['rows']+rest['rows'])):
            self.assertEqual(row,dict(opened=START,revision=i,received=NOW+i,source='rest',bar=bar(str(100+i%2))))

    def test_preledger_previous_is_not_given_a_fake_receipt_or_source(self):
        with self.db:
            self.db.execute('INSERT INTO candles VALUES(?,?,?,?)',(S,'1m',START,storage.encode(bar('98'))))
            self.db.execute('DELETE FROM candle_revisions')  # Original predates the ledger.
            storage.save_bars(self.db,S,'1m',[bar('99')],NOW,source='websocket',received=NOW-10)
            self.db.execute('UPDATE candles SET payload=?',(storage.encode(bar('101')),))  # Older writer.
        latest,first,original = self.revisions()['rows']
        self.assertEqual(original,dict(opened=START,revision=0,received=None,source='legacy',bar=bar('98')))
        self.assertEqual(first,dict(opened=START,revision=1,received=NOW-10,source='websocket',bar=bar('99')))
        self.assertEqual(latest,dict(opened=START,revision=2,received=None,source='legacy',bar=bar('101')))

    def test_all_intervals_market_and_utc_boundaries(self):
        for market,frames in [('futures',storage.WIDTH),('spot',('1m','5m'))]:
            for frame in frames:
                key = ('spot_' if market=='spot' else '')+frame
                with self.db:
                    for close in ['99','100' if market=='spot' else '102']:
                        storage.save_bars(self.db,S,key,[bar(close,frame=frame)],NOW)
                rows = self.revisions(market=market,frame=frame)['rows']
                self.assertEqual([row['bar'][4] for row in rows],[close,'99'])
                self.assertEqual(self.revisions(day=storage.event_day(START+storage.DAY),frame=frame,market=market)['total'],0)
        req = dict(view='revisions',market='futures',symbol=S,frame='1w',day=DAY)
        self.assertFalse(evidence.query(self.db,NOW-1,req)['rows'])

    def test_unknown_history_empty_and_bad_params_rejected(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        for db in (old,None):
            for args in (dict(view='diff',id='1'),dict(view='revisions',market='spot',symbol=S,day=DAY,frame='5m')):
                self.assertEqual(evidence.query(db,NOW,args),dict(rows=[],offset=0,total=0,limit=50))
        for args in [{'view':'untrusted'}, {'symbol':'abc'}, {'market':'spot','frame':'15m'}, {'market':'any'},
                     {'day':'2024-02-30'}, {'day':storage.event_day(NOW)}, {'offset':'-1'}, {'offset':1}, {'x':'1'}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.revisions(**args)
        for job in ('0', '-1', str(2**63), '1 OR 1', '１', None):
            with self.subTest(job=job), self.assertRaises(ValueError):
                self.diff(job)
