import json
import tempfile
import unittest
from pathlib import Path

import alerts
import lens
import market_timeline as timeline
import storage


PAIR, OTHER = 'ETHUSDT', 'BTCUSDT'
DAY, MINUTE, STEP = storage.DAY, storage.MINUTE, storage.WIDTH['5m']
END = 20_000*DAY
AT = END+30_000  # Events and settlements can be newer than the last closed bucket.


def candle(end, price=100, buyer=7):
    return [end-STEP,price,price+1,price-1,price,10,end-1,10*price,3,buyer,buyer*price,0]


class MarketTimelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = storage.database(self.root/'market.sqlite3',initialize=True)
        self.addCleanup(self.db.close)

    def query(self):
        self.db.commit()
        self.db.execute('PRAGMA query_only=ON')
        self.db.execute('BEGIN')
        data = lens.query(self.db,self.root,dict(symbol=PAIR,at=str(AT)),AT+DAY,timeline=timeline.build)
        self.assertFalse(self.db.in_transaction)
        json.dumps(data,allow_nan=False)
        return data['timeline']

    def bar(self, frame, end, symbol=PAIR, **options):
        row = candle(end,**options)
        self.db.execute('INSERT INTO candles VALUES(?,?,?,?)',(symbol,frame,row[0],storage.encode(row)))

    def trade(self, uid, stamp, *, sell=False, price=25000, market='futures', symbol=PAIR):
        row = dict(a=uid,T=stamp,p=str(price),q='4',m=sell)
        alerts.trade(self.db,symbol,market,row,stamp)

    def force(self, stamp, side='SELL'):
        row = dict(o=dict(s=PAIR,S=side,T=stamp,ap='50',z='10'))
        alerts.liquidation(self.db,PAIR,row,stamp)

    def minute(self, t, buy, sell, conflicts=0, market='futures'):
        self.db.execute('INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,?,?)',
                        (market,PAIR,t,buy,sell,buy,sell,2,conflicts,t+1))

    def test_closed_grid_uses_exact_times_and_keeps_holes(self):
        first = END-DAY+STEP
        for t in (first-STEP,first,END-2*STEP,END,END+STEP):
            self.bar('5m',t,price=999 if t>END else 100)
        self.bar('5m',END-STEP,symbol=OTHER)
        self.bar('spot_5m',END,price=80,buyer=2)
        self.bar('spot_5m',END-3*STEP,price=90)
        for t, oi in ((END-2*STEP,90),(END,120),(END+STEP,999)):
            storage.sample(self.db,PAIR,'openInterestHist',t,dict(sumOpenInterest=str(oi),sumOpenInterestValue=oi*100))
        for key, value in (('global','1.25'),('account','0'),('position','2')):
            name = timeline.RATIOS[key]
            storage.sample(self.db,PAIR,name,END,dict(timestamp=END,longShortRatio=value))
            storage.sample(self.db,PAIR,name,END+STEP,dict(longShortRatio='999'))
            storage.sample(self.db,PAIR,name,END-STEP,dict(timestamp=END,longShortRatio='17'))
            storage.sample(self.db,PAIR,name,END-2*STEP,dict(symbol=OTHER,longShortRatio='5'))
        points = self.query()['points']
        self.assertEqual([p['t'] for p in points],list(range(first,END+1,STEP)))
        self.assertEqual(points[0]['close'],100)
        self.assertEqual(points[1],{'t':first+STEP})
        self.assertEqual(points[-2],{'t':END-STEP})
        self.assertEqual(points[-3]['oi'],90)
        self.assertNotIn('global',points[-3])
        self.assertNotIn('basis',points[-3])
        self.assertNotIn('basis',points[-4])
        self.assertEqual(points[-4]['spot'],90)
        last = points[-1]
        self.assertEqual((last['close'],last['buy'],last['sell'],last['net'],last['buyPct']),(100,700,300,400,70))
        self.assertEqual((last['spot'],last['spotNet'],last['basis']),(80,-480,25))
        self.assertEqual((last['oi'],last['notional']),(120,12000))
        self.assertEqual([last[k] for k in ('global','account','position')],[1.25,0,2])

    def test_offline_historical_cursor_ignores_newer_quotes_and_ambiguous_bars(self):
        data = {'time':{'serverTime':END+STEP}, PAIR+'_24h':{'lastPrice':'9999'},
                PAIR+'_5m':[candle(END-STEP),candle(END-STEP,105),candle(END,buyer=11),candle(END+STEP,999)],
                'spotInfo':{'symbol':PAIR},'spot5m':[candle(END,80)],
                'openInterestHist':[dict(timestamp=END+STEP,sumOpenInterest=999)],
                timeline.RATIOS['position']:[dict(timestamp=END,longShortRatio='1.5'),
                                            dict(timestamp=END+STEP,longShortRatio='9')],
                timeline.RATIOS['global']:[dict(timestamp=END,longShortRatio=v) for v in ('1','2','3')],
                'fundingRate':[dict(fundingTime=AT,fundingRate='-.0001'),dict(fundingTime=AT+1,fundingRate='.01')]}
        storage.atomic_json(self.root/'klines'/PAIR/'testZ.json',data)
        result = lens.query(None,self.root,dict(symbol=PAIR,at=str(AT)),AT+DAY,timeline=timeline.build)['timeline']
        self.assertEqual(result['points'][-2],{'t':END-STEP})
        last = result['points'][-1]
        self.assertEqual((last['close'],last['basis'],last['position']),(100,25,1.5))
        self.assertNotIn('global',last)
        self.assertNotIn('oi',last)
        self.assertNotIn('net',last)  # Invalid taker volume must not discard valid OHLC.
        self.assertEqual(result['events'],[])
        self.assertEqual(result['rates'],[dict(t=AT,rate=-.01)])

    def test_warehouse_wins_per_metric_and_only_terminal_depth_is_used(self):
        opened = END-STEP
        self.minute(opened,100000,0)
        self.minute(opened+MINUTE,0,120000)
        self.minute(opened,999999,0,market='spot')
        self.minute(END,999999,0)
        self.trade(1,opened)
        self.force(opened)
        self.db.execute('INSERT INTO warehouse_force VALUES(?,?,?,?,?,?)',(PAIR,opened,opened+1,500,360,2))
        for t in (opened-STEP,END-MINUTE):
            self.db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (PAIR,t,t+59001,t+59000,120,80,75,50,.625,1.5))
        self.minute(opened-STEP,0,0)
        self.trade(2,opened-STEP)
        self.force(opened-STEP,'BUY')
        prev,last = self.query()['points'][-2:]
        self.assertEqual((last['largeSource'],last['largeBuys'],last['largeSells'],last['tradeMinutes']),
                         ('warehouse',100000,120000,2))
        self.assertEqual((last['forceSource'],last['longUsd'],last['shortUsd'],last['snapshots']),('warehouse',500,360,2))
        self.assertEqual([last[k] for k in ('bids','asks','bidWall','askWall','imbalance','spreadBps')],
                         [120,80,75,50,20,1.5])
        self.assertNotIn('bids',prev)
        self.assertEqual((prev['largeSource'],prev['largeBuys'],prev['largeSells']),('warehouse',0,0))
        self.assertEqual((prev['forceSource'],prev['shortUsd']),('sample',500))

    def test_conflicted_minutes_block_trade_fallback_but_leave_force_observations(self):
        self.minute(END-STEP,150000,0,conflicts=1)
        self.trade(1,END-1)
        self.force(END-1)
        point = self.query()['points'][-1]
        self.assertEqual(point['conflicts'],1)
        for key in ('largeSource','largeBuys','largeSells'):
            self.assertNotIn(key,point)
        self.assertEqual((point['forceSource'],point['longUsd']),('sample',500))

    def test_cached_prints_are_deduplicated_and_scoped_to_symbol_market_and_closed_grid(self):
        for _ in range(2):
            self.trade(1,END-STEP)
            self.force(END-1)
        self.trade(2,END-1,sell=True,price=30000)
        self.trade(3,END-1,market='spot')
        self.trade(4,END-1,symbol=OTHER)
        self.trade(5,END)
        self.trade(6,END-3*STEP,price=24999.999999999996)
        self.force(END,'BUY')
        self.force(END-DAY-1)
        points = self.query()['points']
        self.assertEqual(points[0],{'t':END-DAY+STEP})
        self.assertAlmostEqual(points[-3]['largeBuys'],100000)
        self.assertEqual(points[-2],{'t':END-STEP})
        last = points[-1]
        self.assertEqual((last['largeSource'],last['largeBuys'],last['largeSells']),('sample',100000,120000))
        self.assertEqual((last['forceSource'],last['longUsd'],last['shortUsd'],last['snapshots']),('sample',500,0,1))

    def test_event_cursor_filters_both_times_limits_details_and_keeps_settled_percent_units(self):
        def event(t, detail, observed=None, symbol=PAIR):
            self.db.execute('INSERT INTO alert_events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)',
                            (1,symbol,'trade','futures',100000,100000,t,observed or t,detail,None,'web'))
        for i in range(8):
            event(AT-i,str(i))
        event(AT,'X'*200)
        event(AT,'late observation',AT+1)
        event(AT+1,'late alert',AT)
        event(AT,'other pair',symbol=OTHER)
        for t, value in ((AT-30*DAY,'.001'),(AT-30*DAY+1,'.0001'),(AT,0),(AT+1,'.01')):
            storage.sample(self.db,PAIR,'fundingRate',t,dict(fundingRate=value,fundingTime=t))
        storage.put(self.db,PAIR,'mark',AT,dict(lastFundingRate='0.1'))
        result = self.query()
        self.assertEqual([r['detail'] for r in result['events']],['X'*180,'0','1','2','3','4'])
        self.assertEqual(result['rates'],[dict(t=AT-30*DAY+1,rate=.01),dict(t=AT,rate=0)])
