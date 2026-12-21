'use strict';

// Use actual quote turnover, never the bar's closing or typical price as a
// substitute. Older snapshots may carry volume without quote turnover.
function quoteAmount(value) {
  if (typeof value !== 'number' && !(typeof value === 'string' && value.trim())) return null;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

function rollingVWAP(bars, current, period) {
  if (current.count < period) return null;
  let turnover = 0, quantity = 0;
  for (let i = 0; i < period; i++) {
    const { volume, quoteVolume } = i ? bars[bars.length - i] : current;
    if (quoteVolume === null || !Number.isFinite(volume) || volume < 0 || (volume === 0) !== (quoteVolume === 0)) return null;
    turnover += quoteVolume;
    quantity += volume;
  }
  const vwap = turnover / quantity;
  return Number.isFinite(vwap) && vwap > 0 ? vwap : null;
}

// Treat every input bar (including the live bar) as a potential revision. Reuse
// only the unchanged prefix; never feed two revisions of the same bar into EMA.
function calculateStudies(rows, previous = [], start = 0) {
  const bars = previous.slice(0, start);
  for (let index = start; index < rows.length; index++) {
    const row = rows[index];
    const open = Number(row.open), close = Number(row.close), volume = Number(row.volume);
    const quoteVolume = quoteAmount(row.quoteVolume);
    const high = Number(row.high), low = Number(row.low);
    const before = bars[index - 1];
    // A missing interval cannot be silently counted as one price change.
    const prior = before && before.closeMs + 1 === row.openMs ? before : null;
    const count = (prior?.count ?? 0) + 1;
    function mean(period, field = 'close') {
      if (count < period) return null;
      let sum = field === 'close' ? close : volume;
      for (let i = 1; i < period; i++) sum += bars[index - i][field];
      return sum / period;
    }

    const middle = mean(20);
    const vwap = rollingVWAP(bars, { count, volume, quoteVolume }, 20);
    let upper = null, lower = null;
    if (middle !== null) {
      // Population deviation. Center first to preserve small changes at large prices.
      let squared = (close - middle) ** 2;
      for (let i = 1; i < 20; i++) squared += (bars[index - i].close - middle) ** 2;
      const width = 2 * Math.sqrt(squared / 20);
      upper = middle + width;
      lower = middle - width;
    }

    // Match indicators.py: EMA uses the first sample, Wilder the first 14 changes.
    function ema(key, period, value = close) {
      const seed = prior?.state[key] ?? value;
      return seed + (value - seed) * 2 / (period + 1);
    }
    function wilder(key, value) {
      if (!prior) return 0;
      const n = Math.min(count - 1, 14);
      return (prior.state[key] * (n - 1) + value) / n;
    }
    const last = prior?.close ?? close;
    const state = {
      ema9: ema('ema9', 9), ema21: ema('ema21', 21), fast: ema('fast', 12), slow: ema('slow', 26),
      gain: wilder('gain', Math.max(0, close - last)), loss: wilder('loss', Math.max(0, last - close)),
      atr: wilder('atr', Math.max(high, last) - Math.min(low, last))
    };
    const dif = state.fast - state.slow;
    state.signal = ema('signal', 9, dif);
    const movement = state.gain + state.loss;
    bars.push({
      time: row.openMs / 1000, openMs: row.openMs, closeMs: row.closeMs, open, high, low, close,
      volume, quoteVolume, vwap, count, state,
      ma7: mean(7), ma25: mean(25), ma99: mean(99), vol5: mean(5, 'volume'), vol10: mean(10, 'volume'),
      upper, middle, lower, ema9: count >= 9 ? state.ema9 : null, ema21: count >= 21 ? state.ema21 : null,
      dif: count >= 26 ? dif : null, signal: count >= 34 ? state.signal : null,
      hist: count >= 34 ? dif - state.signal : null,
      rsi: count >= 15 && movement > 0 ? 100 * state.gain / movement : null,
      atr: count >= 15 ? state.atr : null
    });
  }
  return bars;
}

if (typeof module !== 'undefined') module.exports = { calculateStudies };
