import csv
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import daily
import storage


DAY,MINUTE,STEP = storage.DAY,storage.MINUTE,daily.STEP
START = 20_000*DAY
DATE = storage.event_day(START)
END = START+DAY
NOW = END+daily.GRACE
BTC,ETH = 'BTCUSDT','ETHUSDT'


class DailyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'market.sqlite3'
        self.db = storage.database(self.path,initialize=True)
        self.addCleanup(self.db.close)
        daily.initialize(self.db)
        with self.db:
            self.db.execute("DELETE FROM watch_config WHERE symbol NOT IN (?,?)",(BTC,ETH))
        disk = patch('daily.pressure.level',return_value=0)
        self.level = disk.start()
        self.addCleanup(disk.stop)
        channels = patch('daily.notifier.load',return_value=({},{}))
        self.load = channels.start()
        self.addCleanup(channels.stop)

    def bars(self, symbol=BTC, start=START, skip=(), invert=False):
        rows = []
        for i in range(288):
            if i in skip:
                continue
            t = start+i*STEP
            move = (1+i%5)*(-1 if invert else 1)
            rows.append((symbol,'5m',t,storage.encode([t,100,110,90,100+move,2,t+STEP-1,200,5,1,90+i%20,0])))
        with self.db:
            self.db.executemany('INSERT INTO candles VALUES(?,?,?,?)',rows)

    def get(self, now=NOW, **args):
        result = daily.query(self.db,args,now)
        json.dumps(result,allow_nan=False)
        return result

    def change(self, now=NOW, **payload):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            return daily.change(self.db,payload,now)

    def step(self, now=NOW):
        return daily.step(self.db,self.root,now)

    def test_utc_grace_pressure_retry_and_no_immutable_empty_report(self):
        self.assertFalse(self.step(NOW-1))
        self.level.return_value = 2
        self.assertFalse(self.step())
        self.assertFalse(self.get()['jobs'])
        self.level.return_value = 1
        self.assertFalse(self.step())
        self.assertEqual(self.get()['jobs'][0]['state'],'pending')
        self.assertIsNone(self.get()['report'])
        self.bars()
        self.assertFalse(self.step(NOW+daily.RETRY-1))
        self.assertTrue(self.step(NOW+daily.RETRY))
        self.assertFalse(self.step(NOW+daily.RETRY+1))
        result = self.get()
        self.assertFalse(result['jobs'])
        self.assertEqual(result['days'],[DATE])
        self.assertEqual(result['delivery'],'web')
        self.assertFalse(result['notify'])
        self.load.assert_not_called()

    def test_aggregates_observations_official_audit_and_disk_boundaries(self):
        self.bars()
        self.bars(ETH,invert=True)
        with self.db:
            for t,n in [(START,100),(END-STEP,80),(END,400)]:
                storage.sample(self.db,BTC,'openInterestHist',t,dict(sumOpenInterest=n,timestamp=t))
            for t,n in [(START+11,.0003),(START+STEP,-.001),(END,.02)]:
                storage.sample(self.db,BTC,'fundingRate',t,dict(fundingRate=n,fundingTime=t))
            self.db.executemany('INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,?,?)',[
                ('futures',BTC,START,200000,10000,200000,0,3,1,START+500),
                ('futures',BTC,START+MINUTE,0,110000,0,110000,1,0,START+MINUTE+10),
                ('spot',BTC,START,10000,0,0,0,1,0,START+200),
                ('futures',BTC,END,0,8000,0,0,2,0,END+20)])
            self.db.execute('INSERT INTO warehouse_force VALUES(?,?,?,?,?,?)',(BTC,START,START+800,500,20,2))
            self.db.execute('INSERT INTO archive_intake VALUES(?,?,?,?,?,?)',(DATE,'futures','aggTrade',BTC,12,600))
            self.db.execute('INSERT INTO archive_intake_dates VALUES(?,?,?,?)',(DATE,12,2,100))
            for i,stamp in enumerate((START-MINUTE,END-MINUTE,END+MINUTE)):
                self.db.execute('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?,?,?)',(stamp,1000,950-i*100,0,0,0,0,0))
            for uid,market in enumerate(('futures','futures','spot'),1):
                self.db.execute("INSERT INTO official_jobs VALUES(?,?,?,?, 'done',?,?,?,?, '',NULL)",
                                (uid,BTC,market,DATE,NOW-20+uid,1440,10*uid,uid))
            self.db.execute('INSERT INTO official_provenance VALUES(2,1200,240,0,1,1300,1298)')
        self.assertTrue(self.step())
        report = self.get()['report']
        row,other = report['rows']
        self.assertEqual((row['symbol'],row['changePct'],row['turnover'],row['rangePct']),(BTC,3,288*200,20))
        self.assertEqual((row['oiPct'],row['fundingPct'],row['fundingTime']),(-20,-.1,START+STEP))
        self.assertIn('价仓背离',row['risk'])
        self.assertEqual((row['netFlow'],row['largeNet'],row['tradeMinutes'],row['conflicts']),(80000,90000,2,1))
        self.assertEqual((row['longUsd'],row['shortUsd']),(500,20))
        self.assertIsNone(other['netFlow'])
        self.assertIsNone(other['fundingPct'])
        summary = report['summary']
        self.assertEqual((summary['up'],summary['down'],summary['medianPct'],summary['liquidations']),(1,1,0,520))
        q = report['quality']
        self.assertEqual((q['archiveRows'],q['archiveBytes'],q['lateRows'],q['diskDelta']),(12,600,2,-100))
        self.assertEqual((q['officialSymbols'],q['checked'],q['inserted'],q['different']),(1,1440,20,2))
        self.assertEqual((q['compared'],q['matched']),(1300,1298))
        self.assertEqual(q['coveragePct'],100)

    def test_gap_missing_endpoints_uncertain_is_not_zero(self):
        self.bars(skip=(0,100))
        self.assertTrue(self.step())
        report = self.get()['report']
        row = report['rows'][0]
        for name in ('changePct','turnover','rangePct','oiPct','fundingPct','netFlow','longUsd','largeNet'):
            self.assertIsNone(row[name])
        for name in ('up','down','flat','medianPct','turnover','liquidations'):
            self.assertIsNone(report['summary'][name])
        self.assertIsNone(report['quality']['checked'])
        self.assertIsNone(report['quality']['diskDelta'])
        self.assertEqual(report['factors'][0]['n'],286-14)
        self.assertTrue(report['warnings'])

    def test_late_official_audit_is_live_but_report_csv_and_fingerprint_stay_frozen(self):
        self.bars()
        self.assertTrue(self.step())
        before = self.get()
        csv_before = daily.query(self.db,dict(format='csv'),NOW)
        self.assertIsNone(before['official']['updated'])
        self.assertIsNone(before['report']['quality']['checked'])
        stamp = END+6*60*MINUTE
        with self.db:
            storage.remove_watch(self.db,BTC)
            storage.add_watch(self.db,'ADAUSDT',stamp)
            for uid,symbol,market,state in [(1,BTC,'futures','done'),(2,BTC,'futures','done'),
                    (3,ETH,'spot','done'),(4,BTC,'futures','error'),(5,'ADAUSDT','futures','done')]:
                self.db.execute("INSERT INTO official_jobs VALUES(?,?,?,?,?,?,?,?,?, '',NULL)",
                                (uid,symbol,market,DATE,state,stamp+uid,1440,uid*2,uid))
            self.db.execute('INSERT INTO official_provenance VALUES(2,1000,440,0,0,1234,1232)')
        after = self.get(stamp+10)
        self.assertEqual(after['report'],before['report'])
        self.assertEqual(after['official'],dict(asOf=stamp+10,updated=stamp+2,automatic=True,
            officialSymbols=1,checked=1440,inserted=4,different=2,evidenceSymbols=1,compared=1234,matched=1232))
        self.assertEqual(daily.query(self.db,dict(format='csv'),stamp+10),csv_before)
        with self.db:
            self.db.execute("INSERT INTO official_jobs VALUES(6,?,'futures',?,'done',?,1440,0,0,'',NULL)",
                            (BTC,DATE,stamp+11))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('official_auto','0')")
        latest = self.get(stamp+12,day=DATE)['official']
        self.assertEqual(latest['inserted'],0)
        self.assertIsNone(latest['compared'])
        self.assertIsNone(latest['matched'])
        self.assertFalse(latest['automatic'])
        self.assertEqual(latest['updated'],stamp+11)

    def test_never_wait_on_today_but_defer_yesterdays_warehouse(self):
        self.bars()
        with self.db:
            self.db.executemany("INSERT INTO warehouse_groups(day,market,kind,horizon) VALUES(?,'futures','aggTrade',6)",
                                [(DATE,),(storage.event_day(END),)])
        self.assertFalse(self.step())
        self.assertIn('入仓',self.get()['jobs'][0]['message'])
        with self.db:
            self.db.execute('UPDATE warehouse_groups SET through=horizon WHERE day=?',(DATE,))
        self.assertTrue(self.step(NOW+daily.RETRY))

    def test_pending_unarchived_yesterday_delays_automatic_freeze(self):
        self.bars()
        with self.db:
            for t in (END-1,END):
                storage.queue_event(self.db,'websocket','futures',BTC,'aggTrade',t,t+1,
                                    dict(a=t,T=t,p='100',q='2',m=False))
        self.assertFalse(self.step())
        self.assertIsNone(self.get()['report'])
        with self.db:
            self.db.execute('DELETE FROM raw_events WHERE event_time<?',(END,))
            self.db.execute("INSERT INTO warehouse_minutes VALUES('futures',?,?,200,0,0,0,1,0,?)",(BTC,END-MINUTE,END))
        self.assertTrue(self.step(NOW+daily.RETRY))
        self.assertEqual(self.get(NOW+daily.RETRY)['report']['summary']['netFlow'],200)

    def test_day_to_day_ic_and_universe_changes(self):
        for i in range(3):
            self.bars(start=START+i*DAY)
        self.assertTrue(self.step())
        self.assertTrue(self.step(NOW+DAY))
        factors = self.get(NOW+DAY)['report']['factors']
        self.assertEqual(factors[0]['n'],281)
        self.assertIsNotNone(factors[0]['previousIc'])
        self.assertEqual(factors[0]['deltaIc'],0)
        with self.db:
            storage.remove_watch(self.db,ETH)
        self.assertTrue(self.step(NOW+2*DAY))
        self.assertIsNone(self.get(NOW+2*DAY)['report']['factors'][0]['previousIc'])

    def test_permanent_history_immutable_reopen_revisions_and_csv(self):
        self.bars()
        self.assertTrue(self.step())
        data = self.get()['report']
        raw = self.db.execute('SELECT payload FROM daily_reports').fetchone()[0]
        self.assertEqual(data['fingerprint'],hashlib.sha256(raw.encode()).hexdigest())
        for sql in ("UPDATE daily_reports SET payload='{}'",'DELETE FROM daily_reports',
                    "INSERT OR REPLACE INTO daily_reports VALUES(?1,'changed','{}')"):
            with self.assertRaises(sqlite3.IntegrityError), self.db:
                self.db.execute(sql,(DATE,) if '?' in sql else ())
        with self.db:
            self.db.execute("UPDATE candles SET payload='[]' WHERE opened=?",(START,))
            storage.remove_watch(self.db,BTC)
        with self.assertRaisesRegex(ValueError,'覆盖'):
            self.change(action='generate',day=DATE)
        self.assertEqual(self.get(NOW+300*DAY,day=DATE)['report'],data)
        conn = storage.database(self.path,initialize=True)
        self.addCleanup(conn.close)
        daily.initialize(conn)
        conn.execute('PRAGMA query_only=ON')
        self.assertEqual(daily.query(conn,{},NOW)['report'],data)
        name,mime,body = daily.query(conn,dict(day=DATE,format='csv'),NOW)
        self.assertEqual(name,'MarketDataHub-daily-'+DATE+'.csv')
        self.assertIn('csv',mime)
        row = next(csv.DictReader(io.StringIO(body.decode('utf-8-sig'))))
        self.assertEqual((row['symbol'],row['fingerprint'],row['netFlow']),(BTC,data['fingerprint'],''))

    def test_corrupt_predecessor_not_returned_or_reused_but_next_day_still_runs(self):
        self.bars()
        with self.db:
            self.db.execute("INSERT INTO daily_reports VALUES(?,'bad','{}')",(storage.event_day(START-DAY),))
        with self.assertRaisesRegex(ValueError,'指纹'):
            self.get()
        self.assertTrue(self.step())
        report = self.get()['report']
        self.assertIsNone(report['factors'][0]['previousIc'])
        self.assertIn('校验失败',' '.join(report['warnings']))

    def test_snapshot_allows_ingest_but_never_mixes_newer_writes(self):
        self.bars()
        self.bars(ETH)
        writer = storage.database(self.path)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA busy_timeout=1')
        real_row = daily._row

        def publish(db,symbol,*args):
            if symbol == BTC:
                with writer:
                    writer.execute("UPDATE candles SET payload='[]' WHERE symbol=? AND opened=?",(ETH,START))
            return real_row(db,symbol,*args)

        with patch('daily._row',side_effect=publish):
            self.assertTrue(self.step())
        self.assertEqual(self.get()['report']['quality']['coveragePct'],100)
        self.assertEqual(self.db.execute('SELECT payload FROM candles WHERE symbol=? AND opened=?',(ETH,START)).fetchone(),('[]',))

    def test_validation_old_database_manual_limits_and_failure_retry(self):
        old = sqlite3.connect(':memory:')
        self.addCleanup(old.close)
        for db in (old,None):
            self.assertFalse(daily.query(db,{},NOW)['ready'])
            with self.assertRaises(ValueError):
                daily.change(db,dict(action='notify',enabled=True),NOW)
        for args in (dict(day='2025-02-29'),dict(day='2024-02-30'),dict(day=storage.event_day(NOW)),
                     dict(day=[]),dict(format='csv'),dict(format='txt'),dict(extra=True)):
            with self.assertRaises(ValueError):
                self.get(**args)
        for payload in (dict(action='notify',enabled=1),dict(action='notify',enabled=True,token='ignored'),
                        dict(action='generate',day=storage.event_day(NOW-91*DAY)),dict(day=DATE),dict(action='publish')):
            with self.assertRaises(ValueError):
                self.change(**payload)
        self.change(action='generate',day=DATE)
        self.assertFalse(self.step())
        self.assertEqual(self.get()['jobs'][0]['state'],'error')
        self.change(action='generate',day=DATE)
        with self.assertRaisesRegex(ValueError,'队列'):
            self.change(action='generate',day=DATE)
        for index in range(1,daily.MAX_PENDING):
            self.change(action='generate',day=storage.event_day(START-index*DAY))
        with self.assertRaisesRegex(ValueError,'已满'):
            self.change(action='generate',day=storage.event_day(START-9*DAY))

    def test_manual_backfill_no_push_and_public_channels_are_allowlisted(self):
        self.bars()
        self.change(action='notify',enabled=True)
        self.change(action='generate',day=DATE)
        with self.db:
            storage.put(self.db,'','alerts',NOW,dict(telegram='ready',wecom='not-public',secret='not-public'))
        self.assertTrue(self.step())
        data = self.get()
        self.assertEqual(data['channels'],dict(telegram='ready',wecom='off',feishu='off'))
        self.assertEqual(data['delivery'],'web')
        self.assertNotIn('not-public',json.dumps(data))
        daily.dispatch_one(self.db,NOW)
        self.load.assert_not_called()

    def test_delivery_claim_before_io_and_no_retry_on_transport_error(self):
        self.bars()
        self.change(action='notify',enabled=True)
        self.assertTrue(self.step())
        self.assertEqual(self.get()['delivery'],'queued')

        def send(private,text):
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.get()['delivery'],'sending')
            self.assertIn(DATE,text)
            raise ValueError('internal-text')

        with patch('daily.notifier.deliver',side_effect=send) as deliver:
            daily.dispatch_one(self.db,NOW)
            daily.dispatch_one(self.db,NOW+MINUTE)
            deliver.assert_called_once()
        self.assertEqual(self.get()['delivery'],'failed')
        self.assertNotIn('internal-text',json.dumps(self.get()))

    def test_opt_out_cancels_queued_and_stale_claim_is_not_resent(self):
        self.bars()
        self.change(action='notify',enabled=True)
        self.step()
        self.change(action='notify',enabled=False)
        daily.dispatch_one(self.db,NOW)
        self.assertEqual(self.get()['delivery'],'off')
        with self.db:
            self.db.execute("UPDATE daily_delivery SET state='sending'")
        daily.dispatch_one(self.db,NOW+6*MINUTE)
        self.assertEqual(self.get()['delivery'],'failed')
        self.load.assert_not_called()
