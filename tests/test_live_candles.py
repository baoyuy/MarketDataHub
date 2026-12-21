import io
import json
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collector
import storage
import web
from test_admin import DashboardCase


SYMBOL = 'BTCUSDT'
MONDAY = int(datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp()*1000)
NOW = MONDAY + 8000
FRAMES = ('1m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d', '1w')


def bar(unit, offset=0, close='101.1'):
    opened = MONDAY + storage.WIDTH[unit]*offset
    return [opened, '100.0', '102.0', '98.0', close, '10', opened+storage.WIDTH[unit]-1,
            '1000', 20, '4', '400', '0']


def event(unit, offset=0, *, final=False, stamp=NOW, close='101.1'):
    k = dict(zip(('t', 'o', 'h', 'l', 'c', 'v', 'T', 'q', 'n', 'V', 'Q'), bar(unit, offset, close)))
    k.update(i=unit, s=SYMBOL, x=final)
    return dict(symbol=SYMBOL, kind='kline_'+unit, data=dict(E=stamp, s=SYMBOL, k=k))


class CandleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.db = storage.database(self.data/'market.sqlite3', initialize=True)
        self.addCleanup(self.db.close)
        storage.put(self.db, SYMBOL, 'ticker', NOW, dict(lastPrice='100'))
        storage.put(self.db, SYMBOL, 'exchangeInfo', NOW, [dict(symbol=SYMBOL, pricePrecision=6,
                    filters=[dict(filterType='PRICE_FILTER', tickSize='0.10')])])

    def read(self, frame, now=NOW):
        self.db.commit()
        with patch.object(web, 'now_ms', return_value=now):
            return web.candle_rows(SYMBOL, frame, 400, self.data)

    def test_stream_supplies_rolling_open_index_and_funding_schedule(self):
        stamp = NOW+1
        for kind, row in [('ticker', dict(C=stamp, c='103', h='104', l='95', q='500', P='3', o='100', v='5')),
                          ('markPrice', dict(p='102', i='101', r='.0001', T=stamp+3600000))]:
            collector.stream_event(self.db, dict(symbol=SYMBOL,kind=kind,data=dict(E=stamp,s=SYMBOL,**row)),stamp)
        q = web.market_quote(self.db, SYMBOL, {}, stamp)
        self.assertEqual((q['openPrice'],q['volume'],q['indexPrice'],q['nextFundingTime']),
                         ('100','5','101',stamp+3600000))

    def test_replay_boundary_ignores_exchange_clock_newer_bars_and_live(self):
        storage.save_bars(self.db, SYMBOL, '5m', [bar('5m',-2),bar('5m',-1)], NOW)
        storage.put(self.db, '', 'clock', NOW, {'offset':-1000})
        collector.stream_event(self.db, event('5m'), NOW)
        self.db.commit()
        end = MONDAY-storage.WIDTH['5m']
        with patch.object(web, 'now_ms', return_value=NOW):
            history = web.candle_rows(SYMBOL, '5m', 400, self.data, at=str(end))
            for at in (str(end+1), str(MONDAY+storage.WIDTH['5m']), '0'+str(end), ''):
                with self.assertRaises(ValueError):
                    web.candle_rows(SYMBOL, '5m', 400, self.data, at=at)
        self.assertEqual(history['candles'],[web.candle_fields(bar('5m',-2))])
        self.assertEqual(history['cutoff'],end)
        self.assertIsNone(history['live'])

    def test_all_intervals_share_live_contract_but_not_research_inputs(self):
        self.assertEqual(set(storage.WIDTH), set(FRAMES))
        self.assertEqual(set(storage.public.INTERVALS), {'5m', '15m', '1h', '4h', '1d'})
        scheduled = {task for pair, task, _ in collector.jobs([SYMBOL], NOW) if pair == SYMBOL}
        self.assertTrue(set(FRAMES).issubset(scheduled))
        for unit in FRAMES:
            with self.subTest(unit=unit):
                collector.stream_event(self.db, event(unit), NOW)
                payload = self.read(unit)
                self.assertEqual(payload['candles'], [])
                self.assertEqual(payload['tickSize'], '0.10')
                self.assertEqual(payload['live'], dict(web.candle_fields(bar(unit)), updated=NOW))
                stale = self.read(unit, NOW+15001)
                self.assertIsNone(stale['live'])
                self.assertTrue(stale['delayed'])
                self.assertIsNone(self.read(unit, MONDAY+storage.WIDTH[unit])['live'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM candles').fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM raw_events WHERE kind='kline_multi'").fetchone()[0], 10)
        self.assertEqual(web.symbol_detail(SYMBOL, self.data, NOW)['quote']['tickSize'], '0.10')

    def test_stale_out_of_order_and_cross_market_data_do_not_replace_live_futures(self):
        collector.stream_event(self.db, event('1m'), NOW)
        collector.stream_event(self.db, event('1m', stamp=NOW-1, close='99'), NOW)
        collector.stream_event(self.db, dict(event('1m', close='99'), kind='spot_kline_1m'), NOW)
        collector.stream_event(self.db, dict(event('5m', close='99'), kind='kline_1m'), NOW)
        malformed = event('1m', close='99')
        malformed['data']['k']['T'] += 1
        collector.stream_event(self.db, malformed, NOW)
        self.assertEqual(self.read('1m')['live']['close'], '101.1')
        self.assertIsNone(self.read('spot_1m')['live'])
        self.assertIsNone(self.read('5m')['live'])

    def test_weekly_alignment_boundary_clock_and_final_packet(self):
        week = 7*storage.DAY
        self.assertEqual(storage.frame_start('1w', MONDAY-1), MONDAY-week)
        self.assertEqual(storage.frame_start('1w', MONDAY+week-1), MONDAY)
        with self.assertRaises(ValueError):
            invalid = bar('1w', -2)
            invalid[0] += storage.DAY
            invalid[6] += storage.DAY
            storage.save_bars(self.db, SYMBOL, '1w', [invalid], NOW)
        collector.stream_event(self.db, event('1w', -1, final=True), NOW)
        collector.stream_event(self.db, event('1w'), NOW)
        payload = self.read('1w')
        self.assertEqual(payload['candles'], [web.candle_fields(bar('1w', -1))])
        self.assertFalse(payload['gap'])
        self.assertEqual(payload['live']['openMs'], MONDAY)
        storage.put(self.db, '', 'clock', NOW, dict(offset=1000))
        self.assertEqual(self.read('1w')['serverTime'], NOW+1000)
        self.assertIsNone(self.read('1w', NOW+120001)['live'])

    def test_watchlist_restart_drains_buffered_batches_with_exchange_confirmed_close(self):
        final = event('15m', -1, final=True, stamp=MONDAY+90)
        next_open = event('15m', stamp=MONDAY+100)
        output = b''.join(json.dumps([msg]).encode()+b'\n' for msg in (final, next_open))
        process = Mock(stdout=io.BufferedReader(io.BytesIO(output)))
        with patch.object(collector, 'now_ms', return_value=MONDAY-500):
            collector.stop_stream(self.db, process)
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        process.kill.assert_not_called()
        storage.put(self.db, '', 'clock', MONDAY-500, dict(offset=600))
        payload = self.read('15m', MONDAY-500)
        self.assertEqual(payload['candles'], [web.candle_fields(bar('15m', -1))])
        self.assertEqual(payload['live']['openMs'], MONDAY)
        with patch.object(web, 'now_ms', return_value=MONDAY-500):
            focused = web.candle_rows(SYMBOL, '15m', 400, self.data, at=str(MONDAY))
        self.assertEqual(focused['candles'],payload['candles'])
        self.assertIsNone(focused['live'])

    def test_rest_rechecks_every_unconfirmed_close_and_does_not_rearchive_matches(self):
        frame = '30m'
        rows = [bar(frame, i) for i in range(-5, 1)]
        storage.save_bars(self.db, SYMBOL, frame, [bar(frame, -5, '99'), *rows[1:-1]], NOW)
        for name in ('first:', 'confirmed:'):
            storage.put(self.db, SYMBOL, name+frame, rows[0][0], rows[0][0])
        self.db.execute('DELETE FROM raw_events')  # Simulate completed archival.
        with patch.object(collector, 'request', side_effect=[rows, rows[-4:]]) as fetch, \
                patch.object(collector, 'now_ms', return_value=NOW):
            collector.collect_symbol(self.db, SYMBOL, frame)
            self.assertEqual(fetch.call_args.kwargs['startTime'], rows[0][0])
            collector.collect_symbol(self.db, SYMBOL, frame)
            self.assertEqual(fetch.call_args.kwargs['startTime'], rows[-4][0])
        self.assertEqual(self.db.execute('SELECT count(*) FROM raw_events').fetchone()[0], 1)
        collector.stream_event(self.db, event(frame, -1, final=True, close='99'), NOW)
        self.assertEqual(storage.tail(self.db, SYMBOL, frame, NOW, 400), rows[:-1])
        self.assertIsNone(self.read(frame)['live'])

    def test_new_listing_and_gap_are_distinct(self):
        with patch.object(collector, 'request', return_value=[bar('1w')]):
            collector.backfill(self.db, SYMBOL, '1w', NOW, reconcile=True)
        self.assertEqual(self.read('1w')['candles'], [])
        for offset in (-3, -1):
            storage.save_bars(self.db, SYMBOL, '1w', [bar('1w', offset)], NOW)
        self.assertTrue(self.read('1w')['gap'])
        storage.save_bars(self.db, SYMBOL, '1w', [bar('1w', -2)], NOW)
        self.assertFalse(self.read('1w')['gap'])


class StreamTests(DashboardCase):
    def test_authenticated_tail_stream_releases_snapshots_and_closes_on_logout(self):
        self.serve()
        path = f'/api/symbols/{SYMBOL}/candles/stream?frame=15m'
        self.request(401, path)
        self.login()
        self.request(400, path.replace('15m', '2m'))
        with closing(storage.database(self.root/'data/market.sqlite3', initialize=True)) as db, \
                patch.object(web, 'now_ms', return_value=NOW), \
                closing(HTTPConnection(*self.server.server_address, timeout=4)) as conn:
            with db:
                storage.put(db, SYMBOL, 'ticker', NOW, dict(lastPrice='100'))
                storage.save_bars(db, SYMBOL, '15m', [bar('15m', i) for i in range(-5, 0)], NOW)
            conn.request('GET', path, headers={'Host': self.host, 'Cookie': self.cookie})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('X-Accel-Buffering'), 'no')
            self.assertEqual(response.headers.get_content_type(), 'text/event-stream')

            def receive():
                line = response.readline()
                self.assertTrue(line.startswith(b'data: '))
                self.assertEqual(response.readline(), b'\n')
                return json.loads(line[6:])

            first = receive()
            self.assertEqual(len(first['candles']), 2)
            self.assertIsNone(first['live'])
            with db:
                collector.stream_event(db, event('15m'), NOW)
            self.assertEqual(receive()['live']['close'], '101.1')
            self.request(200, '/logout', {})
            self.assertEqual(response.read(), b'')
