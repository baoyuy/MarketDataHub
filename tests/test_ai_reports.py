"""Exercise both identities and the real report ledger through the Web server."""

import json
import sqlite3
from unittest.mock import patch

import admin
import ai_reports
import storage
import test_ai_market
import test_futures_analysis
import verifier
from test_admin import DashboardCase, LOGIN
from test_futures_analysis import END, NOW, STEP, SYMBOL


class ReportTests(DashboardCase):
    def setUp(self):
        super().setUp()
        self.clock = self.stack.enter_context(patch('web.now_ms', return_value=NOW))
        self.db = storage.database(self.root/'data/market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        with self.db:
            storage.add_watch(self.db, SYMBOL, NOW)
        self.serve()
        self.login()
        self.rotate()

    def rotate(self):
        result = self.dashboard('access', {'action':'rotate'})
        self.token = result['token']
        self.secrets.add(self.token)
        self.assertRegex(self.token, r'^mdh_[A-Za-z0-9_-]{43}$')
        self.assertNotIn(self.token, str(self.logs.call_args_list))

    def dashboard(self, path, body=None, status=200):
        return json.loads(self.request(status, '/api/ai/'+path, body)[1])

    def analyst(self, path, body=None, status=200, **extra):
        headers = {'Authorization':'Bearer '+self.token, 'Cookie':None, 'Origin':None, 'Sec-Fetch-Site':None}
        headers.update(extra)
        return json.loads(self.request(status, '/api/ai/'+path, body, **headers)[1])

    def live(self, now=NOW):
        self.clock.return_value = now
        with self.db, patch.object(test_ai_market, 'NOW', now), patch.object(test_futures_analysis, 'NOW', now):
            storage.put(self.db, '', 'clock', now, dict(offset=0))
            storage.put(self.db, '', 'collector', now, dict(ingest={}))
            test_ai_market.MarketResearch.live(self)

    def snapshot(self):
        result = self.analyst('snapshot?symbol='+SYMBOL)
        self.assertTrue(result['snapshotId'], result['evidence']['warnings'])
        return result

    def comment(self, snapshot, backtest=None):
        return dict(snapshotId=snapshot['snapshotId'], backtestId=backtest, author='Codex',
                    headline='一小时分析', thesis='成交与结构', counter='反向指标',
                    invalidation='突破区间', risk='严格控制风险')

    def test_rotation_revocation_password_reset_and_role_boundaries(self):
        record = self.folder/'analyst.json'
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.token, record.read_text())
        self.assertEqual(self.dashboard('access'), dict(configured=True, createdAt=NOW))
        self.request(401, '/api/ai/reports', Cookie=None)
        self.request(401, '/api/ai/reports', Cookie=None, Authorization='Basic forwarded')
        self.request(200, '/api/ai/reports', Authorization='Basic forwarded')
        self.request(403, '/api/ai/access', {'action':'revoke'}, Origin=None)
        self.dashboard('reports', {}, 403)
        self.dashboard('snapshot?symbol='+SYMBOL, status=403)
        self.analyst('reports', status=401, Cookie=self.cookie)
        self.analyst('reports', status=401, Origin=self.origin)
        self.analyst('reports', status=403, Host='elsewhere.example')
        self.analyst('access', status=403)
        self.analyst('access', {'action':'rotate'}, 403)
        self.analyst('reports', status=403, method='DELETE')
        for path, body in [('/api/overview', None), ('/api/watchlist', {'symbol':SYMBOL}),
                           ('/api/version', {}), ('/api/session', None)]:
            self.request(403, path, body, Cookie=None, Origin=None, Authorization='Bearer '+self.token,
                         **{'Sec-Fetch-Site':None})
        self.analyst('reports')
        previous = self.token
        self.rotate()
        self.analyst('reports', status=401, Authorization='Bearer '+previous)
        self.assertFalse(self.dashboard('access', {'action':'revoke'})['configured'])
        self.analyst('market', status=401)
        self.rotate()
        self.analyst('market')
        admin.set_password(self.folder, LOGIN['password'])
        self.analyst('market', status=401)
        self.login()
        self.assertFalse(self.dashboard('access')['configured'])

    def test_server_owns_forecast_immutable_retry_and_one_report_per_horizon(self):
        self.live()
        snapshot = self.snapshot()
        body = self.comment(snapshot)
        for changes in (dict(direction='下跌'), dict(price=1), dict(due=0), dict(evidence={}),
                        dict(snapshotId='f'*32), dict(thesis=' '), dict(author='other'),
                        dict(counter='a\0b'), dict(headline='0'*101), dict(risk='x'*33000)):
            with self.subTest(field=next(iter(changes))):
                self.analyst('reports', dict(body, **changes), 400)
        self.assertEqual(self.dashboard('evaluation')['issued'], 0)
        self.assertEqual(self.analyst('reports', body), dict(id=1, duplicate=False))
        self.analyst('reports', self.comment(self.snapshot()), 400)
        self.analyst('reports', dict(body, risk='修改'), 400)
        self.server.drafts = ai_reports.Drafts()  # replay after a lost HTTP response and Web restart
        self.clock.return_value = NOW+STEP+1
        self.assertEqual(self.analyst('reports', body), dict(id=1, duplicate=True))
        detail = self.dashboard('reports?id=1')
        self.assertEqual(detail['analysis'], snapshot['analysis'])
        self.assertEqual(detail['quality'], snapshot['quality'])
        self.assertEqual(detail['forecast'], snapshot['forecast'])
        self.assertEqual(detail['direction'], snapshot['forecast']['horizons']['1h']['direction'])
        self.assertNotIn('analysis', self.analyst('reports')['items'][0])
        self.assertEqual(detail['result']['state'], 'pending')
        for sql in ("UPDATE ai_reports SET direction='other'", 'DELETE FROM ai_reports',
                    'INSERT OR REPLACE INTO ai_reports SELECT * FROM ai_reports'):
            with self.assertRaises(sqlite3.IntegrityError), self.db:
                self.db.execute(sql)

    def test_draft_expiry_liveness_membership_and_partial_snapshots(self):
        self.live()
        body = self.comment(self.snapshot())
        with self.db:
            storage.remove_watch(self.db, SYMBOL)
        self.analyst('reports', body, 400)
        with self.db:
            storage.add_watch(self.db, SYMBOL, NOW)
            storage.put(self.db, '', 'collector', NOW, dict(ingest={'stalled':True}))
        self.analyst('reports', body, 400)
        with self.db:
            storage.put(self.db, '', 'collector', NOW, dict(ingest={}))
            storage.put(self.db, '', 'clock', NOW, dict(offset=3001))
        self.analyst('reports', body, 400)
        self.assertIsNone(self.analyst('snapshot?symbol='+SYMBOL)['snapshotId'])
        self.clock.return_value = NOW+STEP+1
        with self.db:
            storage.put(self.db, '', 'collector', NOW+STEP+1, dict(ingest={}))
            storage.put(self.db, '', 'clock', NOW+STEP+1, dict(offset=0))
        self.analyst('reports', body, 400)
        self.assertEqual(self.dashboard('evaluation')['issued'], 0)

    def test_backtest_uses_prior_matching_receipt_only(self):
        self.live()
        route = 'backtest?days=1&symbol='
        study = self.analyst(route+SYMBOL)
        other = self.analyst(route+'BTCUSDT')
        snapshot = self.snapshot()
        self.clock.return_value += 1
        after = self.analyst(route+SYMBOL)
        for ref in (other['backtestId'], after['backtestId'], snapshot['snapshotId'], 'a'*32):
            self.analyst('reports', self.comment(snapshot, ref), 400)
        self.analyst('reports', self.comment({'snapshotId':study['backtestId']}), 400)
        self.analyst('reports', self.comment(snapshot, study['backtestId']))
        saved = self.dashboard('reports?id=1')['backtest']
        self.assertEqual(saved['fingerprint'], study['fingerprint'])
        self.assertEqual(saved['netPct'], study['test']['netPct'])
        self.assertEqual((saved['mode'],saved['funding']), ('asof','observed'))

    def close_bar(self, due, price, frame='5m', *, confirmed=True):
        row = [due-storage.WIDTH[frame], 100, max(100,price), min(100,price), price, 10, due-1, 1000, 1, 6, 600, 0]
        with self.db:
            storage.save_bars(self.db, SYMBOL, frame, [row], due, received=due)
            if confirmed:
                storage.put(self.db, SYMBOL, 'confirmed:'+frame, due, due)

    def test_missing_unconfirmed_and_conflicting_closes_retry_in_verifier(self):
        self.live(END)
        self.analyst('reports', self.comment(self.snapshot()))
        due = self.dashboard('reports?id=1')['due']
        self.assertEqual(due, END+storage.WIDTH['1h'])
        self.assertEqual(ai_reports.verify(self.db, due-1), 0)
        self.assertEqual(self.dashboard('evaluation')['pending'], 1)
        self.assertEqual(ai_reports.verify(self.db, due), 0)
        self.close_bar(due, 100, confirmed=False)
        self.assertEqual(ai_reports.verify(self.db, due+60_000), 0)
        self.close_bar(due, 100)
        self.close_bar(due, 101, '15m')
        self.assertEqual(ai_reports.verify(self.db, due+120_000), 0)
        self.clock.return_value = due+180_000
        pending = self.dashboard('evaluation')
        self.assertEqual((pending['unverified'],pending['total'],pending['accuracyPct']), (1,0,None))
        self.assertEqual(self.dashboard('reports?id=1')['result']['state'], 'unverified')
        self.close_bar(due, 100, '15m')
        with self.db:
            storage.put(self.db, '', 'clock', self.clock.return_value, dict(offset=0))
        with patch.object(verifier, 'database', return_value=self.db), patch.object(verifier, 'threading'), \
                patch.object(verifier, 'DATA', self.root/'data'), patch.object(verifier, 'now_ms', self.clock), \
                patch.object(verifier.time, 'sleep', side_effect=StopIteration), self.assertRaises(StopIteration):
            verifier.serve()
        result = self.dashboard('reports?id=1')['result']
        self.assertEqual((result['close'], result['actual']), (100, '震荡'))
        self.assertEqual(ai_reports.verify(self.db, due+240_000), 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM ai_queue').fetchone()[0], 0)
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute('DELETE FROM ai_results')
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute('INSERT OR REPLACE INTO ai_results SELECT * FROM ai_results')

    def test_removed_contract_retries_exact_close_outside_writer_and_honors_exchange_time(self):
        self.live()
        snapshot = self.snapshot()
        self.analyst('reports', self.comment(snapshot))
        due = snapshot['forecast']['horizons']['1h']['dueMs']
        with self.db:
            storage.remove_watch(self.db, SYMBOL)
        def fetch(pair, frame, start, end):
            self.assertFalse(self.db.in_transaction)
            self.assertEqual((pair,frame,start,end),(SYMBOL,'5m',due-STEP,due))
            return [[start,100,103,98,103,10,end-1,1000,1,6,600,0]]
        self.assertEqual(ai_reports.verify(self.db,due,fetch),0)
        self.assertEqual(ai_reports.verify(self.db,due+60_000,lambda *a: [[1]]),0)
        verified = due+120_000
        self.assertEqual(ai_reports.verify(self.db,verified,fetch),1)
        self.clock.return_value = verified-2000
        self.assertEqual(self.dashboard('evaluation')['unverified'],1)
        with self.db:
            storage.put(self.db,'','clock',verified-2000,dict(offset=2000))
        self.assertEqual(self.dashboard('evaluation')['total'],1)
        result = self.dashboard('reports?id=1')['result']
        self.assertEqual((result['source'],result['close'],result['actual']),('binance-rest',103,'上涨'))
        self.assertEqual(storage.bars_from(self.db,SYMBOL,'5m',due-STEP,due),[])
        self.assertNotIn(SYMBOL,storage.watchlist(self.db,verified))

    def test_confirmed_gap_uses_bounded_fallback_and_does_not_override_conflicts(self):
        self.live(END)
        snapshot = self.snapshot()
        self.analyst('reports', self.comment(snapshot))
        due = snapshot['forecast']['horizons']['1h']['dueMs']
        self.close_bar(due,101,'15m')
        with self.db:
            storage.put(self.db,SYMBOL,'confirmed:5m',due,due)
        def fetch(*args):
            return [[due-STEP,100,104,98,103,10,due-1,1000,1,6,600,0]]
        self.assertEqual(ai_reports.verify(self.db,due+storage.DAY,fetch),0)
        wake, = self.db.execute('SELECT next_check FROM ai_queue').fetchone()
        self.assertGreater(wake,due+storage.DAY+storage.MINUTE)
        self.close_bar(due,103,'15m')
        self.assertEqual(ai_reports.verify(self.db,wake,fetch),1)

    def test_failed_remote_does_not_delay_the_next_report_waiting_for_a_turn(self):
        for instant in (END, NOW):
            self.live(instant)
            self.analyst('reports', self.comment(self.snapshot()))
        first, second = [row[0] for row in self.db.execute('SELECT due FROM ai_reports ORDER BY due')]
        attempts = []
        def fetch(symbol, frame, start, end):
            attempts.append(end)
            return [] if end == first else [[start,100,103,98,103,10,end-1,1000,1,6,600,0]]
        now = second+storage.DAY
        self.assertEqual(ai_reports.verify(self.db,now,fetch),0)
        self.assertEqual(attempts,[first])
        self.assertEqual(ai_reports.verify(self.db,now+10000,fetch),1)
        self.assertEqual(attempts,[first,second])

    def test_overlapping_forecasts_errors_pagination_and_accuracy(self):
        for now in (END,NOW):
            self.live(now)
            self.analyst('reports', self.comment(self.snapshot()))
        page = self.dashboard('reports?limit=1')
        latest, = page['items']
        first, = self.dashboard('reports?before='+str(page['next']))['items']
        self.assertEqual((first['id'],latest['id']), (1,2))
        for item, hit in [(first,True),(latest,False)]:
            direction = item['direction']
            if not hit:
                direction = '上涨' if direction!='上涨' else '下跌'
            price = {'上涨':item['upper']+1,'下跌':item['lower']/2,'震荡':item['price']}[direction]
            self.close_bar(item['due'],price)
        self.clock.return_value = latest['due']
        self.assertEqual(ai_reports.verify(self.db, latest['due']), 2)
        self.assertEqual(self.dashboard('reports?id=1')['result']['state'], 'correct')
        bad, = self.analyst('reports?errors=1&symbol='+SYMBOL)['items']
        self.assertEqual((bad['id'],bad['result']['state']), (2,'wrong'))
        summary = self.dashboard('evaluation?symbol='+SYMBOL)
        self.assertEqual((summary['total'],summary['correct'],summary['accuracyPct']), (2,1,50))
        self.assertEqual(summary['nonOverlapping'], dict(total=1,correct=1,accuracyPct=100))
        self.assertEqual(sum(row['total'] for row in summary['byDirection']), 2)
        self.assertEqual(self.dashboard('evaluation?symbol=BTCUSDT')['total'], 0)
        for query in ('reports?limit=51','reports?errors=true','reports?id=1&limit=5','reports?limit=1&limit=2'):
            self.dashboard(query, status=400)
        self.dashboard('reports?id=3', status=404)
