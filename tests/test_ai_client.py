"""Run the actual local Skill against a temporary dashboard and ephemeral account."""

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
import storage
import test_ai_market
from test_admin import DashboardCase
from test_futures_analysis import END, NOW, SYMBOL, candles


SCRIPTS = Path(__file__).resolve().parents[1]/'skills/marketdatahub-analyst/scripts'
sys.path.insert(0, str(SCRIPTS))
import mdh_client


class LocalAnalyst(DashboardCase):
    def setUp(self):
        super().setUp()
        self.home, self.config = self.root/'mac', self.root/'personal'/'config.json'
        os.environ.update(MDH_ANALYST_CONFIG=str(self.config), MDH_ANALYST_HOME=str(self.home))
        self.clock = self.stack.enter_context(patch('web.now_ms', return_value=NOW))
        self.serve(host=None)
        self.login()
        self.token = json.loads(self.request(200, '/api/ai/access', {'action':'rotate'})[1])['token']
        self.secrets.add(self.token)
        self.db = storage.database(self.root/'data/market.sqlite3',initialize=True)
        self.addCleanup(self.db.close)
        with self.db:
            storage.add_watch(self.db, SYMBOL, NOW)
            storage.put(self.db, '', 'clock', NOW, dict(offset=0))
            storage.put(self.db, '', 'collector', NOW, dict(ingest={}))
        with patch('getpass.getpass',return_value=self.token):
            self.assertEqual(mdh_client.configure(self.origin+'/'),dict(configured=True,origin=self.origin))

    def cli(self, *args, notes=None, ok=True):
        reply = subprocess.run([sys.executable,'-B',str(SCRIPTS/'mdh.py'),*args], capture_output=True,
                               text=True, input=notes, cwd=self.root, timeout=20)
        for secret in self.secrets:
            self.assertNotIn(secret,reply.stdout+reply.stderr)
        if not ok:
            self.assertNotEqual(reply.returncode,0)
            self.assertNotIn('Traceback',reply.stderr)
            return reply.stderr
        self.assertEqual(reply.returncode,0,reply.stderr)
        return json.loads(reply.stdout)

    def test_binding_scope_and_private_file(self):
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(mdh_client.origin('https://EXAMPLE.net:443/'), 'https://example.net')
        for bad in ('http://example.net','https://person@example.net','https://example.net?x',
                    'file:///tmp','https://example.net/test','https://example.net#abc','http://localhost:0'):
            with self.assertRaises(ValueError):
                mdh_client.origin(bad)
        with patch('getpass.getpass', return_value='mdh_'+'a'*43), self.assertRaisesRegex(ValueError,'401'):
            mdh_client.configure(self.origin)
        self.assertEqual(self.cli('evaluation')['issued'], 0)
        self.config.chmod(0o644)
        self.assertIn('0600',self.cli('scan',ok=False))
        self.config.chmod(0o600)
        dest = self.config.rename(self.config.with_suffix('.real'))
        self.config.symlink_to(dest)
        self.cli('scan',ok=False)

    def test_bound_codex_notes_frozen_backtest_and_idempotency(self):
        with self.db:
            test_ai_market.MarketResearch.live(self)
        data = self.cli('analyze','clo','--backtest','--days','1','--strategy','reversal')
        self.assertEqual(data['backtest']['funding'],'observed')
        self.assertEqual(data['draft']['author'],'本地规则')
        self.assertEqual(self.cli('reports')['items'], [])
        ref = data['snapshotId']
        # Another session takes a snapshot between analysis and publication.
        newer = self.cli('analyze','CLO/USDT')
        self.assertNotEqual(newer['snapshotId'],ref)
        notes = dict(snapshotId=ref,headline='本地研究',thesis='示例依据',counter='相反证据',
                     invalidation='核验条件',risk='模拟数据')
        self.cli('publish','CLO','--snapshot',newer['snapshotId'],'--notes','-',
                 notes=json.dumps(notes),ok=False)
        self.cli('publish','CLO','--notes','-',notes=json.dumps(dict(notes,direction='下跌')),ok=False)
        self.assertEqual(self.cli('evaluation')['issued'],0)
        result = self.cli('publish','CLO','--notes','-',notes=json.dumps(notes))
        self.assertEqual(result,dict(id=1,duplicate=False,author='Codex',symbol=SYMBOL,snapshotId=ref))
        self.assertTrue(self.cli('publish','CLO','--snapshot',ref)['duplicate'])
        self.cli('publish','CLO','--notes','-',notes=json.dumps(dict(notes,risk='变更')),ok=False)
        first = self.cli('review','--id','1')
        self.assertEqual(first['backtest']['fingerprint'],data['backtest']['fingerprint'])
        self.assertEqual(first['headline'],notes['headline'])
        self.assertEqual(first['analysis'],data['analysis'])
        self.assertEqual(self.cli('review','CLO','--errors')['evaluation']['pending'],1)
        for path in self.home.rglob('*.json'):
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertNotIn(self.token,path.read_text())

    def test_observation_only_invalidates_selection_and_rule_publication_is_explicit(self):
        with self.db:
            test_ai_market.MarketResearch.live(self)
        self.assertTrue(self.cli('analyze','clo')['draft'])
        self.cli('analyze','clo','--backtest','--days','999',ok=False)
        self.cli('publish','clo',ok=False)
        self.assertTrue(self.cli('analyze','clo')['draft'])
        self.clock.return_value += 25_000
        self.assertIsNone(self.cli('analyze','clo')['draft'])
        self.cli('publish','clo',ok=False)
        self.clock.return_value = NOW
        self.assertEqual(self.cli('evaluation')['issued'],0)
        self.assertEqual(self.cli('analyze','clo','--publish')['receipt']['author'],'本地规则')
        self.assertEqual(self.cli('reports','clo')['items'][0]['author'],'本地规则')

    def test_scan_finance_history_and_study_without_credentials_on_replay(self):
        with self.db:
            test_ai_market.MarketResearch.live(self)
        self.assertIn(SYMBOL,[row['symbol'] for row in self.cli('scan','--sort','net1h')['rows']])
        for command in ('orderflow','quality','depth','derivatives','history','candles'):
            self.assertEqual(self.cli(command,'clo')['symbol'],SYMBOL)
        self.assertEqual(self.cli('features','clo','BTC','--days','1')['symbols'],[SYMBOL,'BTCUSDT'])
        file = self.root/'study.json'
        run = self.cli('study','clo','--bars','200','--rule','flow','--frame','5m','--save',str(file))
        os.environ['MDH_ANALYST_CONFIG'] = str(self.root/'unbound')
        self.assertIn('尚未绑定', self.cli('scan',ok=False))
        self.assertEqual(self.cli('study','CLO','--replay',str(file)),run)

    @unittest.skipUnless(importlib.util.find_spec('duckdb') and importlib.util.find_spec('pyarrow'), 'DuckDB / Arrow')
    def test_http_manifest_binary_incremental_and_disconnected_duckdb(self):
        with self.db:
            storage.queue_event(self.db,'websocket','futures',SYMBOL,'aggTrade',END,NOW,
                                dict(a=48,T=END,p='20',q='3',m=False),48)
        archive.archive_once(self.db,self.root/'data')
        options = [storage.event_day(NOW),'--root',str(self.root/'offline')]
        self.assertEqual(self.cli('sync-day',*options,'--dry-run')['downloads'],1)
        self.assertEqual(self.cli('sync-day',*options)['downloads'],1)
        self.assertEqual(self.cli('sync-day',*options)['downloads'],0)
        os.environ['MDH_ANALYST_CONFIG'] = str(self.root/'unbound')
        self.assertEqual(self.cli('offline',*options,'--symbol','CLO')['flow']['netUSDT'],60)

    @unittest.skipUnless(importlib.util.find_spec('duckdb') and importlib.util.find_spec('pyarrow'), 'DuckDB / Arrow')
    def test_cli_research_entirely_from_synced_candles_then_replay(self):
        root, saved = self.root/'mirror', self.root/'input.json'
        with self.db:
            for row in candles('5m',200):
                row[4] = 100.5
                storage.save_bars(self.db,SYMBOL,'5m',[row],NOW,received=row[6]+10)
        archive.archive_once(self.db,self.root/'data')
        self.cli('sync-day',storage.event_day(END-1),'--root',str(root))
        os.environ['MDH_ANALYST_CONFIG'] = str(self.root/'unbound')
        result = self.cli('study','CLO','--mirror',str(root),'--at',str(NOW),'--frame','5m',
                          '--bars','200','--rule','flow','--save',str(saved))
        self.assertEqual(result['coverage']['observed'],200)
        self.assertGreater(result['test']['bySide']['long']['count'],0)
        self.assertEqual(self.cli('study','CLO','--replay',str(saved)),result)
