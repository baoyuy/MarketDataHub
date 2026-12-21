import assert from 'node:assert/strict';
import test from 'node:test';
import { chromium } from 'playwright-core';
import { calculateStudies } from '../web/technicals.js';

function candles(size, closeAt = (n) => n) {
  return Array.from({ length: size }, (_, i) => {
    const openMs = 60000 * i, close = closeAt(i + 1);
    return { openMs, closeMs: openMs + 59999, open: close, high: close + 1, low: close - 1, close, volume: i + 1 };
  });
}

test('chart studies: warm-up, sample windows, and matching the research EMA/Wilder/MACD convention', () => {
  const bars = calculateStudies(candles(100));
  for (const [key, period] of Object.entries({
    ma7: 7, ma25: 25, ma99: 99, ema9: 9, ema21: 21, middle: 20, upper: 20,
    lower: 20, rsi: 15, atr: 15, dif: 26, signal: 34, hist: 34, vol5: 5, vol10: 10
  })) {
    assert.equal(bars[period - 2][key], null, key);
    assert.ok(Number.isFinite(bars[period - 1][key]), key);
  }
  const last = bars.at(-1);
  assert.equal(last.ma99, 51);
  assert.equal(last.vol5, 98);
  assert.equal(last.vol10, 95.5);
  assert.equal(last.middle, 90.5);
  assert.equal(last.upper, 90.5 + 2 * Math.sqrt(33.25));
  assert.equal(last.lower, 90.5 - 2 * Math.sqrt(33.25));
  assert.equal(last.rsi, 100);
  assert.equal(last.atr, 2);
  // Reference from indicators.py::technicals on the same 100 rows.
  assert.ok(Math.abs(last.ema9 - 96.00000000101852) < 1e-10);
  assert.ok(Math.abs(last.ema21 - 90.00079822287492) < 1e-10);
  assert.ok(Math.abs(last.hist - 0.002887052758957509) < 1e-10);
});

test('chart studies: re-evaluating a live bar, wick and historical corrections do not accumulate', () => {
  const rows = candles(50);
  const initial = calculateStudies(rows);
  rows[49] = { ...rows[49], high: 53, volume: 130, close: 51 };
  const interim = calculateStudies(rows, initial, 49);
  assert.ok(interim[49].atr > initial[49].atr);
  rows[49] = { ...rows[49], high: 54, close: 52 };
  assert.deepEqual(calculateStudies(rows, interim, 49), calculateStudies(rows));
  rows[12] = { ...rows[12], low: 1, close: 1 };
  assert.deepEqual(calculateStudies(rows, interim, 12), calculateStudies(rows));
  assert.equal(initial[49].close, 50);
});

test('chart studies: flat prices, falling prices and gap isolation', () => {
  const flat = calculateStudies(candles(40, () => 100)).at(-1);
  assert.equal(flat.rsi, null);
  assert.equal(flat.lower, flat.upper);
  assert.equal(flat.hist, 0);
  assert.equal(calculateStudies(candles(40, (n) => 100 - n)).at(-1).rsi, 0);
  const rows = candles(80);
  rows.splice(40, 1);
  const bars = calculateStudies(rows);
  assert.equal(bars[40].count, 1);
  assert.equal(bars[40].hist, null);
  assert.deepEqual(bars.slice(40), calculateStudies(rows.slice(40)));
});

test('VWAP20 uses exchange turnover, resets across gaps and updates on turnover-only corrections', () => {
  const rows = candles(45, () => 100);
  for (const bar of rows) bar.quoteVolume = String(bar.volume * 99.5);
  const baseline = calculateStudies(rows);
  assert.equal(baseline[18].vwap, null);
  assert.equal(baseline[19].vwap, 99.5);
  rows[20].quoteVolume = 21 * 100.5;
  const changed = calculateStudies(rows, baseline, 20);
  assert.deepEqual(changed, calculateStudies(rows));
  assert.equal(changed[20].vwap, 99.5 + 21 / 230);
  assert.equal(changed[40].vwap, 99.5);
  rows.splice(21, 1);
  const gap = calculateStudies(rows);
  assert.equal(gap[39].vwap, null);
  assert.equal(gap[40].vwap, 99.5);
});

test('VWAP20 never fabricates turnover from closes or fills missing observations with zero', () => {
  const rows = candles(20, () => 100);
  assert.equal(calculateStudies(rows).at(-1).vwap, null);
  for (const bar of rows) bar.quoteVolume = bar.volume * 100;
  for (const invalid of [undefined, null, '', ' ', 0, 'NaN', true, -3, Infinity]) {
    rows[4].quoteVolume = invalid;
    assert.equal(calculateStudies(rows).at(-1).vwap, null);
  }
  rows[4].volume = rows[4].quoteVolume = 0;
  assert.equal(calculateStudies(rows).at(-1).vwap, 100);
  for (const row of rows) row.volume = row.quoteVolume = 0;
  assert.equal(calculateStudies(rows).at(-1).vwap, null);
});

test('chart: a closed candle can be inspected and pinned without a live tick or redraw moving the cursor',
  { timeout: 20000 }, async context => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    context.after(() => browser.close());
    const page = await browser.newPage({ viewport: {width: 900, height: 720}, offline: true });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setContent(`<article id="chart-panel" class="chart-panel"><button id="averages">MA</button>
      <div class="plot"><div id="chart"></div><div id="legend" class="legend"><div id="ohlc"></div>
      <div id="ma-values"></div></div><div id="volume"></div><div id="chart-note"></div></div></article>`);
    for (const name of ['styles', 'terminal', 'technicals']) await page.addStyleTag({path:`web/${name}.css`});
    for (const path of ['node_modules/lightweight-charts/dist/lightweight-charts.standalone.production.js',
      'web/technicals.js','web/chart.js']) await page.addScriptTag({path});
    const rows = candles(120, n => n+100).map(b => ({...b,quoteVolume:b.close*b.volume}));
    await page.evaluate(rows => {
      window.plot = marketChart();
      window.events = [];
      window.rows = rows;
      plot.onInspect((row, pinned) => events.push({row,pinned}));
      plot.levels({support:180,resistance:218});
      window.render = (key='BTCUSDT/1m') => plot.update(key,rows,x=>x.toFixed(2),.01,rows.at(-1).openMs);
      render();
    },rows);
    const canvas = page.locator('#chart');
    await canvas.locator('canvas').first().waitFor();
    const current = () => page.evaluate(() => events.at(-1));
    const point = {x:300, y:100};
    await canvas.hover({position:point});
    await page.locator('[data-cursor=hover]').waitFor();
    const hovered = await current();
    assert.equal(hovered.pinned,false);
    assert.deepEqual(hovered.row,rows.find(r => r.openMs === hovered.row.openMs));
    await page.mouse.move(10,640);
    assert.deepEqual(await current(),{row:null,pinned:false});
    await canvas.click({position:point});
    const pin = page.locator('.chart-cursor-pin');
    await pin.waitFor();
    const locked = await current();
    assert.equal(locked.pinned,true);
    assert.deepEqual(locked.row,hovered.row);
    const reading = await page.locator('#ohlc').textContent();
    await canvas.hover({position:{x:145,y:225}});
    await page.evaluate(() => {
      rows.at(-1).close -= .5;
      render();
      plot.levels({support:null,resistance:207});
      plot.draw();
    });
    await page.locator('[data-study=vwap]').click();
    await page.locator('[data-study=levels]').click();
    await page.locator('[data-study=macd]').click();
    assert.equal(await page.locator('#ohlc').textContent(),reading);
    assert.match(await page.locator('#overlay-values').textContent(),/VWAP20 \d/);
    assert.match(await page.locator('#study-values').textContent(),/MACD /);
    assert.ok(await page.locator('#volume').isVisible());
    assert.deepEqual(await current(),locked);
    await canvas.press('ArrowLeft');
    assert.equal((await current()).row.openMs,locked.row.openMs-60000);
    await canvas.press('Escape');
    assert.deepEqual(await current(),{row:null,pinned:false});
    await canvas.press('ArrowRight');
    await canvas.press('ArrowRight');
    assert.equal((await current()).row.openMs,rows.at(-2).openMs);
    await canvas.click({position:point});
    assert.deepEqual(await current(),{row:null,pinned:false});
    await canvas.click({position:point});
    await page.locator('#chart-resume').click();
    assert.deepEqual(await current(),{row:null,pinned:false});
    await canvas.click({position:point});
    await page.locator('[data-cursor=pinned]').waitFor();
    await page.evaluate(async point => {
      render('ETHUSDT/1m');
      await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
      // Linux Chrome emits mouseenter when the canvas under a stationary mouse is replaced.
      const rect = document.getElementById('chart').getBoundingClientRect();
      const clientX = rect.left+point.x, clientY = rect.top+point.y;
      const replacement = document.elementFromPoint(clientX,clientY);
      replacement.dispatchEvent(new MouseEvent('mouseenter',{clientX,clientY,view:window}));
    },point);
    assert.deepEqual(await current(),{row:null,pinned:false});
    assert.ok(await pin.isHidden());
    await canvas.hover({position:{x:point.x+14,y:point.y}});
    await page.locator('[data-cursor=hover]').waitFor();
    await page.mouse.move(10,640);
    const jump = await page.evaluate(() => {
      render('BTCUSDT/1m');
      const before = events.length;
      return [plot.pin(1), plot.pin(rows.at(-1).openMs), plot.pin(0), plot.pin(0), events.length-before];
    });
    assert.deepEqual(jump, [false, false, true, true, 2]);
    await pin.waitFor();
    assert.deepEqual(await current(), {row:rows[0], pinned:true});
    await page.evaluate(() => { rows[0].close += .25; render(); });
    assert.equal((await current()).row.close,rows[0].close+.25);
    assert.equal(await page.locator('#ohlc b').last().textContent(),(rows[0].close+.25).toFixed(2));
    await page.evaluate(() => { rows.splice(0,119); render(); });
    assert.deepEqual(await current(),{row:null,pinned:false});
    await canvas.press('ArrowLeft');
    assert.deepEqual(await current(),{row:null,pinned:false});
    assert.deepEqual(errors, []);
  });
