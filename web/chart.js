function marketChart() {
  const container = document.getElementById('chart');
  const note = document.getElementById('chart-note');
  const legend = document.getElementById('legend');
  const volume = document.getElementById('volume');
  const library = window.LightweightCharts;
  const overlays = {
    ma: [['ma7', 'MA7', 'amber'], ['ma25', 'MA25', 'violet'], ['ma99', 'MA99', 'blue']],
    ema: [['ema9', 'EMA9', 'accent'], ['ema21', 'EMA21', 'down']],
    boll: [['upper', '上轨', 'blue'], ['middle', 'BOLL20', 'secondary'], ['lower', '下轨', 'blue']]
  };
  const studies = {
    volume: [['volume', 'VOL'], ['vol5', 'MA5', 'amber'], ['vol10', 'MA10', 'violet']],
    macd: [['hist', 'MACD'], ['dif', 'DIF', 'amber'], ['signal', 'DEA', 'blue']],
    rsi: [['rsi', 'RSI14', 'violet']],
    atr: [['atr', 'ATR14', 'blue']]
  };
  const active = new Set(['ma']);
  let chart, prices, seriesKey, priceFormat, palette;
  let bars = [], kind = 'candle', study = 'volume', lines = [];
  let minMove, hoveredTime, displayedBar;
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
    ['boll', 'BOLL', '布林带 · 20 周期 ± 2 倍标准差']
  ]), controls('副图', [
    ['volume', 'VOL', '成交量与均量线 · 5 / 10'], ['macd', 'MACD', '异同移动平均线 · 12 / 26 / 9，柱值为 DIF − DEA'],
    ['rsi', 'RSI', '相对强弱指数 · 14'], ['atr', 'ATR', '平均真实波幅 · 14']
  ]));
  plot.before(bar);

  function showNote(text) {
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
    const hovered = hoveredTime != null && bars.find((bar) => bar.time === hoveredTime);
    const bar = hovered || bars.at(-1);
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
    overlayValues.replaceChildren(...['ema', 'boll'].filter((key) => active.has(key))
      .flatMap((key) => overlays[key].map(priceReading)));
    volume.hidden = study !== 'volume';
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
    hoveredTime = displayedBar = null;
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
      grid: { vertLines: { color: color('rule') }, horzLines: { color: color('rule') } },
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
        mode: library.CrosshairMode.Normal,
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

    // A true second pane shares the chart's timeline, crosshair and zoom while
    // keeping the oscillator scale independent from the quote price.
    const price = study === 'volume' ? { type: 'volume' } : {
      type: 'custom', formatter: studyFormat, minMove: study === 'rsi' ? .01 : minMove / 100
    };
    for (const [field, , tone] of studies[study]) {
      const series = tone
        ? chart.addSeries(library.LineSeries, { ...quiet, color: color(tone), lineWidth: 1, priceFormat: price }, 1)
        : chart.addSeries(library.HistogramSeries, { ...quiet, priceFormat: price }, 1);
      if (field === 'rsi') {
        series.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) });
        for (const level of [30, 70]) series.createPriceLine({
          price: level, color: color('muted'), lineWidth: 1, lineStyle: library.LineStyle.Dashed, axisLabelVisible: false
        });
      }
      lines.push({ field, series });
    }
    chart.panes()[0].setStretchFactor(3);
    chart.panes()[1].setStretchFactor(1);
    chart.subscribeCrosshairMove((point) => {
      hoveredTime = point.time;
      inspect();
    });
    palette = { up: color('up'), down: color('down') };
    setSeries();
    const visible = Math.max(26, Math.min(130, Math.round(container.clientWidth / 9.6)));
    chart.timeScale().setVisibleLogicalRange(!reset && range ? range : {
      from: Math.max(0, bars.length - visible), to: bars.length + 3
    });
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
      && bar.closeMs === row.closeMs;
  }

  function update(key, candles, formatter, tickSize) {
    if (!library) return showNote('缺少图表资源，请检查前端依赖安装');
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
  }

  document.querySelectorAll('[data-chart]').forEach((button) => button.addEventListener('click', () => {
    kind = button.dataset.chart;
    document.querySelectorAll('[data-chart]').forEach((item) => item.setAttribute('aria-pressed', String(item === button)));
    draw();
  }));
  return { update, showNote, draw };
}
