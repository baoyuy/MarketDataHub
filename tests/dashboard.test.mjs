import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { promisify } from 'node:util';
import test from 'node:test';
import { chromium, request } from 'playwright-core';

const execFileAsync = promisify(execFile);
const username = 'DemoUser42', password = ' local-test-only-password ', code = 'a'.repeat(32);

async function seed(directory, symbol, value) {
  const folder = join(directory, 'klines', symbol);
  await mkdir(folder, { recursive: true });
  const now = Date.UTC(2025, 0, 2);
  const snapshot = {
    time: { serverTime: now },
    [`${symbol}_24h`]: { lastPrice: value, priceChangePercent: -2 },
    depth: { bids: [[value - 1, 2]], asks: [[value + 1, 3]] }
  };
  for (const [frame, minutes] of Object.entries({ '5m': 5, '15m': 15, '1h': 60, '4h': 240, '1d': 1440 })) {
    const width = minutes * 60000;
    snapshot[`${symbol}_${frame}`] = Array.from({ length: 120 }, (_, index) => {
      const end = now - (119 - index) * width;
      return [end - width, value, value + 3, value - 1, value + index % 3, 100 + index, end - 1];
    });
  }
  await writeFile(join(folder, '20250102T000000Z.json'), JSON.stringify(snapshot));
}

async function service(context, { initial = false } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'mdh-dashboard-'));
  const directory = join(root, 'data');
  const env = { ...process.env, MDH_REVISION: '', MDH_ADMIN_DIR: join(root, 'admin'), MDH_ADMIN_USER: username, MDH_ADMIN_HOST: '' };
  let server;
  context.after(async () => {
    if (server && server.exitCode == null) {
      const exited = once(server, 'exit');
      server.kill();
      await exited;
    }
    await rm(root, { recursive: true, force: true });
  });
  await mkdir(directory);
  const setup = execFileAsync('python3', ['-B', 'admin.py', initial ? 'init' : 'set-password'], { env });
  setup.child.stdin.end(initial ? code : password);
  await setup;
  server = spawn('python3', ['-Bu', 'web.py', '--data', directory, '--host', '127.0.0.1', '--port', '0'], {
    stdio: ['ignore', 'pipe', 'inherit'], env
  });
  const lines = createInterface({ input: server.stdout });
  const [startup] = await Promise.race([once(lines, 'line'), once(server, 'exit').then(() => { throw new Error('Web server failed to start'); })]);
  const url = startup.match(/http:\/\/127\.0\.0\.1:\d+/)[0];
  const api = await request.newContext({ baseURL: url, extraHTTPHeaders: { Origin: url } });
  context.after(() => api.dispose());
  if (!initial) {
    assert.equal((await api.post('/login', { data: { username, password } })).status(), 200);
    assert.equal((await api.get('/api/session')).status(), 204);
  }
  return { api, url, directory };
}

async function dashboard(context, options) {
  const { api, url, directory } = await service(context, options);
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, storageState: await api.storageState() });
  page.setDefaultTimeout(4500);
  return { page, url, directory };
}

async function seedResearch(directory) {
  // Exercise the actual SQLite tables, event ingestion and immutable prediction format.
  await execFileAsync('python3', ['-B', '-c', `
import sys
from pathlib import Path
sys.path.insert(0, 'tests')
import collector, storage, analyze, forecast
from evaluation import classify
from test_futures_analysis import sample, SYMBOL, NOW, STEP

root = Path(sys.argv[1])
db = storage.database(root/'market.sqlite3', initialize=True)
now = storage.now_ms()
end = now//STEP*STEP
with db:
    storage.add_watch(db, SYMBOL, now)
    storage.put(db, '', 'collector', now, dict(failed=[]))
    storage.put(db, SYMBOL, 'ticker', now, dict(lastPrice='105', priceChangePercent='2.1'))
    storage.put(db, SYMBOL, 'mark', now, dict(markPrice='104', indexPrice='100',
                lastFundingRate='0.0002', nextFundingTime=now+3600000))
    storage.put(db, SYMBOL, 'openInterest', now, dict(openInterest='1234.5'))
    storage.sample(db, SYMBOL, 'fundingRate', end, dict(fundingRate='-0.0001'))
    for i in range(24):
        t = end-i*STEP
        storage.sample(db, SYMBOL, 'openInterestHist', t,
                       dict(sumOpenInterest=1200-i, sumOpenInterestValue=(1200-i)*100))
        for key, ratio in zip(storage.public.RATIOS, [1.2, 1.5, .9]):
            storage.sample(db, SYMBOL, key, t, dict(longShortRatio=ratio))
        for frame, close in [('5m', 105), ('spot_5m', 100)]:
            bar = [t-STEP, 100, 110, 90, close, 10, t-1, 1000, 20, 7, 700, 0]
            storage.save_bars(db, SYMBOL, frame, [bar], now)
    for t in (now-90000, now-45000, now-100):
        book = dict(E=t, s=SYMBOL, u=t, b=[[100-i, 2] for i in range(20)], a=[[101+i, 1] for i in range(20)])
        collector.stream_event(db, dict(symbol=SYMBOL, kind='depth20', data=book), t)
    for side, t in [('SELL', now-STEP), ('BUY', now-1000)]:
        row = dict(E=t, o=dict(S=side, s=SYMBOL, ap='101', z='2', q='10', T=t))
        collector.stream_event(db, dict(symbol=SYMBOL, kind='forceOrder', data=row), t)
db.close()
folder = root/'klines'/SYMBOL
report = analyze.summarize(sample(), SYMBOL, NOW)
for i in (1, 2):
    t = end-i*storage.DAY
    record = forecast.forecast(report, t)
    storage.atomic_json(folder/'predictions'/f'{t:015d}.json', record)
    for unit in ('1h', '4h'):
        item = record['horizons'][unit]
        correct = i == 1 or unit == '4h'
        candidates = (item['upper']+1, item['lower']-1, record['price'])
        result = next(r for p in candidates if (r := classify(item, p))['correct'] == correct)
        storage.atomic_json(folder/'reports'/f'{t:015d}.{unit}.json',
                            dict(symbol=SYMBOL, snapshotMs=t, unit=unit, result=result))
`, directory]);
}

test('research API: administrator-only, strict queries and real market/ledger data', { timeout: 15000 }, async (context) => {
  const { api, url, directory } = await service(context);
  const guest = await request.newContext({ baseURL: url });
  context.after(() => guest.dispose());
  const path = '/api/research?symbol=CLOUSDT&view=';
  const review = '/api/review?symbol=CLOUSDT&unit=';
  for (const route of [path+'flow', review+'1h']) assert.equal((await guest.get(route)).status(), 401);
  for (const route of [path+'unknown', path+'depth&hours=48', path+'flow&view=ratios', path+'basis&extra=1',
    '/api/research?view=depth', '/api/research?symbol=BTC&view=depth', review+'1d', review+'1h&unit=15m']) {
    assert.equal((await api.get(route)).status(), 400, route);
  }
  assert.deepEqual((await (await api.get(path+'flow')).json()).points, []);
  await seedResearch(directory);
  const read = async (route) => {
    const response = await api.get(route);
    assert.equal(response.status(), 200, route);
    return response.json();
  };
  const oi = await read(path+'derivatives&hours=24');
  assert.equal(oi.points.length, 24);
  assert.equal(oi.points.at(-1).change, 1);
  assert.equal(oi.funding[0].ratePct, -.01);
  assert.equal((await read(path+'ratios')).points.at(-1).account, 1.5);
  const flow = await read(path+'flow&hours=1');
  assert.ok(flow.points.length > 0 && flow.points.length <= 12);
  assert.equal(flow.points.at(-1).cvd, flow.points.length*400);
  assert.equal((await read(path+'basis')).points.at(-1).basisPct, 5);
  const depth = await read(path+'depth');
  assert.equal(depth.heat.length, 3);
  assert.equal(depth.bids.length, 20);
  const events = await read(path+'liquidations');
  assert.deepEqual(events.events.map((e) => [e.side, e.value]), [['short', 202], ['long', 202]]);
  assert.equal((await read(review+'1h')).errors.length, 1);
  assert.equal((await read(review+'4h')).points.at(-1).accuracy, 100);
});

test('terminal API: login, strict clock, compressed analytical grid and no future tape', {timeout:20000}, async context => {
  const {api,url,directory} = await service(context);
  const guest = await request.newContext({baseURL:url});
  context.after(() => guest.dispose());
  await seedResearch(directory);
  for (const endpoint of ['lens','tape']) {
    const route = `/api/${endpoint}?symbol=CLOUSDT`;
    assert.equal((await guest.get(route)).status(),401);
    for (const suffix of ['&at=','&at=9999999999999','&unknown=x','&symbol=BTCUSDT','&at=1&at=2']) {
      assert.equal((await api.get(route+suffix)).status(),400,route+suffix);
    }
  }
  const response = await api.get('/api/lens?symbol=CLOUSDT',{headers:{'Accept-Encoding':'gzip'}});
  assert.equal(response.status(),200);
  assert.equal(response.headers()['content-encoding'],'gzip');
  const data = await response.json();
  assert.equal(data.timeline.points.length,288);
  const end = data.funding.end;
  const at = end-300000;
  const historical = await (await api.get(`/api/lens?symbol=CLOUSDT&at=${at}`)).json();
  assert.equal(historical.historical,true);
  assert.equal(historical.timeline.points.at(-1).t,at);
  assert.equal(historical.timeline.points.at(-1).net,400);
  assert.equal(historical.oi.value,1199);
  assert.equal(historical.funding.paidPct,null);
  assert.deepEqual(historical.timeline.rates,[]);
  const tape = await (await api.get(`/api/tape?symbol=CLOUSDT&at=${at}`)).json();
  assert.equal(tape.depth,null);
  assert.equal(tape.at,at);
  const path = '/api/symbols/CLOUSDT/candles?frame=5m';
  assert.equal((await api.get(`${path}&at=${at}&at=${at}`)).status(),400);
  assert.equal((await api.get(`${path}&at=${at+1}`)).status(),400);
  const bars = await (await api.get(`${path}&at=${at}`)).json();
  assert.equal(bars.live,null);
  assert.equal(bars.candles.at(-1).closeMs+1,at);
});

test('terminal: all panels follow the cursor, escape, a stale reply, symbol switch and mobile layout',
  {timeout:30000},async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await seed(directory,'BTCUSDT',10000);
    await seed(directory,'ETHUSDT',1500);
    await page.goto(url);
    await page.locator('#terminal-analysis[data-ready]').waitFor();
    assert.equal(await page.locator('#metric-grid .metric-card').count(),9);
    assert.equal(await page.locator('#indicator-table tbody tr').count(),5);
    const plot = page.locator('#chart');
    await plot.hover({position:{x:220,y:120}});
    await page.locator('#market[data-cursor=hover]').waitFor();
    await page.locator('#past-quotes').waitFor();
    await page.locator('#terminal-analysis[data-ready]').waitFor();
    const at = await page.locator('#terminal-analysis').getAttribute('data-ready');
    assert.ok(Number(at)<Date.UTC(2025,0,2));
    await page.mouse.down(); await page.mouse.up();
    await page.locator('#market[data-cursor=pinned]').waitFor();
    await page.mouse.move(5,5);
    assert.ok(await page.locator('.forecast-panel').isHidden());
    assert.ok(await page.locator('#latest-quotes').isHidden());
    assert.equal(await page.locator('#book .level').count(),0);
    await page.locator('[data-side=bids]').click();
    assert.equal(await page.locator('#book .level').count(),0);
    await page.locator('[data-span="24"]').click();
    assert.equal(await page.locator('#terminal-analysis').getAttribute('data-ready'),at);
    await plot.press('ArrowLeft');
    await page.locator(`#terminal-analysis[data-ready="${Number(at)-900000}"]`).waitFor();
    await page.keyboard.press('Escape');
    await page.locator('#latest-quotes').waitFor();
    assert.equal(await page.locator('#price').textContent(),'10,000.00');
    assert.equal(await page.locator('#book .level').count(),1);
    let unblock;
    const gate = new Promise(resolve => {unblock = resolve;});
    const late = page.waitForRequest(r => r.url().includes('/api/lens?symbol=BTCUSDT&at='));
    await page.route('**/api/lens?symbol=BTCUSDT&at=*',async route => {
      const prior = await route.fetch();
      await gate;
      await route.fulfill({response:prior}).catch(() => {});
    });
    await plot.press('ArrowLeft');
    await late;
    await page.locator('#symbols [data-symbol="ETHUSDT"]').click();
    await page.locator('#analysis-pair').getByText('ETHUSDT').waitFor();
    unblock();
    await page.locator('#terminal-analysis[data-ready]').waitFor();
    assert.equal(await page.locator('#price').textContent(),'1,500.00');
    assert.equal(await page.locator('#market').getAttribute('data-cursor'),'latest');
    for (const width of [1440,1280,1121,1024,768,390,320]) {
      await page.setViewportSize({width,height:840});
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),`${width} overflow`);
    }
    await page.locator('#desk-compare').click();
    await page.locator('#workstation[data-ready=compare]').waitFor();
    assert.deepEqual(errors,[]);
  });

test('terminal: real database, aligned analytical rulers, historical deep link, failed refresh and resume',
  {timeout:30000},async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await seedResearch(directory);
    await page.goto(url);
    await page.locator('#terminal-analysis[data-ready]').waitFor();
    assert.equal(await page.locator('#index-price').textContent(),'100.00');
    assert.match(await page.locator('#due').textContent(),/^\d\d:\d\d:\d\d$/);
    await page.locator('[data-span="1"]').click();
    await page.locator('#metric-grid .metric-plot').first().hover();
    assert.equal(await page.locator('#metric-grid .metric-ruler:visible').count(),9);
    assert.match(await page.locator('#metric-grid .metric-legend').first().textContent(),/\+400/);
    const stamp = await page.evaluate(async () => (await (await fetch('/api/lens?symbol=CLOUSDT')).json()).funding.end);
    const date = t => new Date(t).toISOString().slice(0,10);
    await page.locator('nav a[href="#history"]').click();
    await page.locator('#history-frame').selectOption('5m');
    await page.locator('#history-start').fill(date(stamp-86400000));
    await page.locator('#history-end').fill(date(stamp));
    await page.locator('#history-query').click();
    await page.locator('#history-position').getByText('24 / 24').waitFor();
    await page.locator('#history-slider').fill('12');
    await page.locator('#history-terminal').click();
    const at = stamp-3600000;
    await page.locator(`#terminal-analysis[data-ready="${at}"]`).waitFor();
    assert.equal(await page.locator('#market').getAttribute('data-cursor'),'pinned');
    assert.equal(await page.locator('#candle-status').textContent(),'历史回放');
    assert.ok(await page.locator('#latest-quotes').isHidden());
    assert.equal(await page.locator('#metric-grid .metric-legend b').nth(2).textContent(),'1.19K');
    await page.locator('#desk-resume').click();
    await page.locator('#market[data-cursor=latest]').waitFor();
    await page.locator('#terminal-analysis[data-ready]').waitFor();
    await page.locator('#chart').press('ArrowLeft');
    await page.locator('#market[data-cursor=pinned]').waitFor();
    await page.route('**/api/overview',route => route.fulfill({status:503,json:{error:'offline'}}));
    await page.locator('#refresh').click();
    await page.locator('#error').getByText(/数据未更新/).waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#mode').textContent(),'刷新失败');
    assert.ok(await page.locator('#error').isVisible());
    assert.deepEqual(errors,[]);
  });

test('research desk: six live views, time windows, narrow layout and forecast review', { timeout: 30000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await seedResearch(directory);
  await page.goto(`${url}/#derivatives`);
  const desk = page.locator('#research-body');
  const firstTime = desk.locator('.axis-x').first().locator('span').first();
  await desk.locator('.study-plot svg').first().waitFor();
  const start = await firstTime.textContent();
  await page.locator('#hours [data-hours="1"]').click();
  await desk.getByText(/近 1 小时/).waitFor();
  assert.notEqual(await firstTime.textContent(), start);
  const cursor = desk.locator('.study-labels time').first();
  const latest = await cursor.textContent();
  await desk.locator('.study-grid').first().press('ArrowLeft');
  assert.notEqual(await cursor.textContent(), latest);
  await page.setViewportSize({ width: 320, height: 800 });
  const fits = async (view) => assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${view} overflow`);
  for (const [view, value] of [['derivatives', '1,234.50'], ['ratios', '1.2000'], ['flow', '700.00'],
    ['liquidations', '404.00'], ['depth', '1,910.00'], ['basis', '105.00']]) {
    const tab = page.locator(`.studies a[href="#${view}"]`);
    if (view !== 'derivatives') await tab.click();
    await page.locator(`.studies a[href="#${view}"][aria-current="page"]`).waitFor();
    await desk.locator('.study-plot svg').first().waitFor();
    assert.equal(await desk.locator('.desk-metrics strong').first().textContent(), value, view);
    if (view === 'depth') {
      await desk.locator('#heat-chart').waitFor();
      assert.ok(await desk.locator('#heat-chart rect').count() > 1);
      assert.equal(await desk.locator('tbody tr').count(), 20);
    }
    if (view === 'liquidations') assert.equal(await desk.locator('tbody tr').count(), 2);
    await fits(view);
  }
  await page.locator('nav a[href="#forecasts"]').click();
  await page.locator('#review .study-table tbody tr').first().waitFor();
  assert.equal(await page.locator('#review-unit').inputValue(), '1h');
  assert.equal(await page.locator('#review .study-table').last().locator('tbody tr').count(), 1);
  await page.locator('#review [data-period="weekly"]').click();
  await page.locator('#review').getByText('核验周报').waitFor();
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().includes('/api/review?') && new URL(r.url()).searchParams.get('unit') === '4h'),
    page.locator('#review-unit').selectOption('4h')
  ]);
  assert.equal((await response.json()).points.at(-1).accuracy, 100);
  await page.locator('#refresh:not(:disabled)').waitFor();
  assert.equal(await page.locator('#review-unit').inputValue(), '4h');
  assert.equal(await page.locator('#review .study-table').last().locator('tbody tr').count(), 0);
  await fits('review');
  assert.deepEqual(errors, []);
});

test('dashboard: empty start, historical quotes, chart controls, navigation and small screens', { timeout: 30000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  await page.goto(url);
  await page.getByText('等待首批行情').waitFor();
  await seed(directory, 'BTCUSDT', 10000);
  await seed(directory, 'ETHUSDT', 1500);
  await page.locator('#refresh').click();
  await page.locator('#chart canvas').first().waitFor();
  assert.equal(await page.locator('#mode').textContent(), '历史快照');
  assert.equal(await page.locator('#candle-status').getAttribute('data-state'), 'history');
  assert.ok(await page.locator('#countdown').isHidden());
  assert.equal(await page.locator('.performance button').count(), 5);
  assert.equal(await page.locator('.level').count(), 2);
  await page.getByRole('button', { name: '只看买盘' }).click();
  assert.equal(await page.locator('.level').count(), 1);
  await page.getByRole('button', { name: '切换移动平均线' }).click();
  assert.ok(await page.locator('#ma-values').isHidden());
  await page.getByRole('button', { name: '面积图' }).click();
  await page.getByRole('button', { name: '展开图表' }).click();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#expand').getAttribute('aria-pressed'), 'false');
  await page.locator('[data-frame="1h"]').click();
  await page.locator('#ohlc time').getByText('01-02 07:00').waitFor();
  await page.locator('#choose').click();
  await page.locator('#query').fill('eth');
  await page.locator('#matches button').click();
  await page.locator('#pair').getByText('ETH/USDT').waitFor();
  await page.locator('#chart-note').waitFor({ state: 'hidden' });
  assert.equal(await page.locator('#price').textContent(), '1,500.00');
  await page.locator('#theme').click();
  assert.ok(await page.locator('html.light').count());
  await page.locator('nav a[href="#forecasts"]').click();
  await page.locator('#scores-note').waitFor();
  assert.match(await page.locator('#scores').innerText(), /暂无样本/);
  await page.locator('nav a[href="#system"]').click();
  await page.locator('#coverage tr').first().waitFor();
  assert.equal(await page.locator('#coverage tr').count(), 2);
  await page.locator('nav a[href="#market"]').click();
  await page.locator('#chart canvas').first().waitFor();
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 830 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}px overflow`);
    const toolbar = await page.locator('.toolbar').boundingBox();
    const expand = await page.locator('#expand').boundingBox();
    assert.ok(expand.x + expand.width <= toolbar.x + toolbar.width + 1, `${width}px controls clipped`);
  }
  assert.deepEqual(errors, []);
});

test('live candles: tick size, wick-only revisions, rollover, expiry and stream switching', { timeout: 20000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await seed(directory, 'BTCUSDT', 100);
  const start = Date.UTC(2026, 11, 14);
  const width = 15 * 60000;
  const bar = (openMs, span = width) => ({ openMs, closeMs: openMs + span - 1, open: 100, high: 102, low: 97, close: 100, volume: 50 });
  const candles = Array.from({ length: 120 }, (_, i) => bar(start - (120 - i) * width));
  const live = { ...bar(start), updated: start + 1000, close: 101.4 };
  const initial = { symbol: 'BTCUSDT', frame: '15m', source: 'database', candles, live, tickSize: '0.10', serverTime: live.updated };
  await page.route('**/api/symbols/BTCUSDT/candles?*', (route) => {
    const frame = new URL(route.request().url()).searchParams.get('frame');
    const weekly = { ...initial, frame, candles: [], live: { ...live, closeMs: start + 7 * 86400000 - 1 } };
    return route.fulfill({ json: frame === '1w' ? weekly : initial });
  });
  await page.addInitScript(() => {
    window.streams = [];
    window.EventSource = class {
      constructor(url) { this.url = url; window.streams.push(this); }
      close() { this.closed = true; }
    };
  });
  const emit = (data, index = 0) => page.evaluate(([message, i]) => {
    window.streams[i].onmessage({ data: JSON.stringify(message) });
  }, [{ ...initial, candles: candles.slice(-2), ...data }, index]);
  const text = (id) => page.locator(`#${id}`).textContent();
  await page.goto(url);
  await page.locator('#candle-status[data-state="live"]').waitFor();
  assert.equal(await page.locator('[data-frame]').count(), 11);
  assert.equal(await text('price'), '101.4');
  assert.match(await text('ma-values'), /MA7 100\.2/);
  assert.match(await text('countdown'), /^00:14:\d\d$/);
  assert.equal(await page.evaluate(() => window.streams[0].url), '/api/symbols/BTCUSDT/candles/stream?frame=15m');
  const revised = { ...live, high: 104.3, low: 96.6, volume: 234.5, updated: start + 2000 };
  await emit({ serverTime: revised.updated, live: revised });
  assert.match(await text('ohlc'), /高104\.3低96\.6收101\.4/);
  assert.match(await text('volume'), /234\.5/);
  const correction = [{ ...candles.at(-2), close: 101.4 }, candles.at(-1)];
  await emit({ serverTime: start + 3000, live: revised, candles: correction });
  assert.match(await text('ma-values'), /MA7 100\.4/);
  const next = { ...bar(start + width), updated: start + width + 10, close: 98.3 };
  const completed = { ...revised, close: 100.7 };
  await emit({ serverTime: next.updated, live: next, candles: [candles.at(-1), completed] });
  await emit({ serverTime: revised.updated, live: revised }); // older response cannot rewind the chart
  assert.equal(await text('price'), '98.3');
  assert.match(await text('ohlc'), /12-14 08:15/);
  await emit({ serverTime: next.updated + 16000, live: next });
  assert.ok(await page.locator('#countdown').isHidden());
  assert.match(await text('ohlc'), /12-14 08:00.*收100\.7/);
  await page.locator('[data-frame="1w"]').click();
  await page.locator('#candle-status[data-state="live"]').waitFor();
  assert.match(await text('countdown'), /6天 23:59:/);
  await emit({ serverTime: next.updated + 18000, live: next });
  assert.equal(await text('price'), '101.4');
  assert.ok(await page.evaluate(() => window.streams[0].closed && window.streams[1].url.endsWith('frame=1w')));
  await page.evaluate(() => window.streams[1].onerror());
  await page.locator('#candle-status[data-state="delayed"]').waitFor();
  await page.waitForFunction(() => window.streams.length === 3, null, { timeout: 6000 });
  await page.locator('nav a[href="#system"]').click();
  await page.waitForFunction(() => window.streams.every((s) => s.closed));
  assert.deepEqual(errors, []);
});

test('studies: overlays, interactive oscillator pane and mobile chart controls', { timeout: 25000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await seed(directory, 'BTCUSDT', 10000);
  await page.goto(url);
  await page.locator('#chart canvas').first().waitFor();
  const toggle = (name) => page.locator(`[data-study="${name}"]`).click();
  const readings = page.locator('#study-values');
  assert.match(await readings.textContent(), /MA5 217MA10 214\.5/);
  await toggle('ema');
  await toggle('boll');
  assert.match(await page.locator('#overlay-values').textContent(), /EMA9 10,.*EMA21 10,.*上轨 .*BOLL20 .*下轨 /);
  await toggle('macd');
  assert.match(await readings.textContent(), /MACD [-\d].*DIF [-\d].*DEA [-\d]/);
  const latest = await page.locator('#ohlc time').textContent();
  const chart = await page.locator('#chart').boundingBox();
  await page.mouse.move(chart.x + chart.width / 2, chart.y + chart.height * .82);
  await page.waitForFunction((stamp) => document.querySelector('#ohlc time').textContent !== stamp, latest);
  await toggle('rsi');
  assert.match(await readings.textContent(), /RSI14 \d/);
  await toggle('atr');
  assert.match(await readings.textContent(), /ATR14 4/);
  await page.locator('#theme').click();
  assert.equal(await page.locator('[data-study="atr"]').getAttribute('aria-pressed'), 'true');
  await page.setViewportSize({ width: 320, height: 690 });
  await page.locator('#expand').click();
  await toggle('volume');
  await page.locator('#volume').waitFor();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  for (const selector of ['.study-bar', '#overlay-values', '.study-readings']) {
    assert.ok(await page.locator(selector).evaluate((el) => el.scrollWidth <= el.clientWidth + 1), `${selector} overflow`);
  }
  assert.ok((await page.locator('#chart').boundingBox()).height > 120);
  assert.deepEqual(errors, []);
});

test('radar and quality: signed rankings, aligned movers, follow, filtering and coverage on small screens',
  { timeout: 25000 }, async (context) => {
    const { page, url, directory } = await dashboard(context);
    const errors = [], watchlist = [{symbol: 'BTCUSDT'}];
    page.on('pageerror', (error) => errors.push(error.message));
    await seed(directory, 'BTCUSDT', 10000);
    const now = Date.now();
    const quality = [
      {symbol: 'BTCUSDT', feeds: [
        {name: '盘口', state: 'fallback', age: 120, time: now - 120000, channel: 'futures:book',
          wsState: 'down', downSince: now-115000, restTime: now-2000, restReceived: now-1000,
          archiveAt: now-118000, archiveThrough: now-120000, repair:'none'},
        {name: '1m 收盘', state: 'gap', age: 2, have: 59, expected: 60, time: now - 2000},
        {name: '强平快照', state: 'event', age: null, time: null}
      ]},
      {symbol: 'ETHUSDT', feeds: [{name: '现货成交', state: 'event', age: 51, time: now - 51000}]}
    ];
    await page.route('**/api/overview*', async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), watchlist: {symbols: watchlist}, quality } });
    });
    await page.route('**/api/watchlist', (route) => {
      watchlist.push(route.request().postDataJSON());
      return route.fulfill({ status: 201, json: {symbols: watchlist} });
    });
    const rows = [
      {symbol: 'BTCUSDT', last: 10000, change: 1, volume: 300, m5: 1, h1: null},
      {symbol: 'ETHUSDT', last: 1000, change: -4, volume: 200, m5: -3, h1: 4},
      {symbol: 'SOLUSDT', last: 100, change: 0, volume: 100, m5: null, h1: null}
    ].map((item) => ({ ...item, updated: now, trend: [1, 2, null, 3, 4] }));
    await page.route('**/api/radar', (route) => route.fulfill({json: {
      rows, now, updated: now, delayed: false, announcements: [{t: now, title: '<i>公告</i>'}]
    }}));
    await page.goto(`${url}/#radar`);
    await page.locator('#radar-rows tr').first().waitFor();
    assert.equal(await page.locator('#radar-pct').textContent(), '33.3%');
    assert.match(await page.locator('#radar-news').textContent(), /<i>公告<\/i>/);
    assert.equal(await page.locator('#radar-news i').count(), 0);
    const symbols = () => page.locator('#radar-rows td:first-child').evaluateAll((cells) => cells.map((td) => td.firstChild.title));
    assert.deepEqual(await symbols(), ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']);
    await page.locator('[data-rank="gainers"]').click();
    assert.deepEqual(await symbols(), ['BTCUSDT']);
    await page.locator('[data-rank="losers"]').click();
    assert.deepEqual(await symbols(), ['ETHUSDT']);
    await page.locator('[data-rank="h1"]').click();
    assert.deepEqual(await symbols(), ['ETHUSDT']);
    await page.locator('[data-rank="m5"]').click();
    assert.deepEqual(await symbols(), ['ETHUSDT', 'BTCUSDT']);
    await page.locator('#radar-search').fill('eth');
    await page.locator('[data-follow="ETHUSDT"]').click();
    await page.locator('#radar-message').getByText(/已永久关注 ETHUSDT/).waitFor();
    assert.deepEqual(watchlist[1], {symbol: 'ETHUSDT'});
    await page.locator('#refresh').click();
    await page.locator('#refresh:enabled').waitFor();
    assert.deepEqual(await symbols(), ['ETHUSDT']);
    await page.setViewportSize({ width: 320, height: 700 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.locator('#radar-search').fill('');
    assert.ok(await page.locator('#radar .table-wrap').evaluate((el) => el.scrollWidth <= el.clientWidth));
    await page.locator('[data-open-market="BTCUSDT"]').click();
    await page.locator('#chart canvas').first().waitFor();
    await page.locator('nav a[href="#system"]').click();
    await page.locator('[data-quality="problem"]').click();
    assert.equal(await page.locator('#quality-rows tr').count(), 2);
    assert.match(await page.locator('#quality-rows').textContent(), /盘口REST 兜底中断自.*事件至/);
    assert.match(await page.locator('#quality-rows').textContent(), /1m 收盘有缺口.*59 \/ 60/);
    assert.ok(await page.locator('#quality .table-wrap').evaluate((el) => el.scrollWidth <= el.clientWidth));
    await page.locator('[data-quality="event"]').click();
    assert.match(await page.locator('#quality-rows').textContent(), /强平快照按事件/);
    await page.locator('#quality-symbol').selectOption('ETHUSDT');
    assert.match(await page.locator('#quality-rows').textContent(), /现货成交按事件/);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.deepEqual(errors, []);
  });

test('archive: disk warnings, merge counters, scoped profiles and usage views', { timeout: 20000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  const unit = 1024 ** 3;
  const storage = {
    freeBytes: 2 * unit, totalBytes: 100 * unit, dailyBytes: unit / 2, remainingDays: 4, warning: '数据盘空间不足',
    days: [{ day: '2026-12-20', rows: 40000, parts: 3, bytes: unit }],
    symbols: [{ symbol: 'BTCUSDT', rows: 20000, bytes: unit / 2 }],
    kinds: [{ market: 'spot', kind: 'bookTicker', rows: 40000, bytes: unit }],
    profiledRows: 20000, keyedRows: 15000, duplicateRows: 3
  };
  const compaction = {
    state: 'blocked', error: '原分片校验失败', mergedParts: 1498, verifiedRows: 67000,
    savedBytes: 5 * 1024 ** 2, pendingCleanup: 12, lastMergeMs: Date.UTC(2026, 11, 20)
  };
  const archive = { archivedRows: 40000, sizeBytes: unit, parts: 3, pendingRows: 2, storage, compaction };
  await page.route('**/api/overview?coverage=1', (route) => route.fulfill({ json: {
    mode: 'live', generatedAt: Date.now(), symbols: [], services: { collector: { status: 'healthy' }, verifier: { status: 'healthy' } },
    database: { available: true, sizeMiB: 94 }, archive
  } }));
  await page.goto(`${url}/#system`);
  await page.getByText('数据盘空间不足').waitFor();
  await page.getByText(/原分片校验失败/).waitFor();
  const text = (id) => page.locator(`#${id}`).textContent();
  assert.equal(await text('mode'), '服务需检查');
  assert.equal(await text('merge-state'), '受阻');
  assert.equal(await text('merge-parts'), '1,498');
  assert.equal(await text('merge-rows'), '67,000');
  assert.equal(await text('merge-cleanup'), '12');
  assert.equal(await text('merge-saved'), '5.00 MiB');
  assert.match(await text('merge-note'), /12-20 08:00:00 UTC\+8/);
  assert.equal(await text('disk-free'), '2.00 GiB');
  assert.equal(await text('disk-growth'), '512.00 MiB');
  assert.equal(await text('disk-days'), '4 天');
  assert.equal(await text('profile-rate'), '0.02%');
  assert.match(await text('profile-note'), /3 \/ 15,000/);
  assert.deepEqual(await page.locator('#usage-rows td').allTextContents(), ['2026-12-20', '40,000', '3', '1.00 GiB', '100.00%']);
  await page.getByRole('button', { name: '币种', exact: true }).click();
  assert.deepEqual(await page.locator('#usage-rows td').allTextContents(), ['BTCUSDT', '20,000', '512.00 MiB', '50.00%']);
  assert.match(await text('usage-note'), /分摊/);
  await page.getByRole('button', { name: '类型', exact: true }).click();
  assert.match(await text('usage-rows'), /现货 · bookTicker/);
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 830 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}px storage overflow`);
    assert.ok(await page.locator('#storage .panel-heading').first().evaluate((node) => node.scrollWidth <= node.clientWidth));
  }
  Object.assign(compaction, { state: 'working', error: null, pendingCleanup: 0 });
  Object.assign(storage, { warning: null, keyedRows: 0, duplicateRows: 0, dailyBytes: null, remainingDays: null, kinds: [] });
  await page.locator('#refresh').click();
  await page.getByText('合并中').waitFor();
  assert.equal(await text('mode'), '服务正常');
  assert.equal(await text('profile-rate'), '—');
  assert.equal(await text('disk-days'), '—');
  assert.ok(await page.locator('#storage-alert').isHidden());
  assert.ok(await page.locator('#usage-table').isHidden());
  assert.equal(await page.locator('[data-usage="kinds"]').getAttribute('aria-pressed'), 'true');
  await page.getByRole('button', { name: '日期', exact: true }).click();
  assert.ok(await page.locator('#usage-table').isVisible());
  // The old collector may serve a catalog without storage counters during upgrade.
  delete archive.compaction;
  delete archive.storage;
  archive.parts = 1234;
  await page.locator('#refresh').click();
  await page.locator('#archive-parts').getByText('1,234').waitFor();
  assert.ok(await page.locator('#compaction').isHidden());
  assert.ok(await page.locator('#storage').isHidden());
  assert.equal(await text('archive-size'), '1.00 GiB');
  assert.deepEqual(errors, []);
});

test('integrity: global warning survives navigation and audits stay readable on mobile', async (context) => {
  const {page, url} = await dashboard(context);
  const now = Date.now();
  const integrity = { warnings: ['归档队列积压'], updated: now, backup: {state:'verified', lastSuccess:now},
    series: {missing:1, recent:[{symbol:'BTCUSDT', name:'openInterestHist', start:now, end:now, count:1, attempts:2, state:'pending'}]},
    streams: {recent:[{symbol:'BTCUSDT', channel:'spot:market', start:now, end:null, reason:'连接中断'}]},
    days:[{day:'2026-12-01', generated:now, rows:[{symbol:'BTCUSDT', name:'1m', count:3, holes:2, first:now-300000, last:now}]}],
    intake:[{day:'2026-12-01', by:'kind', name:'spot:depth', rows:12, bytes:1024}] };
  await page.route('**/api/overview*', async route => {
    const response = await route.fetch();
    await route.fulfill({response, json:{...await response.json(), integrity}});
  });
  await page.setViewportSize({width:320,height:800});
  await page.goto(url+'/#radar');
  await page.locator('#ops-notice').click();
  await page.locator('#audit-table').getByText('待回补').waitFor();
  for (const [mode,label] of [['streams','尚未恢复'],['day','1m'],['kind','spot:depth']]) {
    await page.locator(`[data-mode="${mode}"]`).click();
    await page.locator('#audit-table').getByText(label).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
});

test('versions: local and offline checks do not claim current or offer privileged actions', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const data = await (await page.request.get(`${url}/api/version`)).json();
  assert.equal(data.current.version, '本地构建');
  const latest = { version: 'sha-aaaaaaa', revision: 'a'.repeat(40) };
  const queries = [];
  await page.route('**/api/version?*', (route) => {
    const check = new URL(route.request().url()).searchParams.get('check');
    queries.push(check);
    return route.fulfill({ json: check === 'force'
      ? { ...data, status: 'unknown', warning: '暂时无法确认 GitHub 镜像发布状态' }
      : { ...data, status: 'local', latest } });
  });
  await page.setViewportSize({ width: 320, height: 540 });
  await page.goto(url);
  const badge = page.locator('#version-toggle');
  await badge.getByText('本地构建').waitFor();
  assert.deepEqual(queries, []);
  await badge.press('Enter');
  await page.getByText('已发布 sha-aaaaaaa').waitFor();
  await page.getByText('Docker 手动更新').click();
  await page.getByText('MDH_IMAGE=ghcr.io/baoyuy/marketdatahub:sha-aaaaaaa').waitFor();
  const rect = await page.locator('#version-panel').boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 320 && rect.y + rect.height <= 540);
  await page.getByRole('button', { name: '检查更新' }).click();
  await page.getByText('暂时无法确认 GitHub 镜像发布状态').waitFor();
  assert.deepEqual(queries, ['1', 'force']);
  assert.ok(await page.locator('#version-ok').isHidden());
  assert.ok(await page.locator('#version-install').isHidden());
  await page.keyboard.press('Escape');
  assert.equal(await badge.getAttribute('aria-expanded'), 'false');
  assert.ok(await badge.evaluate((node) => node === document.activeElement));
});

test('admin: activate a custom account, log out and sign back in on mobile', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context, { initial: true });
  await page.setViewportSize({ width: 320, height: 640 });
  const submissions = [];
  page.on('request', (request) => {
    if (request.url() === `${url}/login` && request.method() === 'POST') {
      submissions.push({ origin: request.headers().origin, data: request.postDataJSON() });
    }
  });
  await page.route('**/api/version?*', (route) => route.continue({ url: `${url}/api/version` }));
  async function enterUsername() {
    const account = page.getByLabel('账号');
    await page.locator('#username:focus').waitFor();
    assert.ok(await account.isEditable());
    assert.equal(await account.inputValue(), '');
    assert.ok(await account.evaluate((field) => field.validity.valueMissing));
    assert.equal(await account.getAttribute('autocomplete'), 'username');
    await account.fill(username);
  }
  await page.goto(url);
  assert.equal(page.url(), `${url}/login`);
  await enterUsername();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.getByLabel('首次登录码').fill(code);
  await page.getByLabel('设置登录密码').fill(password);
  await page.getByLabel('确认密码').fill('different');
  await page.getByRole('button', { name: '设置密码并登录' }).click();
  await page.getByText('两次输入的密码不一致。').waitFor();
  assert.equal(submissions.length, 0);
  await page.getByLabel('确认密码').fill(password);
  await page.getByLabel('确认密码').press('Enter');
  await page.waitForURL(`${url}/`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 204);
  await page.locator('#version-toggle').click();
  const [logout] = await Promise.all([
    page.waitForResponse(`${url}/logout`),
    page.getByRole('button', { name: '退出登录' }).click()
  ]);
  assert.equal(logout.request().method(), 'POST');
  assert.equal(logout.request().headers().origin, url);
  assert.equal(logout.status(), 200);
  await page.waitForURL(`${url}/login`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 401);
  await enterUsername();
  assert.equal(await page.locator('#password').getAttribute('autocomplete'), 'current-password');
  await page.locator('#password').fill(password);
  await page.locator('#password').press('Enter');
  await page.waitForURL(`${url}/`);
  assert.equal((await page.request.get(`${url}/api/session`)).status(), 204);
  assert.deepEqual(submissions, [
    { origin: url, data: { username, password: code, newPassword: password } },
    { origin: url, data: { username, password } }
  ]);
  assert.ok(!await page.evaluate((values) => values.some((value) =>
    JSON.stringify([localStorage, sessionStorage]).includes(value)), [username, password, code]));
});

test('versions: direct or partially configured servers cannot offer updates or rollbacks', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const current = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'v1.0.1', revision: 'b'.repeat(40) };
  const data = { current, enabled: true, history: [current], latest, status: 'available' };
  await page.route('**/api/version*', (route) => route.fulfill({ json: data }));
  const logout = page.getByRole('button', { name: '退出登录' });
  for (const flags of [{}, { oneClick: true }, { admin: true, oneClick: false }, { admin: true, oneClick: 'true' }]) {
    Object.assign(data, flags);
    await page.goto(url);
    await page.locator('#version-toggle').click();
    await page.getByText('发现新版本 v1.0.1').waitFor();
    assert.ok(await page.locator('#version-install').isHidden());
    assert.ok(await page.locator('#version-history').isHidden());
    assert.equal(await page.locator('#version-list button').count(), 0);
    assert.equal(await logout.isVisible(), flags.admin === true);
    if (!flags.admin) await page.locator('#version-result').getByText(/管理员入口/).waitFor();
  }
});

test('versions: logout stays available without the updater and reports errors before retry', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  await page.route('**/api/version*', (route) => route.fulfill({ status: 503 }));
  await page.route('**/api/session', (route) => route.fulfill({ status: 204 }));
  await page.route('**/login', (route) => route.fulfill({ body: 'login' }));
  let attempts = 0;
  await page.route('**/logout', (route) => {
    const request = route.request();
    assert.equal(request.method(), 'POST');
    assert.equal(request.headers().origin, url);
    assert.equal(request.headers()['content-type'], 'application/json');
    assert.deepEqual(request.postDataJSON(), {});
    attempts++;
    return route.fulfill({ status: attempts === 1 ? 503 : 200, json: {} });
  });
  await page.goto(url);
  await page.locator('#version-toggle').click();
  const [firstLogout] = await Promise.all([
    page.waitForResponse(`${url}/logout`),
    page.getByRole('button', { name: '退出登录' }).click()
  ]);
  assert.equal(firstLogout.status(), 503);
  assert.equal(attempts, 1);
  await page.getByRole('button', { name: '退出失败，请重试' }).click();
  await page.waitForURL(`${url}/login`);
  assert.equal(attempts, 2);
});

test('versions: expired admin sessions return to login on focus, check, update or logout', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const current = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'v1.0.1', revision: 'b'.repeat(40) };
  const data = { current, latest, status: 'available', enabled: true, admin: true, oneClick: true };
  let expired = false;
  await page.route('**/login', (route) => route.fulfill({ body: 'login' }));
  await page.route('**/api/version*', (route) => route.fulfill(expired ? { status: 401 } : { json: data }));
  await page.route('**/api/session', (route) => route.fulfill({ status: expired ? 401 : 204 }));
  await page.route('**/logout', (route) => route.fulfill({ status: 401 }));
  for (const action of ['focus', '检查更新', '立即更新', '退出登录']) {
    expired = false;
    await page.goto(url);
    await page.locator('#version-toggle').click();
    await page.getByRole('button', { name: '立即更新' }).waitFor();
    expired = true;
    if (action === 'focus') await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    else await page.getByRole('button', { name: action }).click();
    await page.waitForURL(`${url}/login`);
  }
});

test('versions: verified release, preflight, plain-text notes and retry time on mobile', { timeout: 15000 }, async context => {
  const { page,url } = await dashboard(context);
  const release = {version:'v1.5.0', url:'https://github.com/baoyuy/MarketDataHub/releases/tag/v1.5.0', notes:'修补成交 <em>说明</em>'};
  const data = {current:{version:'v1.3.0',revision:'a'.repeat(40)},enabled:true,admin:true,oneClick:true,
    latest:{version:'sha-bbbbbbb',revision:'b'.repeat(40),release},status:'available',retryAt:Date.now()+60000,
    checkedAt:Date.now(), cached:true, notesCached:true};
  const now = Date.now();
  await page.route('**/api/version*', route => route.fulfill({json:data}));
  await page.route('**/api/overview?coverage=1', route => route.fulfill({json:{generatedAt:now,
    services:{collector:{status:'healthy'},verifier:{status:'healthy'}},archive:{storage:{freeBytes:8*1024**3}},
    integrity:{backup:{state:'disabled',manual:true,activeJob:'增量备份',lastSuccess:now-3*86400000}}}}));
  await page.setViewportSize({width:320,height:640});
  await page.goto(url);
  await page.locator('#version-toggle .dot').waitFor();
  await page.locator('#version-toggle').click();
  await page.getByText('发现新版本 v1.5.0').waitFor();
  assert.equal(await page.locator('#version-release').getAttribute('href'),release.url);
  await page.locator('#version-notes summary').click();
  assert.equal(await page.locator('#version-notes p').innerText(),release.notes);
  assert.equal(await page.locator('#version-notes em').count(),0);
  await page.locator('#version-preflight').getByText('服务状态').waitFor();
  assert.match(await page.locator('#version-preflight').innerText(),/数据盘可用[\s\S]*增量备份待完成[\s\S]*超过 48 小时/);
  assert.match(await page.locator('#version-retry').innerText(),/可再次检查：.*UTC\+8.*还需/);
  assert.match(await page.locator('#version-diagnostic').innerText(),/最近核验.*说明来自缓存/);
  assert.ok(await page.locator('#version-panel').evaluate(el => el.scrollWidth <= el.clientWidth+1));
  Object.assign(data, {serverTime:now, checkedAt:now-599900});
  await page.locator('#version-check').click();
  await page.locator('#version-status').getByText(/核验已过期/).waitFor();
  assert.ok(await page.locator('#version-install').isHidden());
});

test('versions: one-click update, safe retry, reconnect and confirm rollback without a password', { timeout: 25000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const old = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'sha-bbbbbbb', revision: 'b'.repeat(40), url: 'https://github.com/baoyuy/MarketDataHub/actions/runs/1' };
  const data = { current: old, enabled: true, admin: true, oneClick: true, history: [], latest, status: 'available', operation: null };
  const posts = [];
  let reconnect = false;
  await page.route('**/api/version*', (route) => {
    const request = route.request();
    if (request.method() === 'POST') {
      assert.equal(request.headers().origin, url);
      assert.equal(request.headers()['x-mdh-token'], undefined);
      posts.push([request.postDataJSON(), request.headers()['x-mdh-action']]);
      if (posts.length === 1) return route.fulfill({ status: 503, json: { error: '更新器暂不可用。' } });
      const id = request.postDataJSON().action;
      data.operation = { id, state: 'running', message: '正在切换镜像' };
      reconnect = id === 'update';
      return route.fulfill({ status: 202, json: { operation: data.operation } });
    }
    if (reconnect) {
      reconnect = false;
      return route.abort();
    }
    if (data.operation?.state === 'running') {
      if (data.operation.id === 'update') {
        Object.assign(data, { current: latest, history: [old], status: 'current' });
        Object.assign(data.operation, { state: 'success', message: '已完成更新' });
      } else Object.assign(data.operation, { state: 'restored', message: '回退失败，已自动恢复' });
    }
    return route.fulfill({ json: data });
  });
  await page.goto(url);
  const badge = page.locator('#version-toggle'), install = page.getByRole('button', { name: '立即更新' });
  await badge.locator('.dot').waitFor();
  await page.setViewportSize({ width: 320, height: 640 });
  await badge.click();
  await page.getByText('发现新版本 sha-bbbbbbb').waitFor();
  assert.equal(await page.getByRole('link', { name: '查看发布' }).getAttribute('href'), latest.url);
  assert.equal(await page.locator('#version-panel input').count(), 0);
  const rect = await install.boundingBox();
  assert.ok(rect.x >= 0 && rect.x + rect.width <= 320 && rect.y + rect.height <= 640);
  assert.deepEqual(posts, []);
  await install.click();
  await page.getByText(/更新器暂不可用/).waitFor();
  assert.equal(posts.length, 1);
  // Two synchronous events must not dispatch two requests, including while polling.
  await install.evaluate((button) => { button.click(); button.click(); });
  await page.getByText('正在切换镜像').waitFor();
  assert.equal(await page.locator('#version-stages [aria-current=step]').innerText(), '服务切换');
  assert.equal(posts.length, 2);
  assert.ok(await page.locator('#version-check').isDisabled());
  await badge.click();
  await badge.click();
  assert.ok(await install.isHidden());
  await page.getByText(/等待服务恢复连接/).waitFor();
  await badge.getByText(latest.version).waitFor({ timeout: 10000 });
  await badge.click();
  await page.getByText('已是最新版本').waitFor();
  assert.ok(await page.locator('#version-ok').isVisible());
  await page.getByText('版本回退').click();
  const rollback = page.getByRole('button', { name: '回退到 v1.0.0', exact: true });
  await rollback.click();
  await page.getByText('取消').click();
  assert.equal(posts.length, 2);
  await rollback.click();
  await page.getByText('确认回退').click();
  await page.getByText('回退失败，已自动恢复').waitFor();
  assert.deepEqual(posts, [
    [{ action: 'update', revision: latest.revision }, 'update'],
    [{ action: 'update', revision: latest.revision }, 'update'],
    [{ action: 'rollback', revision: old.revision }, 'rollback']
  ]);
});

test('versions: mixed deployment with old HTML never prompts for credentials or retries a dropped POST', { timeout: 15000 }, async (context) => {
  const { page, url } = await dashboard(context);
  const old = { version: 'v1.0.0', revision: 'a'.repeat(40) };
  const latest = { version: 'sha-bbbbbbb', revision: 'b'.repeat(40) };
  const data = { current: old, enabled: true, admin: true, oneClick: true, history: [old], latest, status: 'available', operation: null };
  await page.route(`${url}/`, async (route) => {
    const response = await route.fetch();
    const body = (await response.text()).replace('<strong id="version-target">',
      '<label class="field"><input id="version-token" type="password" required></label><strong id="version-target">');
    return route.fulfill({ response, body });
  });
  let attempts = 0;
  await page.route('**/api/version*', (route) => {
    if (route.request().method() === 'POST') {
      attempts += 1;
      data.operation = { id: 'active', state: 'running', message: '正在拉取镜像' };
      return route.abort();
    }
    return route.fulfill({ json: data });
  });
  await page.goto(url);
  await page.locator('#version-toggle').click();
  await page.getByText('版本回退').click();
  await page.getByText('回退到 v1.0.0', { exact: true }).click();
  assert.equal(await page.locator('#version-panel input').count(), 0);
  await page.getByText('取消').click();
  await page.getByText('立即更新').click();
  await page.getByText('正在拉取镜像').waitFor();
  assert.equal(attempts, 1);
  assert.ok(await page.locator('#version-install').isHidden());
});

test('watchlist API: permanent add, validation and removal', { timeout: 15000 }, async (context) => {
  const { api, directory } = await service(context);
  const seedCode = `
import sys
from pathlib import Path
import storage
db = storage.database(Path(sys.argv[1])/'market.sqlite3', initialize=True)
storage.put(db, '', 'perpetuals', 1800000000000, ['BTCUSDT', 'ADAUSDT'])
db.commit()
db.close()
`;
  await execFileAsync('python3', ['-B', '-c', seedCode, directory]);
  let response = await api.post('/api/watchlist', { data: { symbol: 'ADAUSDT' } });
  assert.equal(response.status(), 201);
  let payload = await response.json();
  assert.ok(payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
  response = await api.post('/api/watchlist', { data: { symbol: 'FAKEUSDT' } });
  assert.equal(response.status(), 400);
  response = await api.delete('/api/watchlist/ADAUSDT');
  assert.equal(response.status(), 200);
  payload = await response.json();
  assert.ok(!payload.symbols.some((item) => item.symbol === 'ADAUSDT'));
});

async function fitDesk(page, selector) {
  for (const width of [1441, 1221, 981, 811, 566, 360, 320]) {
    await page.setViewportSize({ width, height: 840 });
    const overflows = await page.evaluate(s => ['html', 'header', 'nav', 'main', s].filter(k => {
      const node = document.querySelector(k);
      return node.scrollWidth > node.clientWidth + 1;
    }), selector);
    assert.deepEqual(overflows, [], `${selector} overflow at ${width}`);
  }
}

test('maintenance: authenticated jobs, persisted plan, log filtering and responsive layout', {timeout:25000}, async context => {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const guest = await request.newContext({baseURL:url,extraHTTPHeaders:{Origin:url}});
  context.after(() => guest.dispose());
  assert.equal((await guest.get('/api/maintenance')).status(),401);
  assert.equal((await guest.post('/api/maintenance',{data:{action:'full'}})).status(),401);
  await page.goto(`${url}/#system`);
  await page.locator('#ops-full').waitFor();
  assert.match(await page.locator('#ops-recovery').innerText(),/未保护时长/);
  assert.match(await page.locator('#ops-recovery').innerText(),/上次演练通过/);
  assert.ok(await page.locator('#ops-full').isDisabled());
  assert.match(await page.locator('#ops-backup-note').innerText(),/受管一键更新/);
  await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import storage,maintenance,sys
root=Path(sys.argv[1]).resolve()
db=storage.database(root/'market.sqlite3', initialize=True)
disk=root.parent/'backup'
disk.mkdir()
now=storage.now_ms()
maintenance.inventory(db,root,disk,now)
with db:
    maintenance.log(db,'采集调度','error',now,'临时异常')
    maintenance.log(db,'采集调度','info',now,'已恢复')
db.close()
`,directory]);
  await page.reload();
  await page.locator('#ops-log-level').selectOption('error');
  assert.match(await page.locator('#ops-logs').innerText(),/临时异常/);
  assert.doesNotMatch(await page.locator('#ops-logs').innerText(),/已恢复/);
  assert.match(await page.locator('#ops-tiers').innerText(),/ZSTD 12/);
  await page.locator('#ops-mode').selectOption('incremental');
  await page.locator('#ops-schedule').click();
  await page.getByText(/定时计划已保存/).waitFor();
  await page.reload();
  await page.locator('#ops-full').waitFor();
  assert.equal(await page.locator('#ops-mode').inputValue(),'incremental');
  assert.equal(await page.locator('#ops-log-level').inputValue(),'error');
  await page.locator('#ops-full').click();
  await page.locator('#ops-jobs').getByText('排队中').waitFor();
  assert.ok(await page.locator('#ops-incremental').isDisabled());
  await fitDesk(page,'#maintenance');
  assert.deepEqual(errors,[]);
});

test('maintenance: storage intake, cold status, actionable faults and resumable scrub on mobile', {timeout:25000}, async context => {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const {stdout} = await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import archive,archive_metrics,cold_storage,scrub,storage,sys
root=Path(sys.argv[1]).resolve()
db=storage.database(root/'market.sqlite3', initialize=True)
now=storage.now_ms()
prior=storage.event_day(now-storage.DAY)
group=(prior,'futures','openInterestHist')
with db:
    db.execute('INSERT INTO archive_parts VALUES(?,?,?,?,?,?,?,?,?,?)',
        (archive.part_path(group,1,2),*group,1,2,2,2400,'f'*64,now))
    archive_metrics.intake(db,now,'futures','openInterestHist',2,2400,({'BTCUSDT':2},0,0),event_day=prior)
    archive_metrics.intake(db,now-storage.DAY,'spot','depth',3,6000,({'ETHUSDT':3},0,0),event_day=prior)
    db.execute('INSERT INTO settings VALUES(?,?)',(cold_storage.STATUS,storage.encode(dict(
        target='local',updated=now,state='partial',copied=42,reused=1,bytes=10000))))
scrub.step(db,root,now)
print(prior)
db.close()
`,directory]);
  const guest = await request.newContext({baseURL:url,extraHTTPHeaders:{Origin:url}});
  context.after(() => guest.dispose());
  const endpoint = `/api/maintenance?view=intake&day=${stdout.trim()}`;
  assert.equal((await guest.get(endpoint)).status(),401);
  assert.equal((await guest.post('/api/maintenance',{data:{action:'scrub'}})).status(),401);
  await page.goto(`${url}/#system`);
  await page.locator('#ops-intake').getByText('BTCUSDT').waitFor();
  assert.match(await page.locator('#ops-intake-stats').innerText(),/跨日补写/);
  assert.match(await page.locator('#ops-capacity').innerText(),/安全预留/);
  assert.match(await page.locator('#ops-cold').innerText(),/42 片/);
  assert.match(await page.locator('#ops-issues').innerText(),/文件缺失/);
  assert.ok(await page.locator('#ops-issues').getByText('复制路径',{exact:true}).isEnabled());
  await page.locator('#ops-intake-kind').selectOption('kinds');
  assert.match(await page.locator('#ops-intake').innerText(),/openInterestHist/);
  await page.locator('#ops-intake-day').fill(stdout.trim());
  await page.locator('#ops-intake').getByText(/depth/).waitFor();
  await page.locator('#ops-intake-kind').selectOption('symbols');
  await page.locator('#ops-intake').getByText('ETHUSDT').waitFor();
  await page.locator('#ops-latest').click();
  await page.locator('#ops-intake').getByText('BTCUSDT').waitFor();
  await page.locator('#ops-scrub').click();
  await page.locator('#ops-scrub-state').getByText('排队中').waitFor();
  assert.ok(await page.locator('#ops-scrub').isDisabled());
  assert.equal((await page.request.get(`${url}${endpoint}&path=x`)).status(),400);
  assert.equal((await page.request.get(`${url}/api/maintenance?view=intake&day=2026-02-30`)).status(),400);
  await fitDesk(page,'#maintenance');
  assert.deepEqual(errors,[]);
});

test('quality: evidence coverage, latency trends and persistent historical job controls', {timeout:25000}, async context => {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const guest = await request.newContext({ baseURL:url, extraHTTPHeaders:{Origin:url} });
  context.after(() => guest.dispose());
  assert.equal((await guest.post('/api/gap-jobs',{data:{}})).status(),401);
  assert.equal((await guest.get('/api/gap-jobs')).status(),401);
  await execFileAsync('python3',['-B','-c',`
import storage, telemetry, sys
from pathlib import Path
db=storage.database(Path(sys.argv[1])/'market.sqlite3',initialize=True)
now=storage.now_ms()
with db:
    batch=telemetry.Batch()
    batch.arrival('BTCUSDT',now-3,now-103,now)
    batch.record(db,now)
    job=db.execute("INSERT INTO official_jobs(symbol,market,day,state,checked,inserted) VALUES('BTCUSDT','futures',?,'done',1440,0)",
                   (storage.event_day(now-storage.DAY),)).lastrowid
    db.execute('INSERT INTO official_provenance VALUES(?,?,?,?,?,?,?)',(job,0,1440,0,0,0,0))
db.close()
`,directory]);
  await page.goto(url+'/#quality');
  await page.locator('#diag-weight').getByText('证据权重 10 / 100').waitFor();
  assert.equal(await page.locator('#diag-origins dd').count(),5);
  assert.match(await page.locator('#diag-origins dd').nth(1).textContent(),/^100(\.00)?%$/);
  assert.equal(await page.locator('#diag-origins dd').last().textContent(),'—');
  assert.equal(await page.locator('#diag-plot span').count(),24);
  assert.match(await page.locator('#diag-summary').innerText(),/100 ms/);
  await page.locator('#diag-hours [data-hours="168"]').click();
  await page.locator('#diag-plot span').nth(167).waitFor({state:'attached'});
  await page.locator('#diag-plot').press('Home');
  assert.match(await page.locator('#diag-hover').innerText(),/无样本/);
  await page.locator('#diag-symbol').selectOption('ETHUSDT');
  await page.locator('#diag-weight').getByText('证据权重 0 / 100').waitFor();
  assert.equal(await page.locator('#diag-score').textContent(),'—');
  await page.locator('#gap-new').click();
  await page.locator('#gap-editor [data-days="30"]').click();
  await page.locator('#gap-symbols input[value="ETHUSDT"]').check();
  assert.match(await page.locator('#gap-size').textContent(),/60 项/);
  await fitDesk(page, '#gap-editor');
  await page.locator('#gap-submit').click();
  const control = key => page.locator(`#gap-jobs [data-job="1"] [data-action="${key}"]`);
  await control('pause').click();
  await control('resume').waitFor();
  await page.reload();
  await control('resume').click();
  await control('pause').waitFor();
  await control('details').click();
  await page.locator('#gap-next:enabled').click();
  await page.locator('#gap-page').getByText(/51–60/).waitFor();
  await page.locator('#gap-close').click();
  page.once('dialog', d => d.accept());
  await control('cancel').click();
  await page.locator('#gap-jobs').getByText('任务取消').waitFor();
  await fitDesk(page, '#quality-center');
  assert.deepEqual(errors,[]);
});

test('quality center: actual audit, manual queue, dates, mobile and guest restrictions', {timeout:25000}, async context => {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const guest = await request.newContext({ baseURL:url });
  context.after(() => guest.dispose());
  assert.equal((await guest.get('/api/quality')).status(),401);
  await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import storage,quality,sys,trade_repair
db=storage.database(Path(sys.argv[1])/'market.sqlite3',initialize=True)
now=storage.now_ms()
t=(now//storage.DAY-1)*storage.DAY
with db:
    storage.put(db,'BTCUSDT','exchangeInfo',t,[dict(status='TRADING')])
    quality.windows(db,['BTCUSDT'],t)
    for i in range(103):
        gap=trade_repair._new('BTCUSDT','futures',i*3+1,i*3+2,t,t+i)
        trade_repair._save(db,gap._replace(state='unavailable' if i < 2 else 'done'))
quality.audit(db,storage.event_day(t),now)
db.close()
`,directory]);
  await page.goto(`${url}/#quality`);
  await page.locator('#qc-calendar button').first().waitFor();
  assert.equal(await page.locator('#qc-calendar button').count(),30);
  await page.locator('#qc-symbol').selectOption('BTCUSDT');
  assert.match(await page.locator('#qc-coverage').textContent(),/1,440/);
  assert.match(await page.locator('#qc-coverage').textContent(),/无依据/);
  await page.locator('#qc-trades [data-retry="1"]').waitFor();
  await page.locator('#qc-state').selectOption('done');
  await page.locator('#qc-next').click();
  await page.getByText('51–100 / 101',{exact:true}).waitFor();
  await page.locator('#qc-state').selectOption('unavailable');
  await page.locator('#qc-retry-all').click();
  await page.getByText(/已提交 2 段成交重试/).waitFor();
  await page.locator('#qc-state').selectOption('failures');
  await page.locator('#qc-trades').getByText('当时原因').waitFor();
  await page.locator('#qc-verify').click();
  await page.getByText('待处理',{exact:true}).waitFor();
  assert.equal(await page.locator('#qc-symbol').inputValue(),'BTCUSDT');
  await page.locator('#qc-audit').click();
  await page.getByText(/覆盖重算已提交/).waitFor();
  await fitDesk(page,'#quality-center');
  assert.deepEqual(errors,[]);
});

test('quality: historical reports, automatic checks, field evidence, revisions and scoped replay', {timeout:30000}, async context => {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import storage,quality,quality_evidence,sys
db=storage.database(Path(sys.argv[1])/'market.sqlite3',initialize=True)
t=quality._begin('2024-10-07')
now=storage.now_ms()
with db:
    db.execute("INSERT INTO coverage_windows VALUES('BTCUSDT','futures',?,?)",(t,t+7*storage.DAY))
    for close in ['103','105']:
        bar=[t,'99','106','90',close,'10',t+900000-1,'1030',12,'6','620','0']
        storage.save_bars(db,'BTCUSDT','15m',[bar],now)
    db.execute("INSERT INTO official_jobs(symbol,market,day,state,updated,different) VALUES('BTCUSDT','futures','2024-10-07','done',?,1)",(now,))
    bar[6]=t+59999
    quality_evidence.record(db,1,t,storage.encode(bar),bar[:4]+['101.234']+bar[5:])
quality.audit(db,'2024-10-07',now)
db.close()
`,directory]);
  await page.goto(`${url}/#quality`);
  await page.locator('#qc-auto[aria-pressed="true"]').click();
  await page.locator('#qc-auto[aria-pressed="false"]').waitFor();
  await page.locator('#qc-symbol').selectOption('BTCUSDT');
  await page.locator('#qc-end').fill('2024-10-07');
  await page.locator('#qc-end').dispatchEvent('change');
  await page.locator('#qc-coverage [data-revisions="1w"]').waitFor();
  await page.locator('#qc-period [data-period="month"]').click();
  await page.locator('#qc-range').getByText(/2024-10-01.*2024-10-31/).waitFor();
  await page.locator('#qc-job-mode').selectOption('day');
  await page.locator('#qc-jobs [data-diff="1"]').click();
  await page.locator('#qc-evidence').getByText('101.234').waitFor();
  await page.locator('#qc-detail-close').click();
  await page.locator('#qc-coverage [data-revisions="15m"]').click();
  await page.locator('#qc-evidence').getByText('99 / 103').waitFor();
  await page.locator('#qc-evidence').getByText('99 / 105').waitFor();
  await fitDesk(page,'#quality-center');
  await page.locator('#qc-detail-history').click();
  await page.locator('#history-coverage').waitFor();
  assert.equal(await page.locator('#history-frame').inputValue(),'15m');
  assert.equal(await page.locator('#history-start').inputValue(),'2024-10-07');
  assert.deepEqual(errors,[]);
});

test('forecast performance: scoped statistics, actual version labels and a blind replay until the locked expiry',
  {timeout:30000}, async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await seedResearch(directory);
    const anon = await request.newContext({baseURL:url});
    context.after(() => anon.dispose());
    for (const path of ['/api/replay', '/api/lab?symbol=CLOUSDT']) assert.equal((await anon.get(path)).status(),401);
    for (const path of ['/api/lab?symbol=CLOUSDT&fee=-1','/api/review?symbol=CLOUSDT&days=12',
      '/api/review?symbol=CLOUSDT&minimum=80','/api/replay?symbol=CLOUSDT&snapshotMs=22']) {
      assert.equal((await page.request.get(url+path)).status(),400);
    }
    await page.goto(`${url}/#forecasts`);
    await page.locator('#review-days').selectOption('30');
    await page.locator('#review-minimum').selectOption('40');
    await page.locator('#review [data-score=versions]').click();
    assert.match(await page.locator('.score-body').textContent(), /v1/);
    await page.locator('#review [data-score=factors]').click();
    await page.locator('.score-body tbody tr').first().waitFor();
    await fitDesk(page, '#review');
    const [response] = await Promise.all([page.waitForResponse(r => r.url().includes('/api/replay?')),
      page.locator('.review-play').first().click()]);
    const initial = await response.json();
    assert.equal(initial.step, 0);
    assert.equal(initial.points.length, 0);
    assert.ok(!('result' in initial));
    await page.locator('#replay[data-step="0"]').waitFor();
    assert.equal(await page.locator('#replay-result').textContent(), '');
    assert.ok(await page.locator('#replay-result').isHidden());
    await page.locator('#replay-next').click();
    await page.locator('#replay[data-step="1"]').waitFor();
    await page.locator('#replay-reveal').click();
    await page.locator('#replay-result').getByText(/未命中/).waitFor();
    await fitDesk(page,'#replay');
    await page.locator('#replay-reset').click();
    await page.locator('#replay[data-step="0"]').waitFor();
    assert.equal(await page.locator('#replay-result').textContent(), '');
    await page.locator('#replay-close').click();
    assert.ok(await page.locator('#replay').isHidden());
    assert.deepEqual(errors, []);
  });

test('lab: real closed bars, cost changes, holdout, chart, custom dates and no persistent writes',
  {timeout:30000}, async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await seedResearch(directory);
    await execFileAsync('python3',['-B','-c', `
from pathlib import Path
import sys, storage
db = storage.database(Path(sys.argv[1])/'market.sqlite3')
step = 300000
end = storage.now_ms()//step*step
with db:
    for i in range(288*7):
        t = end-(288*7-i)*step
        price = 1000+i
        row = [t,price,price+2,price-1,price+1,10,t+step-1,price*10,3,7,price*7,'0']
        db.execute('INSERT OR REPLACE INTO candles VALUES(?,?,?,?)',('CLOUSDT','5m',t,storage.encode(row)))
db.close()`,directory]);
    const ledger = `${url}/api/review?symbol=CLOUSDT`;
    await seed(directory, 'ETHUSDT', 5000);
    const before = await (await page.request.get(ledger)).json();
    await page.goto(`${url}/#forecasts`);
    await page.locator('#forecast-nav [href="#lab"]').click();
    await page.locator('#lab[data-ready=true]').waitFor();
    await page.locator('#lab-equity svg').first().waitFor();
    assert.ok(await page.locator('#lab-trades tbody tr').count() > 5);
    await page.locator('#lab-samples [data-sample=train]').click();
    assert.ok(await page.locator('#lab-factors tbody tr').count() >= 3);
    await page.locator('#lab-strategy').selectOption('reversal');
    assert.ok(await page.locator('#lab-result').isHidden());
    await page.locator('#lab-fee').fill('12');
    await page.locator('#lab-slippage').fill('1.5');
    await page.locator('#lab-oos').selectOption('40');
    const [result] = await Promise.all([page.waitForResponse(r => r.url().includes('/api/lab?')),
      page.locator('#lab-run').click()]);
    const data = await result.json();
    assert.equal(data.oos,40);
    assert.ok(data.test.netPct < data.test.grossPct && data.test.grossPct < 0);
    await page.locator('#lab[data-ready=true]').waitFor();
    await page.locator('#theme').click();
    await fitDesk(page,'#lab');
    await page.locator('#lab-range').selectOption('custom');
    await page.locator('#lab-start').fill('2025-01-01');
    await page.locator('#lab-end').fill('2025-01-02');
    await fitDesk(page,'#lab');
    await page.locator('#lab-run').click();
    await page.locator('#lab[data-ready=true]').waitFor();
    assert.equal(await page.locator('#lab-trades tbody tr').count(),0);
    assert.deepEqual(await (await page.request.get(ledger)).json(),before);
    await page.route('**/api/overview', route => route.fulfill({status:503,body:'test offline'}));
    await page.locator('#choose').click();
    await page.locator('#query').fill('ETH');
    await page.locator('#matches button').first().click();
    await page.locator('#error').waitFor();
    assert.ok(await page.locator('#lab-result').isHidden());
    assert.ok(await page.locator('#lab-run').isDisabled());
    assert.deepEqual(errors, []);
  });

test('lab: verified receipts, walk-forward risk, save and reopen an immutable experiment',
  {timeout:30000}, async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const guest = await request.newContext({baseURL:url,extraHTTPHeaders:{Origin:url}});
    context.after(() => guest.dispose());
    assert.equal((await guest.get('/api/experiments')).status(),401);
    assert.equal((await guest.post('/api/experiments',{data:{}})).status(),401);
    await seedResearch(directory);
    await execFileAsync('python3',['-B','-c', `
from pathlib import Path
import sys, storage
db = storage.database(Path(sys.argv[1])/'market.sqlite3')
step = 300000
end = storage.now_ms()//step*step
with db:
    for i in range(288):
        t = end-(400-i)*step
        price = 1000+i
        row = [t,price,price+2,price-1,price+1,10,t+step-1,price*10,3,7,price*7,'0']
        storage.save_bars(db,'CLOUSDT','5m',[row],end,source='websocket',received=t+step+100)
db.close()`,directory]);
    const endpoint = `${url}/api/experiments`;
    const ledger = `${url}/api/review?symbol=CLOUSDT`;
    const before = await (await page.request.get(ledger)).json();
    await page.goto(`${url}/#forecasts`);
    await page.locator('#forecast-nav [href="#lab"]').click();
    await page.locator('#lab[data-ready=true]').waitFor();
    await page.locator('#lab-mode').selectOption('asof');
    await page.locator('#lab-funding').selectOption('observed');
    const [response] = await Promise.all([page.waitForResponse(r => r.url().includes('/api/lab?')),
      page.locator('#lab-run').click()]);
    const result = await response.json();
    assert.equal(result.mode,'asof');
    assert.equal(result.test.risk.funding.state,'unknown');
    assert.ok(result.test.count > 50 && result.test.trades.every(t => t.knownMs < t.entryMs));
    await page.locator('#lab[data-ready=true]').waitFor();
    assert.equal(await page.locator('#lab-walk tbody tr').count(),3);
    assert.equal(await page.locator('#lab-factors tbody tr').count(),15);
    assert.deepEqual((await (await page.request.get(endpoint)).json()).items,[]);
    await fitDesk(page,'#lab');
    await page.locator('#lab-save').click();
    await page.locator('#lab-save-state').filter({hasText:/已保存/}).waitFor();
    const {items} = await (await page.request.get(endpoint)).json();
    assert.equal(items.length,1);
    assert.equal(items[0].fingerprint,result.fingerprint);
    await page.locator('#lab-mode').selectOption('aligned');
    await page.locator('#lab-experiments').click();
    await page.locator(`#lab-list [data-experiment="${items[0].id}"]`).click();
    await page.locator(`#lab[data-experiment="${items[0].id}"][data-ready=true]`).waitFor();
    assert.equal(await page.locator('#lab-mode').inputValue(),'asof');
    assert.equal(await page.locator('#lab-funding').inputValue(),'observed');
    assert.ok(await page.locator('#lab-save').isDisabled());
    const detail = await (await page.request.get(`${endpoint}?id=${items[0].id}`)).json();
    assert.deepEqual(detail.result,result);
    assert.deepEqual(await (await page.request.get(ledger)).json(),before);
    await fitDesk(page,'#lab');
    assert.deepEqual(errors,[]);
  });

test('workstation: linked panes, keyboard, persistent preferences and cross-coin mode', {timeout:25000}, async context => {
  const {page, url, directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await seedResearch(directory);
  await seed(directory, 'ETHUSDT', 5000);
  await page.goto(`${url}/#workstation`);
  await page.locator('#workstation[data-ready=chart]').waitFor();
  await page.locator('#ws-all').click();
  const windowRequest = page.waitForResponse(r => r.url().includes('/api/workstation?') && r.url().includes('hours=1'));
  await page.locator('#ws-hours [data-hours="1"]').click();
  assert.equal((await windowRequest).status(), 200);
  await page.locator('#workstation[data-ready=chart]').waitFor();
  await page.locator('#ws-plot').press('ArrowLeft');
  assert.match(await page.locator('#ws-stamp').textContent(), /定位/);
  assert.equal(await page.locator('#ws-panes [aria-pressed=true]').count(), 8);
  await page.locator('#ws-panes [data-pane=oi]').click();
  await page.reload();
  await page.locator('#workstation[data-ready=chart]').waitFor();
  assert.equal(await page.locator('#ws-panes [data-pane=oi]').getAttribute('aria-pressed'), 'false');
  await page.locator('#theme').click();
  await fitDesk(page, '#workstation');
  await page.locator('#ws-modes [data-mode=compare]').click();
  await page.locator('#workstation[data-ready=compare]').waitFor();
  assert.equal(await page.locator('#ws-ranking tbody tr').count(), 2);
  await fitDesk(page, '#workstation');
  await page.locator('nav a[href="#market"]').click();
  await page.locator('#market').waitFor();
  assert.deepEqual(errors, []);
});

test('alerts: administrator creates, edits and pauses a rule, receives a live hit and keeps history after removal',
  {timeout:30000}, async context => {
    const {page, url, directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await seedResearch(directory);
    const guest = await request.newContext({baseURL:url, extraHTTPHeaders:{Origin:url}});
    context.after(() => guest.dispose());
    for (const route of ['/api/alerts', '/api/workstation?symbol=BTCUSDT']) assert.equal((await guest.get(route)).status(),401);
    assert.equal((await guest.post('/api/alerts',{data:{}})).status(),401);
    assert.equal((await page.request.post(`${url}/api/alerts`, {data:{action:'save'}})).status(),403);
    assert.equal((await page.request.get(`${url}/api/alerts?extra=1`)).status(),400);
    const settings = await page.request.get(`${url}/api/alerts`);
    assert.equal(settings.status(), 200);
    assert.ok((await settings.json()).watch.includes('BTCUSDT'));
    await page.goto(`${url}/#alerts`);
    await page.locator('#alert-kind').selectOption('health');
    assert.ok(await page.locator('#alert-cooldown').isHidden());
    assert.ok(await page.locator('#alert-symbol').isDisabled());
    await page.locator('#alert-kind').selectOption('price');
    await page.locator('#alert-symbol').selectOption('BTCUSDT');
    await page.locator('#alert-kind').selectOption('trade');
    await page.locator('#alert-threshold').fill('500000');
    await page.locator('#alert-save').click();
    const rules = page.locator('#alert-rules');
    await rules.getByText('编辑').click();
    await page.locator('#alert-cooldown').fill('5');
    await page.locator('#alert-save').click();
    await rules.getByText('5 分钟').waitFor();
    await rules.getByText('暂停',{exact:true}).click();
    await rules.getByText('启用',{exact:true}).click();
    await rules.getByText('已启用').waitFor();
    await page.locator('nav a[href="#market"]').click();
    await page.locator('#market').waitFor();
    await execFileAsync('python3', ['-B','-c', `
from pathlib import Path
import alerts, collector, storage, sys
db = storage.database(Path(sys.argv[1])/'market.sqlite3')
now = storage.now_ms()
with db:
    row = dict(a=99,E=now,T=now,s='BTCUSDT',m=False,p='100000',q='6')
    collector.stream_event(db,dict(symbol='BTCUSDT',kind='aggTrade',data=row),now)
alerts.evaluate(db,now)
db.close()`,directory]);
    await page.locator('#refresh').click();
    await page.locator('#market-notice').click();
    await page.locator('#alert-feed tbody tr').first().waitFor();
    assert.match(await page.locator('#alert-feed').textContent(),/600,000/);
    await fitDesk(page, '#alerts');
    await page.locator('#alert-tabs [data-tab=trades]').click();
    assert.match(await page.locator('#alert-feed').textContent(),/主动买入/);
    page.once('dialog', dialog => dialog.accept());
    await rules.getByText('删除').click();
    await rules.locator('.placeholder').waitFor();
    await page.reload();
    await page.locator('#alert-feed tbody tr').first().waitFor();
    assert.equal(await rules.locator('tr').count(), 0);
    assert.deepEqual(errors, []);
  });

test('history: continue across a candle gap and download both batches as a checked ZIP', {timeout:25000}, async context => {
  const {page, url, directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await execFileAsync('python3', ['-B','-c', `
import storage, sys
from pathlib import Path
db = storage.database(Path(sys.argv[1])/'market.sqlite3',initialize=True)
with db:
    for i in range(2065):
        if i == 2048: continue
        t = 1735689600000 + 60000*i
        bar = [t,'100.2','103','98','100.5','7.2',t+59999,'720',16,'4','400','0']
        db.execute('INSERT INTO candles VALUES(?,?,?,?)',('ADAUSDT','1m',t,storage.encode(bar)))
db.close()`, directory]);
  await page.goto(`${url}/#history`);
  await page.locator('#history-symbol').fill('ADAUSDT');
  await page.locator('#history-frame').selectOption('1m');
  await page.locator('#history-start').fill('2025-01-01');
  await page.locator('#history-end').fill('2025-01-02');
  await page.locator('#history-query').click();
  await page.locator('#history-position').getByText('2048 / 2048').waitFor();
  const [zip] = await Promise.all([page.waitForEvent('download'), page.locator('#history-batch-csv').click()]);
  assert.match(zip.suggestedFilename(), /\.zip$/);
  assert.equal(await zip.failure(), null);
  await execFileAsync('python3',['-B','-c',`
import json, sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    doc = json.loads(z.read('manifest.json'))
    assert doc['rows']==2064 and doc['next'] is None and len(doc['pages'])==2
    assert doc['pages'][1]['boundaryGaps']==1 and len(z.read('02.csv').splitlines())==17`, await zip.path()]);
  await page.locator('#history-slider').fill('2047');
  await page.locator('#history-speed').selectOption('10');
  await page.locator('#history-play').click();
  await page.locator('#history-page').getByText('第 2 批').waitFor();
  assert.match(await page.locator('#history-message').textContent(),/跨批缺 1 根/);
  assert.deepEqual(errors, []);
});

async function quantDesk(context, view) {
  const {page,url,directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror',e => errors.push(e.message));
  const anon = await request.newContext({baseURL:url, extraHTTPHeaders:{Origin:url}});
  context.after(() => anon.dispose());
  assert.equal((await anon.get(`/api/${view}`)).status(),401);
  assert.equal((await anon.post(`/api/${view}`,{data:{}})).status(),401);
  await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import daily, storage, sys
from unittest.mock import patch
root = Path(sys.argv[1])
db = storage.database(root/'market.sqlite3', initialize=True)
step = 300000
end = storage.now_ms()//step*step
with db:
    db.execute('UPDATE warehouse_state SET seed=NULL')
    for j,s in enumerate(('BTCUSDT','ETHUSDT')):
        for i in range(3*288):
            t = end-(3*288-i)*step
            p = 1000+i+j*100
            row = [t,p,p+4,p-1,p+1+i%3,10,t+step-1,p*10,3,7,p*7,0]
            storage.save_bars(db,s,'5m',[row],end,source='websocket',received=t+step+50)
with patch('pressure.level',return_value=0):
    assert daily.step(db,root,max(end,end//storage.DAY*storage.DAY+daily.GRACE))
db.close()
`,directory]);
  await page.goto(`${url}/#${view}`);
  return {page,errors};
}

test('quant: real point-in-time panel, CSV, synchronized matrix, keyboard and narrow layouts', {timeout:30000}, async context => {
  const {page,errors} = await quantDesk(context,'factors');
  await page.locator('#studio-run:enabled').waitFor();
  await page.locator('#studio-symbols').fill('BTCUSDT,ETHUSDT');
  await page.locator('#studio-frame').selectOption('5m');
  await page.locator('#studio-days').fill('2');
  const response = page.waitForResponse(r => r.url().includes('/api/factors?'));
  await page.locator('#studio-run').click();
  const data = await (await response).json();
  assert.ok(data.stats.length>=35 && data.stats[0].test.n>100);
  await page.locator('#studio[data-ready=true]').waitFor();
  assert.equal(await page.locator('#studio-stats tbody tr').count(),data.stats.length);
  await page.locator('#studio-stats [data-focus=flow]').click();
  assert.equal(await page.locator('#studio-correlations tbody tr').count(),12);
  const csv = page.waitForResponse(r => r.url().includes('format=csv'));
  await page.locator('#studio-csv').click();
  assert.match(await (await csv).text(),/ETHUSDT,5m,asof,test/);
  await fitDesk(page,'#studio');
  await page.keyboard.press('Alt+2');
  await page.locator('#studio[data-view=matrix] #studio-heat tbody tr').first().waitFor();
  assert.equal(await page.locator('#studio-matrix tbody tr').count(),2);
  await page.locator('#studio-filter').fill('ETH');
  assert.equal(await page.locator('#studio-matrix tbody tr').count(),1);
  await page.locator('#studio .st-method summary').click();
  assert.equal(await page.locator('#studio-fingerprint').innerText(),data.fingerprint);
  await fitDesk(page,'#studio');
  assert.deepEqual(errors,[]);
});

test('quant: multi-asset simulation, explicit save, comparison and full trade download', {timeout:30000}, async context => {
  const {page,errors} = await quantDesk(context,'portfolio');
  await page.locator('#pf-symbols .pf-symbol').fill('BTCUSDT');
  await page.locator('#pf-add').click();
  await page.locator('#pf-symbols .pf-symbol').last().fill('ETHUSDT');
  await page.locator('#pf-frame').selectOption('5m');
  await page.locator('#pf-days').fill('2');
  await page.locator('#pf-run').click();
  await page.locator('#portfolio[data-ready=true] #pf-equity svg').first().waitFor();
  assert.equal(await page.locator('#pf-walk tbody tr').count(),3);
  assert.ok(await page.locator('#pf-trades tbody tr').count()>1);
  const download = page.waitForEvent('download');
  await page.locator('#pf-csv').click();
  assert.match((await download).suggestedFilename(),/^portfolio-.*\.csv$/);
  await page.locator('#pf-save').click();
  await page.locator('#pf-list [data-open="1"]').waitFor();
  await page.locator('#pf-mode').selectOption('aligned');
  await page.locator('#pf-run').click();
  await page.locator('#portfolio[data-ready=true]').waitFor();
  await page.locator('#pf-list [data-compare="1"]').click();
  await page.locator('#pf-compare').waitFor();
  await fitDesk(page,'#portfolio');
  await page.locator('#pf-list [data-open="1"]').click();
  await page.locator('#portfolio[data-experiment="1"][data-ready=true]').waitFor();
  assert.equal(await page.locator('#pf-mode').inputValue(),'asof');
  assert.deepEqual(errors,[]);
});

test('quant: immutable UTC daily report, ranking, authenticated CSV and default privacy', {timeout:30000}, async context => {
  const {page,errors} = await quantDesk(context,'daily');
  await page.locator('#daily-rows tr').first().waitFor();
  assert.match(await page.locator('#daily-fingerprint').textContent(),/^[a-f0-9]{64}$/);
  assert.equal(await page.locator('#daily-factors tr').count(),4);
  assert.equal(await page.locator('#daily-notify').isChecked(),false);
  await page.locator('#daily-sort').selectOption('turnover');
  const csv = await page.request.get(await page.locator('#daily-csv').evaluate(link => link.href));
  assert.equal(csv.status(),200);
  assert.match(await csv.text(),/ETHUSDT/);
  await fitDesk(page,'#daily');
  assert.deepEqual(errors,[]);
});

test('warehouse: authenticated minute projection, paging, evidence CSV and raw data link', {timeout:30000}, async context => {
  const {page, url, directory} = await dashboard(context);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const guest = await request.newContext({baseURL:url});
  context.after(() => guest.dispose());
  assert.equal((await guest.get('/api/warehouse')).status(),401);
  await execFileAsync('python3',['-B','-c',`
from pathlib import Path
import sys,storage
db=storage.database(Path(sys.argv[1])/'market.sqlite3',initialize=True)
t=1735689600000
with db:
    db.execute('UPDATE warehouse_state SET seed=NULL,processed=201')
    db.executemany('INSERT INTO warehouse_minutes VALUES(?,?,?,?,?,?,?,?,?,?)',
        [('futures','ADAUSDT',t+i*60000,101200,3,100000,0,10,1,t+i*60000+300) for i in range(201)])
    db.execute('INSERT INTO warehouse_depth VALUES(?,?,?,?,?,?,?,?,?,?)',
        ('ADAUSDT',t,t+59000,t+58000,150.,50.,60.,20.,.4,2.3))
db.close()
`,directory]);
  await page.goto(`${url}/#warehouse`);
  await page.locator('#warehouse-symbol').fill('ADAUSDT');
  await page.locator('#warehouse-day').fill('2025-01-01');
  await page.locator('#warehouse-query').click();
  await page.locator('#warehouse-body tr').first().waitFor();
  assert.equal(await page.locator('#warehouse-body tr').count(),200);
  await page.locator('#warehouse-groups [data-group=depth]').click();
  assert.match(await page.locator('#warehouse-body tr').first().innerText(),/40(\.00)?%/);
  await fitDesk(page,'#warehouse');
  await page.locator('#warehouse-next').click();
  await page.locator('#warehouse-page').getByText('第 2 批',{exact:false}).waitFor();
  assert.equal(await page.locator('#warehouse-body tr').count(),1);
  const csv = page.waitForResponse(r => r.url().includes('/api/warehouse?') && r.url().includes('format=csv'));
  await page.locator('#warehouse-csv').click();
  assert.match(await (await csv).text(),/1735701600000,101200/);
  await page.locator('#warehouse-raw').click();
  await page.locator('#history-kind').waitFor();
  assert.equal(await page.locator('#history-kind').inputValue(),'depth20');
  assert.equal(await page.locator('#history-symbol').inputValue(),'ADAUSDT');
  assert.deepEqual(errors,[]);
});

test('history: authenticated replay, cursor controls and daily exports for a removed pair', { timeout: 30000 }, async (context) => {
  const { page, url, directory } = await dashboard(context);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  const anon = await request.newContext({ baseURL: url });
  context.after(() => anon.dispose());
  assert.equal((await anon.get('/api/history?symbol=ADAUSDT&format=csv')).status(), 401);
  const fixture = `
import importlib.util, sys
from pathlib import Path
import archive, storage
root = Path(sys.argv[1])
db = storage.database(root/'market.sqlite3', initialize=True)
start = 1735689600000
for frame, opening in [('1m', '100.2'), ('spot_1m', '100.3')]:
    bars = [[t, opening, '103', '98', '100.5', '7.2', t+59999, '720', 16, '4', '400', '0']
            for t in range(start, start+90*60000, 60000)]
    storage.save_bars(db, 'ADAUSDT', frame, bars, start+storage.DAY)
storage.queue_event(db, 'websocket', 'futures', 'ADAUSDT', 'aggTrade', start+1, start+2, {'price':'100.275'})
db.commit()
if importlib.util.find_spec('pyarrow'):
    archive.archive_once(db, root)
    print('parquet')
db.close()
`;
  const { stdout } = await execFileAsync('python3', ['-B', '-c', fixture, directory]);
  const path = `${url}/api/history?start=2025-01-01&symbol=ADAUSDT&frame=1m`;
  const csv = await page.request.get(`${path}&format=csv`);
  assert.equal(csv.status(), 200);
  assert.match(csv.headers()['content-disposition'], /attachment;.*ADAUSDT.*\.csv/);
  assert.match(await csv.text(), /1735689600000,100\.2,103,98,100\.5/);
  if (stdout.includes('parquet')) {
    const binary = await page.request.get(`${path}&format=parquet`);
    assert.equal((await binary.body()).subarray(0, 4).toString(), 'PAR1');
  }
  await page.goto(`${url}/#history`);
  await page.locator('#history-message').waitFor();
  await page.locator('#history-symbol').fill('ADAUSDT');
  await page.locator('#history-frame').selectOption('1m');
  await page.locator('#history-start').fill('2025-01-01');
  await page.locator('#history-end').fill('2025-01-01');
  await page.locator('#history-query').click();
  await page.locator('#history-chart canvas').first().waitFor();
  assert.equal(await page.locator('#history-position').textContent(), '90 / 90');
  await page.locator('#history-forward').click();
  assert.match(await page.locator('#history-count').textContent(), /41–80/);
  await page.locator('#history-slider').fill('12');
  assert.equal(await page.locator('#history-body tr').count(), 12);
  await page.locator('#history-speed').selectOption('2');
  await page.locator('#history-play').click();
  await page.waitForFunction(() => Number(document.getElementById('history-slider').value) > 12);
  await page.locator('#history-play').click();
  assert.equal(await page.locator('#history-play').textContent(), '播放');
  const [download] = await Promise.all([page.waitForEvent('download'), page.locator('#history-csv').click()]);
  assert.match(download.suggestedFilename(), /^ADAUSDT-futures-1m-.*\.csv$/);
  for (const width of [1024, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 820 });
    const bounds = await page.evaluate(() => Object.fromEntries(['html', 'header', 'main', '#history'].map((selector) => {
      const el = document.querySelector(selector);
      return [selector, el.scrollWidth <= el.clientWidth];
    })));
    assert.deepEqual(bounds, { html: true, header: true, main: true, '#history': true }, `${width}px replay overflow`);
    assert.ok(await page.locator('#history-form').evaluate((node) => node.scrollWidth <= node.clientWidth));
  }
  await page.locator('#history-market').selectOption('spot');
  await page.locator('#history-query').click();
  await page.locator('#history-body tr').first().getByText('100.3', { exact: true }).waitFor();
  if (stdout.includes('parquet')) {
    await page.locator('#history-market').selectOption('futures');
    await page.locator('#history-source').selectOption('events');
    await page.locator('#history-kind').selectOption('aggTrade');
    await page.locator('#history-query').click();
    await page.locator('#history-body summary').click();
    await page.locator('#history-body pre').getByText(/100\.275/).waitFor();
    assert.ok(await page.locator('#history-chart').isHidden());
  }
  assert.deepEqual(errors, []);
});

test('AI research: empty ledger, no invented performance, access confirmation and one-time secret',
  {timeout:25000}, async context => {
    const {page,url} = await dashboard(context);
    const errors = [], changes = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', req => {
      if (req.method() === 'POST' && req.url().endsWith('/api/ai/access')) changes.push(req.postDataJSON().action);
    });
    await page.goto(`${url}/#ai`);
    await page.locator('.ai-empty, #ai-error:not([hidden]), #error:not([hidden])').first().waitFor();
    assert.equal(await page.locator('#ai-error').innerText(), '');
    assert.equal(await page.locator('#error').innerText(), '');
    assert.match(await page.locator('#ai-stats').innerText(), /暂无样本/);
    assert.match(await page.locator('.ai-empty').innerText(), /\$marketdatahub-analyst/);
    await fitDesk(page, '#ai');
    await page.locator('#ai-settings').click();
    page.once('dialog', dialog => dialog.dismiss());
    await page.locator('#ai-rotate').click();
    assert.deepEqual(changes, []);
    page.on('dialog', dialog => dialog.accept());
    await page.locator('#ai-rotate').click();
    await page.locator('#ai-token').waitFor();
    assert.ok(await page.locator('#ai-token').evaluate(input => /^mdh_[A-Za-z0-9_-]{43}$/.test(input.value)));
    await page.keyboard.press('Escape');
    await page.locator('#ai-access').waitFor({state:'hidden'});
    assert.equal(await page.locator('#ai-token').inputValue(), '');
    assert.ok(await page.evaluate(() => !JSON.stringify([localStorage,sessionStorage]).includes('mdh_')));
    await page.locator('#ai-settings').click();
    await page.locator('#ai-revoke').click();
    await page.locator('#ai-revoke').waitFor({state:'hidden'});
    assert.deepEqual(changes, ['rotate','revoke']);
    assert.deepEqual(errors, []);
  });

test('AI research: report filtering, frozen evidence, chart cutoffs, navigation and mobile layout',
  {timeout:30000}, async context => {
    const {page,url,directory} = await dashboard(context);
    await seedResearch(directory);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const end = Math.floor(Date.now()/300000)*300000, anchor = end-4200000, due = anchor+3900000;
    const report = {id:1, symbol:'CLOUSDT', asOf:anchor+1000, publishedAt:anchor+5000, price:105, due,
      direction:'上涨',confidence:64,lower:104,upper:106.006,author:'Codex',headline:'复盘 <img src=x> 的误判',
      thesis:'多方证据尚未得到确认',counter:'持仓回落',invalidation:'支撑失效',risk:'成交稀疏',
      levels:[{label:'支撑1',price:104},{label:'阻力1',price:106}],
      evidence:{stage:'整理',oiChange1h:-0.5,net1h:null,bull:['价格反弹'],bear:['合约流出'],warnings:['盘口缺失'],
        frames:[{frame:'5m',bias:'中性',close:105,atr14:5,rsi14:55,ema9:102,ema21:110}]},
      backtest:{strategy:'趋势跟踪',frame:'5m',trainTrades:32,testTrades:15,netPct:-1.2,drawdownPct:2,winPct:40,
        from:anchor-86400000,to:anchor,fee:4,slippage:2,hold:12,oos:30,warnings:[]},
      result:{state:'wrong',close:105,actual:'震荡',returnPct:0,verifiedAt:due+10000}};
    const latest = {...report,id:2,asOf:end+1000,publishedAt:end+5000,due:end+3900000,
      headline:'最新研究',result:{state:'pending',close:null,actual:null,verifiedAt:null,returnPct:null},backtest:null};
    let failNextPage = false;
    await page.route('**/api/ai/reports**', async route => {
      const query = new URL(route.request().url()).searchParams;
      if (failNextPage) {
        failNextPage = false;
        return route.fulfill({status:503});
      }
      if (query.get('id')) return route.fulfill({json:report});
      const older = query.has('errors') || query.has('before');
      await route.fulfill({json:{items:[older ? report : latest], next:older ? null : 2, now:Date.now()}});
    });
    const sample = {correct:0,total:1,accuracyPct:0};
    await page.route('**/api/ai/evaluation**', route => route.fulfill({json:{issued:2,pending:1,unverified:0,
      ...sample,byDirection:[{direction:'上涨',...sample}],nonOverlapping:sample}}));
    await page.goto(url);
    await page.locator('#ai-brief').getByText('最新研究').waitFor();
    await page.locator('#ai-brief').click();
    await page.locator('.ai-article[data-id="2"]').waitFor();
    assert.equal(await page.locator('#ai-symbol').inputValue(),'CLOUSDT');
    assert.doesNotMatch(await page.locator('#ai-symbol').textContent(), /\[object Object\]/);
    await page.locator('#ai-more').click();
    await page.locator('.ai-article[data-id="1"]').waitFor();
    failNextPage = true;
    await page.locator('#ai-newer').click();
    await page.locator('#ai-error:not([hidden])').waitFor();
    assert.ok(await page.locator('.ai-article[data-id="1"]').isVisible());
    await page.locator('#ai-newer').click();
    await page.locator('.ai-article[data-id="2"]').waitFor();
    assert.ok(await page.locator('#ai-newer').isHidden());
    await page.locator('#ai-wrong').click();
    await page.locator('.ai-article[data-id="1"]').waitFor();
    assert.match(await page.locator('#ai-report').innerText(), /上涨 → 震荡/);
    await page.getByText('核验规则与未舍入价格').click();
    assert.match(await page.locator('#ai-report').innerText(), /严格高于 106\.006/);
    assert.match(await page.locator('#ai-report').innerText(), /训练 32 笔 \/ 样本外 15 笔/);
    assert.match(await page.locator('#ai-report').innerText(), /<img src=x>/);
    assert.equal(await page.locator('#ai-report img').count(), 0);
    await fitDesk(page, '#ai');
    for (const width of [1920,1621,1251,1121,661]) {
      await page.setViewportSize({width,height:900});
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}px overflow`);
    }
    await page.setViewportSize({width:1440,height:900});
    await page.getByRole('button',{name:'回看快照'}).click();
    await page.locator(`#terminal-analysis[data-ready="${anchor}"]`).waitFor();
    assert.match(await page.locator('#ai-brief-body').innerText(), /快照回看.*K 线截至.*支撑1/);
    assert.doesNotMatch(await page.locator('#ai-brief-body').innerText(), /错判/);
    await page.locator('#chart').press('ArrowLeft');
    assert.ok(await page.locator('#ai-brief').isHidden());
    await page.locator('#chart').press('ArrowRight');
    await page.locator('#ai-brief').click();
    await page.locator('.ai-article[data-id="1"]').waitFor();
    await page.getByRole('button',{name:'回看到期'}).click();
    await page.locator(`#terminal-analysis[data-ready="${due}"]`).waitFor();
    assert.match(await page.locator('#ai-brief-body').innerText(), /到期回看/);
    await page.locator('#desk-resume').click();
    await page.locator('#ai-brief').getByText('最新研究').waitFor();
    assert.deepEqual(errors, []);
  });

test('AI research: real published snapshot, on-demand audit, missing close and report copy',
  {timeout:25000}, async context => {
    const {page,url,directory} = await dashboard(context);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await execFileAsync('python3',['-B','-c',`
import sys
from pathlib import Path
sys.path.insert(0, 'tests')
import ai_market, ai_reports, storage
from test_ai_market import MarketResearch, NOW, SYMBOL
root = Path(sys.argv[1])
db = storage.database(root/'market.sqlite3', initialize=True)
with db:
    storage.add_watch(db, SYMBOL, NOW)
    storage.put(db, '', 'clock', NOW, dict(offset=0))
    storage.put(db, '', 'collector', NOW, dict(failed=[]))
    fixture = MarketResearch()
    fixture.db = db
    fixture.live()
drafts = ai_reports.Drafts()
snapshot = ai_market.query(db, root, 'snapshot', dict(symbol=SYMBOL), NOW)
ref = drafts.issue('snapshot', snapshot, NOW)
body = dict(author='Codex', snapshotId=ref, backtestId=None, headline='历史快照测试', thesis='主方向保持不变',
            counter='短线背离', invalidation='结构反转', risk='高波动')
ai_reports.publish(db, drafts, body, NOW)
db.close()
`,directory]);
    await page.addInitScript(() => {
      Object.defineProperty(navigator,'clipboard',{value:{writeText(text) { window.copied = text; }}});
    });
    await page.goto(`${url}/#ai`);
    await page.locator('.ai-lead').getByText('历史快照测试').waitFor();
    assert.match(await page.locator('#ai-report').innerText(), /到期缺证/);
    assert.match(await page.locator('#ai-stats').innerText(), /暂无样本/);
    await page.getByText('检查快照数据质量与原始分析').click();
    await page.getByText('原始分析 JSON').click();
    await page.locator('.ai-audit pre').waitFor();
    assert.match(await page.locator('.ai-audit pre').innerText(), /CLOUSDT/);
    await page.getByRole('button',{name:'复制报告'}).click();
    const copied = await page.evaluate(() => window.copied);
    assert.match(copied, /短线背离/);
    assert.doesNotMatch(copied, /复制报告|原始分析 JSON|回看快照/);
    await fitDesk(page, '#ai');
    assert.deepEqual(errors, []);
  });
