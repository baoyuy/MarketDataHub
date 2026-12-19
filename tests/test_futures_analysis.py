import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/nofx-futures-analysis/scripts'
sys.path.insert(0, str(SCRIPTS))
import analyze
import evaluation
import forecast
import futures_public as public
import scorecard
import signals
from analogs import analogs
from indicators import MINUTE, closed, flow, positioning, technicals
from market import HOUR, announcements, funding, pivots, relative, structure
from risk import evaluate, walk


SYMBOL = 'CLOUSDT'
STEP = 5*MINUTE
END = 20_000*1440*MINUTE
NOW = END+8_000


def candles(interval, count):
    width = public.INTERVALS[interval]*MINUTE
    return [[END-index*width, 100, 102, 98, 100, 10, END-(index-1)*width-1, 1000, 1, 6, 600, 0]
            for index in range(count, 0, -1)]


def sample():
    data = dict(source=public.BASE, time={'serverTime': NOW},
                exchangeInfo=[dict(symbol=SYMBOL, contractType='PERPETUAL', status='TRADING')],
                fundingInfo=[], fundingRate=[dict(symbol=SYMBOL, fundingTime=END, fundingRate='0.001')],
                openInterest=dict(symbol=SYMBOL, time=NOW, openInterest='150'),
                depth=dict(T=NOW, bids=[[99, 1]], asks=[[101, 1]]))
    data['ticker/bookTicker'] = dict(symbol=SYMBOL, time=NOW, bidPrice=99, askPrice=101)
    for pair, intervals in public.markets(SYMBOL).items():
        data[pair+'_24h'] = dict(symbol=pair, closeTime=NOW, lastPrice=100, highPrice=105,
                                 lowPrice=91, priceChangePercent=4, quoteVolume=1000000)
        data[pair+'_mark'] = dict(symbol=pair, time=NOW, markPrice=100, indexPrice=100,
                                  lastFundingRate=0.0002, nextFundingTime=END+4*60*MINUTE)
        for interval in intervals:
            data[pair+'_'+interval] = candles(interval, 300 if interval == '5m' else 50)
    for name in (*public.RATIOS, 'takerlongshortRatio', 'openInterestHist'):
        data[name] = [dict(timestamp=END-index*STEP, symbol=SYMBOL, longShortRatio=1,
                           buySellRatio=1.5, sumOpenInterest=400-index) for index in range(299, -1, -1)]
    return data


class FuturesTests(unittest.TestCase):
    def test_symbols_and_btc_coverage(self):
        for value in ['clo', 'CLO/USDT', 'CLO-USDT', '$CLOUSDT']:
            self.assertEqual(analyze.normalize(value), SYMBOL)
        self.assertEqual(analyze.normalize('1000pepe'), '1000PEPEUSDT')
        for value in ['../CLO', 'CLO; echo', '', 'BTC/USDC']:
            with self.assertRaises(ValueError):
                analyze.normalize(value)
        self.assertEqual(set(public.markets(public.BTC)[public.BTC]), set(public.INTERVALS))

    def test_closed_indicators_and_active_volume(self):
        bars = candles('5m', 60)
        bars.append([END, 100, 1000, 1, 999, 10, END+STEP-1, 9999, 3, 10, 9999, 0])
        complete = closed(bars, '5m', NOW)
        self.assertEqual(technicals(complete)['atr14'], 4)
        self.assertEqual(technicals(complete)['macdHist'], [0, 0, 0])
        self.assertEqual(flow(complete[-3:])['netUSDT'], 600)
        self.assertEqual(flow(complete[-3:])['vwap'], 100)
        del bars[-5]
        with self.assertRaises(ValueError):
            closed(bars, '5m', NOW)

    def test_price_and_interest_use_same_window(self):
        bars = candles('5m', 60)
        bars[-2][4] = 101
        rows = [dict(timestamp=END-4*STEP, sumOpenInterest=50), dict(timestamp=END-STEP, sumOpenInterest=60)]
        changes = positioning(rows, bars, NOW, SYMBOL)['changes']
        self.assertEqual(changes, {'15m': {'oiPct': 20, 'pricePct': 1}})

    def test_critical_data_fail_closed(self):
        for key in ['time', SYMBOL+'_24h', 'exchangeInfo', SYMBOL+'_5m']:
            data = sample()
            del data[key]
            with self.assertRaises((KeyError, ValueError)):
                analyze.summarize(data, SYMBOL, NOW)
        with self.assertRaises(ValueError):
            analyze.summarize(sample(), SYMBOL, NOW+20_001)
        data = sample()
        data[SYMBOL+'_mark']['symbol'] = 'ETHUSDT'
        with self.assertRaises(ValueError):
            analyze.summarize(data, SYMBOL, NOW)

    def test_missing_or_stale_inputs_are_reported(self):
        data = sample()
        data[SYMBOL+'_1h'].pop()
        data['topLongShortPositionRatio'] = data['topLongShortPositionRatio'][:-5]
        data['openInterestHist'].pop(-13)
        result = analyze.summarize(data, SYMBOL, NOW)
        self.assertEqual(result['status'], 'partial')
        self.assertNotIn('1h', result[SYMBOL])
        self.assertNotIn('ratios', result)
        self.assertNotIn('60m', result['aligned']['changes'])

    def test_cache_reuse_refresh_and_recovery(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(analyze, 'CACHE', Path(temp)), \
                patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', side_effect=lambda symbol: sample()) as remote:
            first = analyze.run(SYMBOL)
            self.assertEqual(first['status'], 'complete')
            self.assertEqual(analyze.run(SYMBOL)['via'], 'cache')
            remote.assert_called_once_with(SYMBOL)
            with patch.object(analyze, 'remote', side_effect=OSError('offline')):
                with self.assertRaises(OSError):
                    analyze.run(SYMBOL, refresh=True)
                file = Path(first['file'])
                data = json.loads(file.read_bytes())
                data['time']['serverTime'] = END-1
                file.write_text(json.dumps(data))
                with self.assertRaises(OSError):
                    analyze.run(SYMBOL)
                file.write_text('{')
                with self.assertRaises(OSError):
                    analyze.run(SYMBOL)

    def test_risk_direction_and_budget(self):
        result = evaluate('short', 0.0597, 0.0626, [0.0563, 0.052, 0.0475])
        self.assertEqual(result['gross'][1]['rewardRisk'], 2.655)
        self.assertEqual(evaluate('long', 100, 98, [104], 10)['quantityBeforeCosts'], 5)
        for stop, targets in [(100, [105]), (101, [110]), (95, [99]), (95, [104, 102])]:
            with self.assertRaises(ValueError):
                evaluate('long', 100, stop, targets)

    def test_only_retry_once_if_batch_crosses_close(self):
        mixed = dict(sample(), startedAt=END-1)
        with tempfile.TemporaryDirectory() as temp, patch.object(analyze, 'CACHE', Path(temp)), \
                patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', side_effect=[mixed, mixed, mixed, sample()]) as remote:
            with self.assertRaises(ValueError):
                analyze.run(SYMBOL)
            self.assertEqual(remote.call_count, 2)
            self.assertFalse(list(Path(temp).rglob('*.json')))
            self.assertEqual(analyze.run(SYMBOL)['status'], 'complete')
            self.assertEqual(remote.call_count, 4)


class EvidenceTests(unittest.TestCase):
    def test_funding_cadence_coverage_and_gap(self):
        data = sample()
        data['fundingRate'] = [dict(symbol=SYMBOL, fundingTime=END-index*4*HOUR,
                                    fundingRate='0.0001') for index in range(181, -1, -1)]
        result = funding(data, SYMBOL, NOW)
        self.assertEqual(result['intervalHours'], 4)
        self.assertEqual(result['7d']['samples'], 42)
        self.assertEqual(result['30d']['currentPercentile'], 100)
        data['fundingRate'].pop(-3)
        self.assertIsNone(funding(data, SYMBOL, NOW)['7d']['currentPercentile'])
        data['fundingInfo'] = [dict(symbol=SYMBOL, fundingIntervalHours=8)]
        with self.assertRaises(ValueError):
            funding(data, SYMBOL, NOW)

    def test_quote_depth_costs_and_quantity(self):
        depth = dict(bids=[[99, 5]], asks=[[101, 1], [102, 1]])
        self.assertAlmostEqual(walk(depth, 2)['buyBps'], 150)
        self.assertAlmostEqual(walk(depth, 2)['sellBps'], 100)
        self.assertIsNone(walk(depth, 3)['buyBps'])
        depth['asks'].reverse()
        with self.assertRaises(ValueError):
            walk(depth, 1)
        result = evaluate('long', 100, 98, [104], 10, fee_bps=5, slippage_bps=3,
                          exit_bps=4, funding_pct=0.1, settlements=2, step=0.5)
        self.assertAlmostEqual(result['lossPerUnit'], 2+0.08+0.0882+0.2)
        self.assertAlmostEqual(result['net'][0]['rewardRisk'], (4-0.08-0.0936-0.2)/2.3682)
        self.assertEqual(result['quantityAfterCosts'], 4)
        self.assertLessEqual(result['estimatedLossUSDT'], 10)
        for rate, expected in [(0.1, 0), (-0.1, 0.1)]:
            short = evaluate('short', 100, 101, [98], funding_pct=rate, settlements=1)
            self.assertAlmostEqual(short['assumptions']['fundingDebitPerUnit'], expected)
        with self.assertRaises(ValueError):
            evaluate('long', 100, 99, [102], fee_bps=-1)

    def test_optional_inputs_and_core_anomalies(self):
        data = sample()
        data['exchangeInfo'][0].update(baseAsset='CLO', quoteAsset='USDT')
        data['spotInfo'] = dict(symbol=SYMBOL, baseAsset='CLO', quoteAsset='USDT', status='TRADING')
        data['spot5m'] = candles('5m', 40)
        for bar in data['spot5m']:
            bar[10] = 100
        report = analyze.summarize(data, SYMBOL, NOW)
        self.assertTrue(report['spot']['15m']['opposed'])
        data['spotInfo']['baseAsset'] = 'OTHER'
        report = analyze.summarize(data, SYMBOL, NOW)
        self.assertFalse(report['spot']['available'])
        self.assertEqual(report['status'], 'complete')
        data[SYMBOL+'_15m'][-1][4] = 101
        data['openInterestHist'][-1]['sumOpenInterest'] = -5
        data['depth']['asks'][0][1] = -1
        report = analyze.summarize(data, SYMBOL, NOW)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['decision']['state'], 'NO_TRADE')
        self.assertNotIn('aligned', report)
        self.assertNotIn('book', report)
        self.assertIn('15m 与5分钟收盘价不一致', report['missing'])

    def test_news_only_matches_same_token_and_as_of_time(self):
        data = dict(announcements=[dict(code='future', releaseDate=NOW+1, title='Delist CLOUSDT'),
                                   dict(code='wrong', releaseDate=END, title='Delist CLOTHING'),
                                   dict(code='old', releaseDate=END-8*24*HOUR, title='Delist CLO')])
        self.assertFalse(announcements(data, SYMBOL, NOW)['risk'])
        data['announcements'].append(dict(code='right', releaseDate=END, title='Will Delist CLO/USDT'))
        report = announcements(data, SYMBOL, NOW)
        self.assertTrue(report['risk'])
        self.assertEqual(len(report['recentMatches']), 1)

    def test_confirmed_swings_and_aligned_beta(self):
        bars = candles('1h', 80)
        bars[-3][2] = 104
        self.assertEqual(pivots(bars[:-1], 2), [])
        self.assertEqual(pivots(bars, 2), [(77, 104)])
        bars[-1][2] = 105
        self.assertIn('长上影', structure(bars)['patterns'])
        for index, bar in enumerate(bars):
            bar[4] = 100+index % 2
        self.assertAlmostEqual(relative(bars, bars)['beta'], 1)
        self.assertIsNone(relative(bars, bars[:-2]+bars[-1:]))

    def test_analogs_split_and_nonoverlapping_forward_windows(self):
        bars = candles('15m', 400)
        comparison = analogs(bars, 5, 1)
        self.assertEqual(comparison['earlier']['count'], 64)
        self.assertEqual(comparison['recent']['count'], 24)
        self.assertAlmostEqual(comparison['earlier']['longAfterCostPct'], -0.12)
        bars[-1][4] = 1000
        self.assertEqual(analogs(bars, 5, 1)['earlier'], {'count': 0})


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(side='short', state='FORMING', createdMs=END-3*STEP+1000,
                         expiresMs=END+HOUR, zone=[0.0593, 0.0600], level=0.0593,
                         entryBand=[0.058, 0.0593], stop=0.0626, targets=[0.0563])
        self.five = candles('5m', 40)
        self.fifteen = candles('15m', 40)
        self.five[-1][1:5] = [0.0588, 0.0591, 0.05646, 0.05768]
        self.fifteen[-1][1:5] = [0.05943, 0.06187, 0.05646, 0.05768]

    def check(self, now, price):
        return signals.review(self.plan, self.five, self.fifteen, now, price)

    def test_clo_intrabar_rebound_never_confirms_a_retest(self):
        self.five.append([END, 0.05768, 0.06217, 0.05756, 0.06134, 1, END+STEP-1])
        self.assertEqual(self.check(END+2*MINUTE, 0.06129)['state'], 'WAITING')
        self.five[-1][2:5] = [0.06481, 0.05756, 0.06190]
        self.assertEqual(self.check(END+STEP-1, 0.06174)['state'], 'WAITING')
        self.five[-1][4] = 0.06308
        checked = self.check(END+STEP, 0.06308)
        self.assertEqual(checked['state'], 'INVALIDATED')
        self.assertNotIn('triggerMs', checked)
        self.assertEqual(self.plan['state'], 'FORMING')

    def test_trigger_late_entry_expiry_and_gaps(self):
        self.five.append([END, 0.05768, 0.0597, 0.05756, 0.059, 1, END+STEP-1])
        self.assertEqual(self.check(END, 0.05768)['state'], 'WAITING')
        self.assertEqual(self.check(END+STEP, 0.059)['state'], 'TRIGGERED')
        self.assertEqual(self.check(END+STEP, 0.057)['state'], 'STALE')
        self.five.append([END+STEP, 0.059, 0.0591, 0.0586, 0.0589, 1, END+2*STEP-1])
        self.assertEqual(self.check(END+2*STEP, 0.059)['state'], 'STALE')
        self.plan['expiresMs'] = END+STEP
        self.assertEqual(self.check(END+STEP, 0.059)['state'], 'EXPIRED')
        self.five.pop(-4)
        self.assertEqual(self.check(END, 0.059)['state'], 'STALE')

    def test_positive_trigger_is_subject_to_independent_vetoes(self):
        data = sample()
        data['exchangeInfo'][0]['filters'] = [dict(filterType='PRICE_FILTER', tickSize='0.01')]
        data['depth'] = dict(T=NOW, bids=[[99.99, 100]], asks=[[100.01, 100]])
        data['ticker/bookTicker'].update(bidPrice=99.99, askPrice=100.01)
        data[SYMBOL+'_5m'][-4][4] = 100.5
        data[SYMBOL+'_15m'][-2][4] = 100.5
        for bar in data[SYMBOL+'_5m'][-3:-1]:
            bar[3] = 100
        plan = dict(side='long', state='FORMING', createdMs=END-4*STEP+1000,
                    expiresMs=END+HOUR, zone=[99, 99.9], level=99.9, entryBand=[99.9, 100.5],
                    stop=97, targets=[106])
        previous = dict(plans={'long': plan})

        def decision(**options):
            return analyze.build(data, SYMBOL, NOW, dict(analyze.DEFAULTS, **options), previous)[0]['decision']

        self.assertEqual(decision()['action'], '做多')
        self.assertEqual(decision(eventRisk=True)['action'], '观望')
        self.assertEqual(decision(probeUSDT=1000000)['action'], '观望')
        self.assertEqual(decision(feeBps=100)['action'], '观望')
        self.assertEqual(decision(holdHours=9)['plans']['long']['risk']['assumptions']['settlements'], 2)
        data['depth']['T'] = END-1
        self.assertEqual(decision()['action'], '观望')
        data['depth']['T'] = NOW
        data['fundingRate'] = []
        self.assertEqual(decision()['action'], '观望')

    def test_first_target_already_traded(self):
        self.five.append([END, 0.05768, 0.0597, 0.056, 0.059, 1, END+STEP-1])
        self.assertEqual(self.check(END+STEP, 0.059)['state'], 'STALE')

    def test_replay_does_not_use_future_records_or_write_a_plan(self):
        data = sample()
        data['exchangeInfo'][0]['filters'] = [dict(filterType='PRICE_FILTER', tickSize='0.01')]
        with tempfile.TemporaryDirectory() as temp, patch.object(analyze, 'CACHE', Path(temp)), \
                patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', return_value=data) as remote:
            first = analyze.run('clo', budget=12)
            second = analyze.run('clo', budget=14)
            self.assertEqual(first['decision']['plans']['long']['level'], second['decision']['plans']['long']['level'])
            self.assertEqual(second['via'], 'cache')
            folder = Path(temp)/SYMBOL/'plans'
            saved = list(folder.glob('*.json'))
            self.assertEqual(len(saved), 1)
            self.assertNotIn('budget', saved[0].read_text())
            data['time']['serverTime'] += 1000
            updated = analyze.run('clo', refresh=True)
            self.assertEqual(updated['decision']['prior']['long']['state'], 'FORMING')
            self.assertEqual(updated['decision']['plans']['long']['created'], first['decision']['plans']['long']['created'])
            before = {path: path.stat().st_mtime_ns for path in Path(temp).rglob('*.json')}
            old = analyze.run('clo', replay=first['file'])
            self.assertTrue(old['decision']['historicalOnly'])
            self.assertEqual(old['decision']['prior'], {})
            self.assertEqual(before, {path: path.stat().st_mtime_ns for path in Path(temp).rglob('*.json')})
            self.assertEqual(remote.call_count, 2)


class ForecastTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = sample()
        self.report = analyze.summarize(self.data, SYMBOL, NOW)

    def make_record(self, timestamp=NOW):
        return forecast.forecast(self.report, timestamp)

    def history(self, end, bars=None, fetch=None):
        def unexpected(*args):
            self.fail(f'Unexpected historical lookup: {args}')
        return evaluation.CandleHistory(bars or [], end, fetch or unexpected)

    def test_three_frozen_horizons_and_estimates(self):
        record = self.make_record()
        self.assertEqual(record['primary'], '1h')
        self.assertEqual(sum(record['weights'].values()), 100)
        for unit, width in [('15m', 1), ('1h', 2), ('4h', 4)]:
            item = record['horizons'][unit]
            self.assertEqual(item['dueMs'], END+STEP+public.INTERVALS[unit]*MINUTE)
            self.assertEqual([item['lower'], item['upper']], [100-width, 100+width])
            self.assertEqual(item['confidence'], max(item['estimates'].values()))
            self.assertEqual(sum(item['estimates'].values()), 100)
            self.assertIsNone(item['factors']['spot'])
        for score in range(-100, 101):
            result = forecast.estimate(dict.fromkeys(forecast.WEIGHTS, score/100))
            self.assertEqual(sum(result['estimates'].values()), 100)
            self.assertEqual(result['confidence'], max(result['estimates'].values()))
        for value, expected in [(-1, '下跌'), (0, '震荡'), (1, '上涨')]:
            self.assertEqual(forecast.estimate(dict.fromkeys(forecast.WEIGHTS, value))['direction'], expected)

    def test_score_uses_exact_closed_bar_not_other_extremes_or_current_price(self):
        item = self.make_record(END-HOUR)['horizons']['1h']
        bars = candles('5m', 3)
        bars[-1][2:4] = [200, 10]
        self.assertIsNone(evaluation.settle(item, self.history(END-1, bars)))
        for price, label in [(102, '震荡'), (98, '震荡'), (102.001, '上涨'), (97.999, '下跌')]:
            bars[-1][4] = price
            result = evaluation.settle(item, self.history(END+HOUR, bars))
            self.assertEqual(result['actual'], label)
            self.assertEqual(result['correct'], label == item['direction'])

    def test_same_snapshot_replay_verify_and_partial_never_pad_scores(self):
        with patch.object(analyze, 'CACHE', self.root), patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', return_value=self.data) as remote:
            first = analyze.run(SYMBOL)
            self.assertEqual(first['trackRecord']['stats']['pending'], 1)
            again = analyze.run(SYMBOL, feeBps=20)
            self.assertEqual(first['forecast'], again['forecast'])
            self.assertEqual(analyze.run(SYMBOL, verify=True)['trackRecord']['stats']['issued'], 1)
            self.assertNotIn('forecast', analyze.run(SYMBOL, replay=first['file']))
            self.assertEqual(analyze.stats('ALL')['overall']['issued'], 1)
            self.assertEqual(remote.call_count, 1)
            self.data['time']['serverTime'] += 1
            self.data[SYMBOL+'_1h'].pop()
            partial = analyze.run(SYMBOL, refresh=True)
            self.assertIsNone(partial['forecast'])
            self.assertEqual(partial['trackRecord']['stats']['issued'], 1)

    def test_pre_close_draft_does_not_create_a_prediction_or_advance_plan(self):
        with patch.object(analyze, 'CACHE', self.root), patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', return_value=self.data):
            draft = analyze.run(SYMBOL, draft=True)
            self.assertTrue(draft['draftOnly'])
            self.assertNotIn('forecast', draft)
            self.assertFalse(list(self.root.iterdir()))
            self.assertEqual(analyze.run(SYMBOL)['trackRecord']['stats']['issued'], 1)

    def test_missing_older_history_retries_without_grading_wrong(self):
        folder = self.root/SYMBOL
        record = self.make_record(END-HOUR)
        analyze.store(folder/'predictions'/f"{record['snapshotMs']:015d}.json", record)
        broken = self.history(END, fetch=lambda *args: [])
        _, summary = scorecard.update_ledger(folder, END, None, broken, analyze.store)
        self.assertEqual(summary['stats']['unverified'], 1)
        self.assertIsNone(summary['stats']['all']['accuracyPct'])
        self.assertIn('warning', summary)
        def fetch(interval, start, end):
            self.assertEqual(interval, '5m')
            return candles(interval, (end-start)//STEP)
        _, summary = scorecard.update_ledger(folder, END, None, self.history(END, fetch=fetch), analyze.store)
        self.assertEqual(summary['stats']['all']['total'], 1)
        self.assertEqual(summary['lastVerified']['close'], 100)
        self.assertEqual(summary['auxiliary']['4h']['total'], 0)
        _, retry = scorecard.update_ledger(folder, END, None, self.history(END), analyze.store)
        self.assertEqual(summary['lastVerified'], retry['lastVerified'])

    def test_conflicting_closes_cannot_freeze_an_incorrect_result(self):
        folder = self.root/SYMBOL
        record = self.make_record(END-HOUR)
        analyze.store(folder/'predictions'/f"{record['snapshotMs']:015d}.json", record)
        self.data[SYMBOL+'_5m'][-1][4] = 101
        with patch.object(analyze, 'CACHE', self.root), patch.object(analyze, 'milliseconds', return_value=NOW), \
                patch.object(analyze, 'remote', return_value=self.data):
            for verify in (True, False):
                report = analyze.run(SYMBOL, verify=verify)
                self.assertEqual(report['status'], 'partial')
                self.assertTrue(report['missing'])
                self.assertEqual(report['trackRecord']['stats']['unverified'], 1)
                self.assertFalse((folder/'reports').exists())
                self.assertFalse((folder/'plans').exists())
            self.data[SYMBOL+'_5m'][-1][4] = 100
            self.data['time']['serverTime'] += 1
            clean = analyze.run(SYMBOL, verify=True)
            self.assertEqual(clean['trackRecord']['lastVerified']['close'], 100)
            self.assertEqual(clean['trackRecord']['stats']['issued'], 1)

    def test_inconsistent_report_is_quarantined_not_silently_rewritten(self):
        folder = self.root/SYMBOL
        record = self.make_record(END-HOUR)
        name = f"{record['snapshotMs']:015d}"
        analyze.store(folder/'predictions'/f'{name}.json', record)
        history = self.history(END, candles('5m', 12))
        scorecard.update_ledger(folder, END, None, history, analyze.store)
        path = folder/'reports'/f'{name}.1h.json'
        original = json.loads(path.read_bytes())
        for field in ('correct', 'close', 'dueMs'):
            invalid = deepcopy(original)
            if field == 'correct':
                invalid['result'][field] = not original['result'][field]
            else:
                del invalid['result'][field]
            path.write_text(json.dumps(invalid))
            _, summary = scorecard.update_ledger(folder, END, None, history, analyze.store)
            self.assertEqual(summary['stats']['unverified'], 1)
            self.assertEqual(summary['stats']['all']['total'], 0)
            self.assertEqual(len(summary['recordErrors']), 1)
            self.assertEqual(json.loads(path.read_bytes()), invalid)
            offline = scorecard.statistics([folder], END)
            self.assertFalse(offline['recentRecords'])
            self.assertTrue(offline['outstanding'][0]['recordError'])

    def test_per_symbol_windows_overlap_milestones_and_accuracy_filters(self):
        bars = candles('5m', 400)
        for symbol, number in [(SYMBOL, 101), (public.BTC, 1)]:
            folder = self.root/symbol
            for index in range(number):
                issued = END-6*HOUR-(number-index)*STEP
                record = self.make_record(issued)
                record['symbol'] = symbol
                record['horizons']['1h'].update(direction='震荡' if index%2 else '上涨',
                                                confidence=60 if index%2 else 75)
                analyze.store(folder/'predictions'/f'{issued:015d}.json', record)
            _, summary = scorecard.update_ledger(folder, END, None, self.history(END, bars), analyze.store)
            if symbol == SYMBOL:
                self.assertEqual(len(summary['milestones']), 4)
                self.assertEqual(summary['stats']['overlapCount'], 100)
                self.assertEqual(summary['stats']['nonOverlapping']['total'], 9)
        with patch.object(analyze, 'CACHE', self.root), patch.object(analyze, 'milliseconds', return_value=END):
            result = analyze.stats(SYMBOL, errors_only=True, limit=3)
            self.assertEqual(result['overall']['all']['correct'], 50)
            self.assertEqual(result['overall']['recent']['10']['correct'], 5)
            self.assertEqual(result['overall']['recent']['30']['correct'], 15)
            self.assertEqual(result['overall']['recent']['100']['correct'], 50)
            self.assertEqual(len(result['recentRecords']), 3)
            self.assertTrue(all('review' in row for row in result['recentRecords']))
            self.assertEqual(analyze.stats('ALL')['overall']['all']['total'], 102)
            self.assertEqual(analyze.stats(SYMBOL, minimum=70)['overall']['all']['wrong'], 51)
            self.assertEqual(analyze.stats('BTC')['overall']['issued'], 1)

    def test_only_eligible_matching_signals_enter_trial(self):
        self.report['decision'].update(state='TRIGGERED', action='做多')
        self.report['decision']['plans']['long'] = dict(state='TRIGGERED', veto=[],
                                                       risk=dict(net=[dict(rewardRisk=2)]))
        self.assertEqual(forecast.main_plan(self.report, '上涨')['action'], '做多')
        for label in ('震荡', '下跌'):
            self.assertEqual(forecast.main_plan(self.report, label)['action'], '观望')
        self.report['decision']['plans']['long']['veto'] = ['有事件风险']
        self.assertEqual(forecast.main_plan(self.report, '上涨')['action'], '观望')

    def trial(self):
        record = self.make_record(END-2*STEP+1)
        record['mainPlan'] = dict(side='long', action='做多', stop=99, targets=[102], entryBand=[100, 100.5])
        report = deepcopy(self.report)
        risk = evaluate('long', 100, 99, [102], fee_bps=5)
        report['decision']['plans']['long']['risk'] = risk
        report['assumptions'] = dict(analyze.DEFAULTS, holdHours=1/12)
        evaluation.freeze_trial(record, report, dict(plans={'long': dict(triggerMs=END-2*STEP)}))
        return record

    def test_stop_target_order_and_timeout_expectancy(self):
        record = self.trial()
        bars = candles('5m', 2)
        results = []
        for prices, expected in [([100, 102, 100, 101], 'TARGET'), ([100, 101, 98, 101], 'STOP'),
                                 ([100, 101, 100, 100], 'TIMEOUT'), ([101, 102, 100, 101], 'SKIPPED')]:
            bars[-1][1:5] = prices
            result = evaluation.settle_trial(record, self.history(END, bars))
            self.assertEqual(result['state'], expected)
            results.append(result)
        self.assertLess(results[2]['netR'], 0)
        stats = scorecard.plan_stats(results)
        self.assertEqual(stats['winPct'], 50)
        self.assertEqual(stats['priced'], 3)
        self.assertAlmostEqual(stats['meanNetR'], sum(row['netR'] for row in results[:3])/3)
        self.assertEqual(evaluation.touch([0, 100, 101, 98], -1, 98, 101)[0], 'UNCERTAIN')

    def test_ambiguous_candle_uses_minutes_or_is_excluded(self):
        record = self.trial()
        minute_bars = [[END-index*MINUTE, 100, 100, 100, 100, 1, END-(index-1)*MINUTE-1, 100, 1, 1, 100]
                       for index in range(5, 0, -1)]
        minute_bars[0][2:4] = [102, 98]
        history = self.history(END, candles('5m', 2), lambda *args: minute_bars)
        result = evaluation.settle_trial(record, history)
        self.assertEqual(result['state'], 'UNCERTAIN')
        self.assertIsNone(scorecard.plan_stats([result])['winPct'])
        minute_bars[0][2] = 100
        minute_bars[1][2] = 102
        self.assertEqual(evaluation.settle_trial(record, history)['state'], 'STOP')
        minute_bars.reverse()
        self.assertIsNone(evaluation.settle_trial(record, history))

    def test_one_trigger_counted_once_across_fresh_snapshots(self):
        folder = self.root/SYMBOL
        record = self.trial()
        for offset in (0, 1):
            issued = record['snapshotMs']+offset
            analyze.store(folder/'predictions'/f'{issued:015d}.json', dict(record, snapshotMs=issued))
        bars = candles('5m', 1)
        bars[-1][3] = 100
        _, results = scorecard.update_ledger(folder, END, None, self.history(END, bars), analyze.store)
        self.assertEqual(results['plans']['outcomes'], {'TARGET': 1})
        self.assertEqual(results['stats']['pending'], 2)


if __name__ == '__main__':
    unittest.main()
