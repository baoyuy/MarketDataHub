import assert from 'node:assert/strict';
import test from 'node:test';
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
