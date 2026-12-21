import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import lens
import storage


PAIR = 'ETHUSDT'
END = 20_000*storage.DAY
NOW = END+30_000
HOUR = storage.WIDTH['1h']
STEP = storage.WIDTH['5m']


def candles(frame, count, *, price=100, slope=0, buyer=7, end=END):
    step = storage.WIDTH[frame.removeprefix('spot_')]
    result = []
    for i in range(count):
        t = end-(count-i)*step
        p = price+i*slope
        result.append([t,p,p+2,p-2,p,10,t+step-1,10*p,10,buyer,buyer*p,0])
    return result


class TerminalLensTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        # There is deliberately no latest ticker, receipt ledger, forecast or order book.
        self.db.executescript('''CREATE TABLE candles(symbol,frame,opened,payload,PRIMARY KEY(symbol,frame,opened));
            CREATE TABLE series(symbol,name,observed,payload,PRIMARY KEY(symbol,name,observed));''')

    def bars(self, frame, items, symbol=PAIR):
        self.db.executemany('INSERT INTO candles VALUES(?,?,?,?)',
                            [(symbol,frame,r[0],json.dumps(r)) for r in items])

    def observation(self, name, t, **row):
        self.db.execute('INSERT INTO series VALUES(?,?,?,?)',(PAIR,name,t,json.dumps(row)))

    def query(self, *, snapshot=False, now=NOW, **kwargs):
        result = lens.query(None if snapshot else self.db,self.root,dict(symbol=PAIR,**kwargs),now)
        json.dumps(result,allow_nan=False)
        return result

    def test_empty_and_strict_arguments(self):
        for args in ({}, None, {'symbol':42}, {'symbol':'../ETHUSDT'}, {'symbol':'BTCUSDT','extra':'1'}):
            with self.assertRaises(ValueError):
                lens.query(None,self.root,args,NOW)
        for at in ('', '1', '0'+str(END),str(END)+'.0','-1',str(NOW+1),None,END):
            with self.assertRaises(ValueError):
                self.query(at=at)
        result = self.query(snapshot=True)
        self.assertTrue(result['warnings'])
        self.assertIsNone(result['snapshotAt'])
        self.assertIsNone(result['oi']['value'])
        self.assertTrue(all(r['close'] is None and r['bias'] is None for r in result['frames']))
        self.assertFalse((self.root/'klines').exists())

    def test_technical_warmup_and_data_gaps(self):
        for frame in lens.FRAMES:
            self.bars(frame,candles(frame,50,slope=1))
        result = self.query()
        self.assertEqual(result['stage'],'上升趋势')
        self.assertEqual([r['frame'] for r in result['frames']], list(lens.FRAMES))
        for row in result['frames']:
            self.assertEqual((row['end'],row['bias'],row['n']),(END,'多',50))
            self.assertEqual((row['strength'],row['rsi14'],row['atr14']),(100,100,4))
            self.assertGreater(row['ema9'],row['ema21'])
            self.assertAlmostEqual(row['macd'],lens.indicators.technicals(candles(row['frame'],50,slope=1))['macdHist'][-1])
            self.assertAlmostEqual(row['volumeRatio'],149/138.5)
            self.assertEqual((row['support'],row['resistance']),(127,150))
            self.assertAlmostEqual(row['bollMiddle'],139.5)
            self.assertAlmostEqual(row['bollUpper']-row['bollLower'],4*(399/12)**.5)
            self.assertEqual(row['vwap'],139.5)
            self.assertEqual(row['volRank'],1.)
        self.assertEqual(result['day']['frame'],'1h')
        self.db.execute("DELETE FROM candles WHERE frame='5m' AND opened=?",(END-13*STEP,))
        self.db.execute("DELETE FROM candles WHERE frame='1h' AND opened=?",(END-HOUR,))
        fast,_,slow,*_ = self.query()['frames']
        self.assertEqual(fast['n'],12)
        self.assertIsNotNone(fast['ema9'])
        for key in ('volRank','atrPct','ema21','macd','rsi14','support','bias','bollLower','vwap'):
            self.assertIsNone(fast[key],key)
        self.assertEqual(slow['n'],0)
        self.assertIsNone(slow['close'])

    def test_vwap_rejects_mismatched_zero_volume_or_turnover(self):
        for field in (5,7):
            bars = candles('5m',20)
            bars[-1][field] = 0
            self.assertIsNone(lens._frame('5m',bars)['vwap'])

    def test_historical_cursor_excludes_future_bars_and_statistics(self):
        bars = candles('5m',288)
        bars[-1][2:5] = [110,95,106]
        self.bars('5m',bars+candles('5m',1,price=200,end=END+STEP))
        self.bars('spot_5m',candles('5m',12,price=104,buyer=3))
        for t,oi in ((END-storage.DAY,50),(END-HOUR,100),(END,125),(END+STEP,999)):
            self.observation('openInterestHist',t,sumOpenInterest=oi,sumOpenInterestValue=oi*100)
        self.observation('fundingRate',END,fundingRate='-.001')
        self.observation('fundingRate',END+1,fundingRate='.01')
        result = self.query(now=END+STEP+1,at=str(END))
        self.assertTrue(result['historical'])
        self.assertEqual(result['at'],END)
        day = result['day']
        self.assertEqual((day['frame'],day['end'],day['low'],day['high'],day['close']),('5m',END,95,110,106))
        self.assertEqual((day['turnover'],day['volume'],day['amplitudePct']),(288000,2880,15))
        self.assertAlmostEqual(day['changePct'],6)
        self.assertAlmostEqual(result['spot']['basisPct'],100*(106/104-1))
        self.assertTrue(result['spot']['opposed'])
        self.assertEqual(result['spot']['perpNet1h'],4800)
        oi = result['oi']
        self.assertEqual((oi['end'],oi['value'],oi['notional'],oi['change1h'],oi['change24h']),(END,125,12500,25,150))
        self.assertAlmostEqual(oi['price1h'],6)
        self.assertIn('1h 快速增仓',result['risks'])
        self.assertIn('近 1h 期现主动流向相反',result['risks'])
        self.assertEqual(result['funding']['paidPct'],-.1)
        self.assertIsNone(result['funding']['rank7d'])

    def test_verified_price_and_oi_window_endpoints_do_not_mix(self):
        self.bars('5m',candles('5m',20,slope=1))
        self.observation('openInterestHist',END-STEP,sumOpenInterest='120')
        self.observation('openInterestHist',END-STEP-HOUR,sumOpenInterest='100')
        self.observation('openInterestHist',END,sumOpenInterest='400',timestamp=END+STEP)
        self.observation('openInterestHist',END-2*STEP,sumOpenInterest='400',symbol='OTHERUSDT')
        result = self.query()['oi']
        self.assertEqual(result['end'],END-STEP)
        self.assertAlmostEqual(result['change1h'],20)
        self.assertAlmostEqual(result['price1h'],100*(118/106-1))
        self.assertIsNone(self.query(now=END+3*STEP)['oi']['value'])

    def test_rolling_funding_percentile_requires_complete_consistent_cadence(self):
        for i in range(91):
            t = END-8*i*HOUR+4
            self.observation('fundingRate',t,fundingRate='0.0001',fundingTime=t)
        data = self.query()['funding']
        self.assertEqual((data['n7d'],data['n30d'],data['paidPct']),(21,90,.01))
        self.assertEqual((data['rank7d'],data['rank30d']),(50,50))
        self.assertIsNone(self.query(now=END+8*HOUR+4)['funding']['rank7d'])
        self.assertIsNone(self.query(now=END+9*HOUR)['funding']['rank7d'])
        self.db.execute('DELETE FROM series WHERE observed=?',(END-12*storage.DAY+4,))
        data = self.query()['funding']
        self.assertEqual(data['rank7d'],50)
        self.assertIsNone(data['rank30d'])
        self.db.execute('DELETE FROM series WHERE observed=?',(END-storage.DAY+4,))
        self.assertIsNone(self.query()['funding']['rank7d'])

    def test_relative_hourly_comparisons_need_shared_closes(self):
        self.bars('1h',candles('1h',100,slope=1))
        self.bars('1h',candles('1h',100,price=200,slope=2),lens.BTC)
        result = self.query()['relative']
        self.assertEqual(result['hours'],72)
        self.assertAlmostEqual(result['correlation'],1)
        self.assertAlmostEqual(result['beta'],1)
        self.assertEqual(result['excess24h'],0)
        self.db.execute('DELETE FROM candles WHERE symbol=? AND opened=?',(lens.BTC,END-24*HOUR))
        partial = self.query()['relative']
        self.assertIsNone(partial['correlation'])
        self.assertIsNone(partial['excess24h'])
        self.assertIsNotNone(partial['btc1h'])
        self.assertIsNone(lens.query(self.db,self.root,{'symbol':lens.BTC},NOW)['relative']['beta'])

    def test_analog_labels_disjoint_and_never_from_future_or_current_pattern(self):
        self.bars('15m',candles('15m',500))
        current = self.query()['analog']
        # 400 input rows; compare indices 20,24,...,372, reserve the final 21 for the current pattern.
        self.assertEqual(current['count'],89)
        self.assertEqual(current['distribution'],[0,0,89,0,0])
        self.assertEqual(current['medianPct'],0)
        self.assertEqual(current['upPct'],0)
        self.db.execute('DELETE FROM candles WHERE opened<?',(END-60*storage.WIDTH['15m'],))
        sparse = self.query()['analog']
        self.assertEqual(sparse['count'],4)
        self.assertIsNone(sparse['medianPct'])
        self.assertEqual(sparse['distribution'],[])

    def test_only_finalized_offline_data_never_replays_newer_quote(self):
        data = {'time':{'serverTime':END+STEP},PAIR+'_24h':{'lastPrice':1000000},
                PAIR+'_5m':candles('5m',288)+candles('5m',1,price=150,end=END+STEP),
                'spot5m':candles('5m',12,price=105,buyer=3),
                'openInterestHist':[dict(timestamp=END+STEP,sumOpenInterest=900)],
                'fundingRate':[dict(fundingTime=END+STEP,fundingRate='.0001')]}
        folder = self.root/'klines'/PAIR
        storage.atomic_json(folder/'fixtureZ.json',data)
        latest = self.query(snapshot=True,now=END+2*STEP)
        self.assertEqual((latest['source'],latest['at'],latest['day']['close']),('snapshot',END+STEP,150))
        past = self.query(snapshot=True,now=END+2*STEP,at=str(END))
        self.assertEqual((past['snapshotAt'],past['day']['close']),(END+STEP,100))
        self.assertIsNone(past['oi']['value'])
        self.assertIsNone(past['funding']['paidPct'])
        beyond = self.query(snapshot=True,now=END+2*STEP,at=str(END+2*STEP))
        self.assertIsNone(beyond['oi']['value'])
        self.assertIsNone(beyond['day']['close'])
        self.assertFalse((self.root/'market.sqlite3').exists())

    def test_invalid_rows_do_not_become_zero_or_invalidate_other_panels(self):
        bars = candles('5m',28)
        bars[-21][4] = 'NaN'
        bars[-2] = bars[-2][:8]
        self.bars('5m',bars)
        self.observation('fundingRate',END,fundingRate='Inf')
        self.observation('openInterestHist',END,sumOpenInterest=10**600)
        result = self.query()
        self.assertEqual(result['frames'][0]['n'],20)
        self.assertEqual(result['frames'][0]['vwap'],100)
        self.assertIsNone(result['spot']['perpNet1h'])
        self.assertIsNone(result['oi']['value'])
        self.assertIsNone(result['funding']['paidPct'])

    def test_sparse_window_preserves_missing_and_duplicate_slots(self):
        rows = candles('5m',6)
        data = {PAIR+'_5m':[rows[0],rows[1],[rows[3][0]],*rows[3:]],
                'spot5m':rows,'spotInfo':{'symbol':'BTCUSDT'},
                'fundingRate':[dict(fundingTime=END,fundingRate=rate) for rate in ('.0001','.0002')]}
        window = lens._window(None,data,PAIR,'5m',NOW,5)
        self.assertEqual(set(window),{rows[i][0] for i in (1,3,4,5)})
        self.assertIsNone(window[rows[3][0]])
        self.assertEqual(window[rows[1][0]],rows[1][:11])
        self.assertEqual(len(lens._bars(None,data,PAIR,'5m',NOW)),2)
        self.assertFalse(lens._bars(None,data,PAIR,'spot_5m',NOW))
        self.assertFalse(lens._observations(None,data,PAIR,NOW,'fundingRate'))

    def test_timeline_shares_read_snapshot_before_transaction_release(self):
        self.observation('fundingRate',END,fundingRate='0.0001')
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        def hook(db,snapshot,symbol,at,paid):
            self.assertTrue(db.in_transaction)
            self.assertEqual((snapshot,symbol,at,paid),({},PAIR,END,{END:.01}))
            return {'end':at}
        data = lens.query(self.db,self.root,dict(symbol=PAIR,at=str(END)),NOW,timeline=hook)
        self.assertEqual(data['timeline'],{'end':END})
        self.assertFalse(self.db.in_transaction)
