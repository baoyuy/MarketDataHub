function marketChart() {
  const container = document.getElementById('chart');
  const note = document.getElementById('chart-note');
  const legend = document.getElementById('legend');
  const volume = document.getElementById('volume');
  const periods = [7, 25, 99];
  const library = window.LightweightCharts;
  let chart, prices, amounts, averages, seriesKey, priceFormat, palette;
  let bars = [], kind = 'candle', showAverages = true;

  function showNote(text) {
    note.textContent = text;
    note.hidden = !text;
    legend.hidden = volume.hidden = Boolean(text);
  }

  function formatTime(seconds, date = true) {
    const iso = new Date((seconds + 8 * 3600) * 1000).toISOString();
    return date ? `${iso.slice(5, 10)} ${iso.slice(11, 16)}` : iso.slice(11, 16);
  }

  function inspect(index) {
    const bar = bars[index] || bars.at(-1);
    if (!bar) return;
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
        tickMarkFormatter: (time, type) => type <= library.TickMarkType.DayOfMonth
          ? formatTime(time).slice(0, 5) : formatTime(time, false)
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
      ...options, priceFormat: { type: 'custom', formatter: priceFormat, minMove: 1e-8 },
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
    chart.subscribeCrosshairMove((point) => inspect(point.time == null ? -1 : point.logical));
    palette = { up: color('up'), down: color('down') };
    setSeries();
    const visible = Math.max(26, Math.min(130, Math.round(container.clientWidth / 9.6)));
    chart.timeScale().setVisibleLogicalRange(!reset && range ? range : {
      from: Math.max(0, bars.length - visible), to: bars.length + 3
    });
  }

  function setSeries() {
    prices.setData(kind === 'candle' ? bars : bars.map(({time, close}) => ({time, value: close})));
    amounts.setData(bars.map(({time, open, close, volume}) => ({
      time, value: volume, color: (close >= open ? palette.up : palette.down) + '88'
    })));
    averages.forEach((line, index) => {
      line.setData(bars.slice(periods[index] - 1).map(({time, means}) => ({time, value: means[index]})));
    });
    inspect(-1);
  }

  function update(key, candles, formatter) {
    if (!library) return showNote('缺少图表资源，请检查前端依赖安装');
    if (!candles.length) return showNote('当前周期暂无已收盘的 K 线');
    showNote('');
    if (key === seriesKey && bars.at(-1)?.time === candles.at(-1).openMs / 1000 &&
        candles.length === bars.length && bars.at(-1).close === Number(candles.at(-1).close)) return;
    priceFormat = formatter;
    const sums = periods.map(() => 0);
    bars = candles.map((row, index) => {
      const means = periods.map((period, position) => {
        sums[position] += Number(row.close);
        if (index >= period) sums[position] -= Number(candles[index - period].close);
        return index + 1 >= period ? sums[position] / period : null;
      });
      return {
        time: row.openMs / 1000, open: Number(row.open), high: Number(row.high), low: Number(row.low),
        close: Number(row.close), volume: Number(row.volume), means
      };
    });
    if (chart && key === seriesKey) setSeries();
    else draw(true);
    seriesKey = key;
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
