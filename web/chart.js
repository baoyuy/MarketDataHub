function marketChart() {
  const container = document.getElementById('chart');
  const note = document.getElementById('chart-note');
  const legend = document.getElementById('legend');
  const volume = document.getElementById('volume');
  const periods = [7, 25, 99];
  const library = window.LightweightCharts;
  let chart, prices, amounts, averages, seriesKey, priceFormat, palette;
  let bars = [], kind = 'candle', showAverages = true;
  let minMove, hoveredTime, displayedBar;

  function showNote(text) {
    note.textContent = text;
    note.hidden = !text;
    legend.hidden = volume.hidden = Boolean(text);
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
    document.getElementById('ma-values').replaceChildren(...periods.map((period, position) => {
      const part = document.createElement('span');
      const average = bar.means[position];
      part.textContent = `MA${period} ${average == null ? '—' : priceFormat(average)}`;
      return part;
    }));
    volume.textContent = `VOL  ${bar.volume.toLocaleString('en-US', { maximumFractionDigits: 3 })}`;
  }

  function draw(reset = false) {
    if (!bars.length || !library) return;
    const range = chart?.timeScale().getVisibleLogicalRange();
    chart?.remove();
    hoveredTime = null;
    const style = getComputedStyle(document.documentElement);
    const color = (key) => style.getPropertyValue(`--${key}`).trim();
    const narrow = container.clientWidth < 520;
    chart = library.createChart(container, {
      autoSize: true,
      layout: {
        background: { type: library.ColorType.Solid, color: color('panel') }, textColor: color('muted'),
        fontFamily: 'Arial, sans-serif', fontSize: narrow ? 10 : 12, attributionLogo: false
      },
      grid: { vertLines: { color: color('rule') }, horzLines: { color: color('rule') } },
      rightPriceScale: { borderVisible: false, entireTextOnly: true, scaleMargins: { top: narrow ? .09 : .19, bottom: .27 } },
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
    averages = ['amber', 'violet', 'blue'].map((tone) => chart.addSeries(library.LineSeries, {
      color: color(tone), lineWidth: 1, priceLineVisible: false, lastValueVisible: false,
      crosshairMarkerVisible: false, visible: showAverages
    }));
    amounts = chart.addSeries(library.HistogramSeries, {
      priceScaleId: 'volume', priceFormat: { type: 'volume' }, priceLineVisible: false, lastValueVisible: false
    });
    amounts.priceScale().applyOptions({ scaleMargins: { top: .83, bottom: .01 } });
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

  function volumePoint({time, open, close, volume}) {
    return {time, value: volume, color: (close >= open ? palette.up : palette.down) + '88'};
  }

  function setSeries() {
    prices.setData(bars.map(pricePoint));
    amounts.setData(bars.map(volumePoint));
    averages.forEach((line, index) => {
      line.setData(bars.slice(periods[index] - 1).map(({time, means}) => ({time, value: means[index]})));
    });
    inspect();
  }

  function updateBar(bar) {
    prices.update(pricePoint(bar));
    amounts.update(volumePoint(bar));
    averages.forEach((line, index) => {
      if (bar.means[index] != null) line.update({time: bar.time, value: bar.means[index]});
    });
  }

  function sameBar(bar, row) {
    return bar.time === row.openMs / 1000 && bar.open === Number(row.open) && bar.high === Number(row.high)
      && bar.low === Number(row.low) && bar.close === Number(row.close) && bar.volume === Number(row.volume);
  }

  function calculateBars(rows, start) {
    const next = bars.slice(0, start);
    const sums = periods.map((period) => next.slice(-period).reduce((sum, bar) => sum + bar.close, 0));
    for (let index = start; index < rows.length; index++) {
      const row = rows[index];
      const close = Number(row.close);
      const means = periods.map((period, position) => {
        sums[position] += close;
        if (index >= period) sums[position] -= next[index - period].close;
        return index + 1 >= period ? sums[position] / period : null;
      });
      next.push({
        time: row.openMs / 1000, open: Number(row.open), high: Number(row.high), low: Number(row.low),
        close, volume: Number(row.volume), means
      });
    }
    return next;
  }

  function update(key, candles, formatter, tickSize) {
    if (!library) return showNote('缺少图表资源，请检查前端依赖安装');
    if (!candles.length) {
      chart?.remove();
      chart = prices = amounts = averages = null;
      bars = [];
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
    if (formatChanged) {
      displayedBar = null;
      prices.applyOptions({priceFormat: {type: 'custom', formatter, minMove}});
    }
    let start = 0;
    while (!reset && start < bars.length && start < rows.length && sameBar(bars[start], rows[start])) start++;
    if (start === rows.length && start === bars.length) return inspect();
    const previous = bars;
    bars = calculateBars(rows, start);
    seriesKey = key;
    if (reset) return draw(true);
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

  document.getElementById('averages').addEventListener('click', (event) => {
    showAverages = !showAverages;
    event.currentTarget.setAttribute('aria-pressed', String(showAverages));
    document.getElementById('ma-values').hidden = !showAverages;
    averages?.forEach((line) => line.applyOptions({ visible: showAverages }));
  });
  document.querySelectorAll('[data-chart]').forEach((button) => button.addEventListener('click', () => {
    kind = button.dataset.chart;
    document.querySelectorAll('[data-chart]').forEach((item) => item.setAttribute('aria-pressed', String(item === button)));
    draw();
  }));
  return { update, showNote, draw };
}
