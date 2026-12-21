function marketChart() {
  const container = document.getElementById('chart');
  const note = document.getElementById('chart-note');
  const legend = document.getElementById('legend');
  const volume = document.getElementById('volume');
  const library = window.LightweightCharts;
  const overlays = {
    ma: [['ma7', 'MA7', 'amber'], ['ma25', 'MA25', 'violet'], ['ma99', 'MA99', 'blue']],
    ema: [['ema9', 'EMA9', 'accent'], ['ema21', 'EMA21', 'down']],
    boll: [['upper', '上轨', 'blue'], ['middle', 'BOLL20', 'secondary'], ['lower', '下轨', 'blue']],
    vwap: [['vwap', 'VWAP20', 'amber']],
    levels: []
  };
  const studies = {
    volume: [['volume', 'VOL'], ['vol5', 'MA5', 'amber'], ['vol10', 'MA10', 'violet']],
    macd: [['hist', 'MACD'], ['dif', 'DIF', 'amber'], ['signal', 'DEA', 'blue']],
    rsi: [['rsi', 'RSI14', 'violet']],
    atr: [['atr', 'ATR14', 'blue']]
  };
  const active = new Set(['ma', 'levels']);
  let chart, prices, seriesKey, priceFormat, palette;
  let bars = [], kind = 'candle', study = 'volume', lines = [];
  let minMove, liveOpen, displayedBar;
  let selected = null, pinned = false, listener;
  let references = {}, reportLevels = null, levelLines = [];
  const maValues = document.getElementById('ma-values');
  const overlayValues = document.createElement('div');
  const studyValues = document.createElement('div');
  const readings = document.createElement('div');
  overlayValues.id = 'overlay-values';
  studyValues.id = 'study-values';
  readings.className = 'study-readings';
  readings.hidden = true;
  legend.append(overlayValues);
  readings.append(volume, studyValues);
  const plot = container.closest('.plot');
  plot.append(readings);

  const pin = document.createElement('div');
  pin.className = 'chart-cursor-pin';
  pin.setAttribute('aria-hidden', 'true');
  const unpin = document.createElement('button');
  unpin.id = 'chart-resume';
  unpin.type = 'button';
  unpin.textContent = '解除锁定 ×';
  unpin.title = '恢复最新行情 (Esc)';
  unpin.onclick = resume;
  pin.hidden = unpin.hidden = true;
  container.append(pin, unpin);
  container.tabIndex = 0;
  container.setAttribute('role', 'group');
  container.setAttribute('aria-keyshortcuts', 'ArrowLeft ArrowRight Escape');
  container.setAttribute('aria-description', '悬停查看历史，点击或按左右箭头键锁定已收盘 K 线。再次点击或按 Esc 解除锁定。');
  legend.dataset.cursor = 'latest';

  // Replacing a canvas under a stationary pointer can fire mouseenter. Only
  // movement after the last reset can start a new hover; taps pin independently.
  let hoverArmed = false, pointerX, pointerY;
  container.addEventListener('pointermove', event => {
    if (event.clientX !== pointerX || event.clientY !== pointerY) hoverArmed = true;
    pointerX = event.clientX;
    pointerY = event.clientY;
  }, true);
  container.addEventListener('pointerleave', () => {
    hoverArmed = false;
    pointerX = pointerY = undefined;
  });

  function placePin() {
    const x = pinned && chart ? chart.timeScale().timeToCoordinate(selected.time) : null;
    pin.hidden = x === null || x < 0 || x > chart.timeScale().width();
    if (!pin.hidden) pin.style.left = `${Math.round(x)}px`;
  }

  function select(row, lock, force = false, revised = false) {
    const next = row && row.openMs !== liveOpen ? row : null;
    const fixed = Boolean(next && lock);
    if (!force && selected === next && pinned === fixed) return;
    selected = next;
    const toggle = pinned !== fixed;
    pinned = fixed;
    if (toggle) {
      unpin.hidden = !pinned;
      chart?.applyOptions({crosshair: {mode: pinned ? library.CrosshairMode.Hidden : library.CrosshairMode.Normal}});
    }
    if (toggle || pinned) placePin();
    legend.dataset.cursor = pinned ? 'pinned' : selected ? 'hover' : 'latest';
    inspect();
    if (!selected) listener?.(null, false);
    else {
      const {openMs, closeMs, open, high, low, close, volume, quoteVolume} = selected;
      listener?.({openMs, closeMs, open, high, low, close, volume, quoteVolume}, pinned, revised);
    }
  }

  function resume() {
    hoverArmed = false;
    select(null, false);
  }

  function reveal(index) {
    const scale = chart.timeScale();
    const range = scale.getVisibleLogicalRange();
    if (range && (index < range.from || index > range.to)) {
      const delta = index < range.from ? index - range.from - 2 : index - range.to + 2;
      scale.setVisibleLogicalRange({from:range.from+delta, to:range.to+delta});
    }
  }

  function pinTime(openMs) {
    if (!chart || !note.hidden || !Number.isSafeInteger(openMs) || openMs === liveOpen) return false;
    const index = bars.findIndex(b => b.openMs === openMs);
    if (index < 0) return false;
    const row = bars[index];
    select(row, true, true);
    // A history jump can arrive before the new chart has applied its initial viewport.
    requestAnimationFrame(() => {
      if (pinned && selected === row && bars[index] === row) reveal(index);
    });
    return true;
  }

  container.addEventListener('keydown', (event) => {
    if (!chart || !note.hidden || event.altKey || event.ctrlKey || event.metaKey || !['ArrowLeft','ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const last = bars.length - (bars.at(-1).openMs === liveOpen ? 2 : 1);
    if (last < 0) return;
    const current = selected ? bars.findIndex(b => b.time === selected.time) : last + 1;
    const index = Math.min(last, Math.max(0, current + (event.key === 'ArrowLeft' ? -1 : 1)));
    select(bars[index], true);
    reveal(index);
  });
  window.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !document.querySelector('dialog[open]')) resume();
  });

  function renderLevels() {
    if (!prices) return;
    for (const line of levelLines) prices.removePriceLine(line);
    levelLines = [];
    if (!active.has('levels')) return;
    const levels = reportLevels?.length ? reportLevels.map(item => [item.price, `AI · ${item.label}`, 'violet'])
      : [[references.support,'支撑','up'], [references.resistance,'压力','down']];
    for (const [price, title, tone] of levels) {
      if (!Number.isFinite(price) || price <= 0) continue;
      levelLines.push(prices.createPriceLine({price, title, color:palette[tone], lineWidth:1,
        lineStyle:library.LineStyle.Dotted, axisLabelVisible:true}));
    }
  }

  function levels(values) {
    const {support, resistance} = values || {};
    if (support === references.support && resistance === references.resistance) return;
    references = {support, resistance};
    renderLevels();
  }

  function aiLevels(values) {
    if (values === reportLevels) return;
    reportLevels = values;
    renderLevels();
  }

  function controls(label, choices) {
    const group = document.createElement('div');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', label);
    const caption = document.createElement('span');
    caption.textContent = label;
    group.append(caption);
    for (const [key, name, description] of choices) {
      const overlay = Object.hasOwn(overlays, key);
      const button = key === 'ma' ? document.getElementById('averages') : document.createElement('button');
      button.type = 'button';
      button.dataset.study = key;
      button.textContent = name;
      button.title = description;
      button.setAttribute('aria-pressed', String(overlay ? active.has(key) : key === study));
      button.addEventListener('click', () => {
        if (overlay) {
          if (active.has(key)) active.delete(key);
          else active.add(key);
          button.setAttribute('aria-pressed', String(active.has(key)));
          maValues.hidden = !active.has('ma');
          if (key === 'levels') return renderLevels();
        } else {
          if (key === study) return;
          study = key;
          for (const other of group.querySelectorAll('button')) other.setAttribute('aria-pressed', String(other === button));
        }
        draw();
      });
      group.append(button);
    }
    return group;
  }

  const bar = document.createElement('div');
  bar.className = 'study-bar';
  bar.append(controls('主图', [
    ['ma', 'MA', '移动平均线 · 7 / 25 / 99'], ['ema', 'EMA', '指数移动均线 · 9 / 21'],
    ['boll', 'BOLL', '布林带 · 20 周期 ± 2 倍标准差'],
    ['vwap', 'VWAP', '20 根连续 K 线的成交额 / 成交量，缺少成交额时留空'],
    ['levels', '支撑/压力', '显示或隐藏当前分析时点的支撑线与压力线，AI 报告回放时显示报告价位']
  ]), controls('副图', [
    ['volume', 'VOL', '仅成交量与均量线 · 5 / 10'], ['macd', 'MACD', '成交量 + 异同移动平均线 · 12 / 26 / 9，柱值为 DIF − DEA'],
    ['rsi', 'RSI', '成交量 + 相对强弱指数 · 14'], ['atr', 'ATR', '成交量 + 平均真实波幅 · 14']
  ]));
  plot.before(bar);

  function showNote(text) {
    if (text) {
      resume();
      levels(null);
    }
    note.textContent = text;
    note.hidden = !text;
    legend.hidden = readings.hidden = Boolean(text);
  }

  const volumeFormat = new Intl.NumberFormat('en-US', { maximumFractionDigits: 3 });
  const oscillatorFormat = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 5 });

  function studyFormat(value) {
    if (study === 'volume') return volumeFormat.format(value);
    if (study === 'rsi') return value.toFixed(2);
    return oscillatorFormat.format(value);
  }

  function reading([field, label, tone], bar, format) {
    const span = document.createElement('span');
    if (!tone) tone = bar[field] >= 0 ? 'up' : 'down';
    span.style.color = `var(--${tone})`;
    span.textContent = `${label} ${bar[field] == null ? '—' : format(bar[field])}`;
    return span;
  }

  function beijingTime(seconds) {
    return new Date((seconds + 8 * 3600) * 1000).toISOString();
  }

  function formatTime(seconds) {
    const iso = beijingTime(seconds);
    return `${iso.slice(/\/1[dw]$/.test(seriesKey) ? 0 : 5, 10)} ${iso.slice(11, 16)}`;
  }

  function inspect() {
    const bar = selected || bars.at(-1);
    if (!bar || bar === displayedBar) return;
    displayedBar = bar;
    const side = bar.close >= bar.open ? 'up' : 'down';
    const stamp = document.createElement('time');
    stamp.textContent = formatTime(bar.time);
    const labels = [['开', bar.open], ['高', bar.high], ['低', bar.low], ['收', bar.close]];
    const values = labels.map(([label, value]) => {
      const part = document.createElement('span');
      const amount = document.createElement('b');
      amount.className = side;
      amount.textContent = priceFormat(value);
      part.append(label, amount);
      return part;
    });
    document.getElementById('ohlc').replaceChildren(stamp, ...values);
    const priceReading = (line) => reading(line, bar, priceFormat);
    maValues.replaceChildren(...overlays.ma.map(priceReading));
    overlayValues.replaceChildren(...['ema', 'boll', 'vwap'].filter((key) => active.has(key))
      .flatMap((key) => overlays[key].map(priceReading)));
    volume.hidden = false;
    volume.textContent = `VOL ${volumeFormat.format(bar.volume)}`;
    studyValues.replaceChildren(...studies[study].filter(([field]) => field !== 'volume')
      .map((line) => reading(line, bar, studyFormat)));
    if (studies[study].every(([field]) => bar[field] == null)) {
      studyValues.append('等待足够的连续样本');
    }
  }

  function draw(reset = false) {
    if (!bars.length || !library) return;
    const range = chart?.timeScale().getVisibleLogicalRange();
    chart?.remove();
    displayedBar = null;
    levelLines = [];
    const style = getComputedStyle(document.documentElement);
    const color = (key) => style.getPropertyValue(`--${key}`).trim();
    const narrow = container.clientWidth < 520;
    chart = library.createChart(container, {
      autoSize: true,
      layout: {
        background: { type: library.ColorType.Solid, color: color('panel') }, textColor: color('muted'),
        fontFamily: 'Arial, sans-serif', fontSize: narrow ? 10 : 12, attributionLogo: false,
        panes: { separatorColor: color('line'), separatorHoverColor: color('muted') }
      },
      grid: { vertLines: { color: color('rule'), style:library.LineStyle.Dotted }, horzLines: { color: color('rule') } },
      rightPriceScale: { borderVisible: false, entireTextOnly: true, scaleMargins: { top: .09, bottom: .09 } },
      timeScale: {
        borderColor: color('line'), timeVisible: true, secondsVisible: false, rightOffset: 4,
        lockVisibleTimeRangeOnResize: true,
        tickMarkFormatter: (time, type) => {
          const iso = beijingTime(time);
          if (type === library.TickMarkType.Year) return iso.slice(0, 4);
          return type <= library.TickMarkType.DayOfMonth ? iso.slice(5, 10) : iso.slice(11, 16);
        }
      },
      localization: { locale: 'zh-CN', timeFormatter: (time) => formatTime(time) },
      handleScroll: { vertTouchDrag: false },
      crosshair: {
        mode: pinned ? library.CrosshairMode.Hidden : library.CrosshairMode.Normal,
        vertLine: { color: color('muted'), labelBackgroundColor: '#455365' },
        horzLine: { color: color('muted'), labelBackgroundColor: '#455365' }
      }
    });
    const candlesticks = kind === 'candle';
    const options = candlesticks ? {
      upColor: color('up'), downColor: color('down'), wickUpColor: color('up'),
      wickDownColor: color('down'), borderVisible: false
    } : {
      lineColor: color('accent'), lineWidth: 2, topColor: color('accent') + '40', bottomColor: color('accent') + '00'
    };
    prices = chart.addSeries(candlesticks ? library.CandlestickSeries : library.AreaSeries, {
      ...options, priceFormat: { type: 'custom', formatter: priceFormat, minMove },
      priceLineStyle: library.LineStyle.Dashed
    });
    lines = [];
    const quiet = { priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false };
    for (const name of active) {
      for (const [field, , tone] of overlays[name]) {
        const series = chart.addSeries(library.LineSeries, {
          ...quiet, color: color(tone), lineWidth: 1,
          lineStyle: name === 'boll' ? library.LineStyle.Dashed : library.LineStyle.Solid
        });
        lines.push({ field, series });
      }
    }

    // Volume and oscillators have independent scales but one clock and crosshair.
    const panes = study === 'volume' ? ['volume'] : ['volume', study];
    for (const [index, name] of panes.entries()) {
      const price = name === 'volume' ? { type: 'volume' } : {
        type: 'custom', formatter: studyFormat, minMove: name === 'rsi' ? .01 : minMove / 100
      };
      for (const [field, , tone] of studies[name]) {
        const series = tone
          ? chart.addSeries(library.LineSeries, { ...quiet, color: color(tone), lineWidth: 1, priceFormat: price }, index+1)
          : chart.addSeries(library.HistogramSeries, { ...quiet, priceFormat: price }, index+1);
        if (field === 'rsi') {
          series.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) });
          for (const level of [30, 70]) series.createPriceLine({
            price: level, color: color('muted'), lineWidth: 1, lineStyle: library.LineStyle.Dashed, axisLabelVisible: false
          });
        }
        lines.push({ field, series });
      }
    }
    chart.panes()[0].setStretchFactor(3.5);
    chart.panes()[1].setStretchFactor(panes.length === 1 ? 1 : .8);
    chart.panes()[2]?.setStretchFactor(1);
    chart.timeScale().subscribeVisibleLogicalRangeChange(placePin);
    chart.timeScale().subscribeSizeChange(placePin);
    chart.subscribeCrosshairMove((point) => {
      // Ignore crosshairs reprojected by the library after a live update.
      if (!pinned && note.hidden && (point.time == null || (hoverArmed && point.sourceEvent))) {
        select(bars.find(b => b.time === point.time), false);
      }
    });
    const togglePin = (point) => {
      if (pinned) return resume();
      if (note.hidden) select(bars.find(b => b.time === point.time), true);
    };
    chart.subscribeClick(togglePin);
    // The second tap of a quick pair is delivered as a double-click only.
    chart.subscribeDblClick(togglePin);
    palette = { up: color('up'), down: color('down'), violet: color('violet') };
    setSeries();
    renderLevels();
    const visible = Math.max(26, Math.min(130, Math.round(container.clientWidth / 9.6)));
    chart.timeScale().setVisibleLogicalRange(!reset && range ? range : {
      from: Math.max(0, bars.length - visible), to: bars.length + 3
    });
    placePin();
  }

  function pricePoint({time, open, high, low, close}) {
    return kind === 'candle' ? {time, open, high, low, close} : {time, value: close};
  }

  function studyPoint(bar, field) {
    const value = bar[field];
    if (value == null) return { time: bar.time };
    const point = { time: bar.time, value };
    if (field === 'volume' || field === 'hist') {
      const positive = field === 'volume' ? bar.close >= bar.open : value >= 0;
      point.color = (positive ? palette.up : palette.down) + 'a8';
    }
    return point;
  }

  function setSeries() {
    prices.setData(bars.map(pricePoint));
    for (const { field, series } of lines) series.setData(bars.map((bar) => studyPoint(bar, field)));
    inspect();
  }

  function updateBar(bar) {
    prices.update(pricePoint(bar));
    for (const { field, series } of lines) series.update(studyPoint(bar, field));
  }

  function sameBar(bar, row) {
    return bar.time === row.openMs / 1000 && bar.open === Number(row.open) && bar.high === Number(row.high)
      && bar.low === Number(row.low) && bar.close === Number(row.close) && bar.volume === Number(row.volume)
      && bar.closeMs === row.closeMs && bar.quoteVolume === quoteAmount(row.quoteVolume);
  }

  function update(key, candles, formatter, tickSize, liveOpenMs) {
    if (!library) return showNote('缺少图表资源，请检查前端依赖安装');
    if (key !== seriesKey) resume();
    liveOpen = liveOpenMs;
    if (!candles.length) {
      chart?.remove();
      chart = prices = null;
      bars = []; lines = [];
      return showNote('当前周期暂无 K 线');
    }
    showNote('');
    const rows = [...new Map(candles.map((row) => [Number(row.openMs), row])).values()]
      .sort((left, right) => left.openMs - right.openMs);
    const reset = !chart || key !== seriesKey;
    const tick = Number(tickSize) > 0 ? Number(tickSize) : 1e-8;
    const formatChanged = !reset && (tick !== minMove || formatter(1) !== priceFormat(1));
    minMove = tick;
    priceFormat = formatter;
    let start = 0;
    while (!reset && start < bars.length && start < rows.length && sameBar(bars[start], rows[start])) start++;
    if (!formatChanged && start === rows.length && start === bars.length) return inspect();
    const previous = bars;
    bars = calculateStudies(rows, previous, start);
    seriesKey = key;
    // A corrected close (or a corrected indicator input before it) replaces the cached bar object.
    if (selected) {
      const next = bars.find(b => b.openMs === selected.openMs);
      if (next !== selected || next.openMs === liveOpen) select(next, pinned, true, true);
    }
    if (reset || formatChanged) return draw(reset);
    const last = previous.length - 1;
    if (start >= last && bars.length <= previous.length + 1 && bars[last]?.time === previous[last].time) {
      for (let index = start; index < bars.length; index++) updateBar(bars[index]);
      return inspect();
    }
    const scale = chart.timeScale();
    const range = scale.getVisibleLogicalRange();
    setSeries();
    if (range && range.to < last) {
      const anchor = Math.max(0, Math.round(range.to));
      const index = bars.findIndex((bar) => bar.time === previous[anchor].time);
      const shift = index - anchor;
      if (index >= 0 && scale.getVisibleLogicalRange()?.to !== range.to + shift) {
        scale.setVisibleLogicalRange({from: range.from + shift, to: range.to + shift});
      }
    }
    placePin();
  }

  document.querySelectorAll('[data-chart]').forEach((button) => button.addEventListener('click', () => {
    kind = button.dataset.chart;
    document.querySelectorAll('[data-chart]').forEach((item) => item.setAttribute('aria-pressed', String(item === button)));
    draw();
  }));
  return { update, showNote, draw, levels, aiLevels, resume, pin:pinTime, onInspect(fn) { listener = fn; } };
}
