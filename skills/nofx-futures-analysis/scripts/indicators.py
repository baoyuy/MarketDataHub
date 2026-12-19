"""Summarize closed candles, taker flow and time-aligned futures positioning."""

import math
from datetime import datetime, timedelta, timezone

from futures_public import INTERVALS, RATIOS


BEIJING = timezone(timedelta(hours=8))
MINUTE = 60_000


def stamp(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, BEIJING).strftime('%m-%d %H:%M:%S')


def change(last, first):
    return round(100 * (float(last) / float(first) - 1), 4)


def ema(values, period):
    result = [values[0]]
    for value in values[1:]:
        result.append(result[-1] + (value - result[-1]) * 2 / (period + 1))
    return result


def wilder(values):
    mean = sum(values[:14]) / 14
    for value in values[14:]:
        mean = (mean * 13 + value) / 14
    return mean


def closed(rows, interval, now):
    duration = INTERVALS[interval] * MINUTE
    cutoff = now // duration * duration
    bars = [bar for bar in rows if bar[6] < cutoff]
    if len(bars) < 35:
        raise ValueError('已收盘 K 线不足或过期')
    return validate_bars(bars, duration, cutoff)


def validate_bars(bars, duration, cutoff):
    if not bars or bars[-1][6] != cutoff - 1:
        raise ValueError('已收盘 K 线不足或过期')
    for offset, bar in enumerate(reversed(bars), 1):
        if bar[0] != cutoff - offset * duration or bar[6] + 1 != bar[0] + duration:
            raise ValueError('K 线时间不连续')
        opening, high, low, close, volume = map(float, bar[1:6])
        quote, buy = float(bar[7]), float(bar[10])
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high
                and 0 <= buy <= quote and volume >= 0
                and all(map(math.isfinite, (opening, high, low, close, volume, quote, buy)))):
            raise ValueError('K 线价格或成交量异常')
    return bars


def technicals(bars):
    prices = [float(bar[4]) for bar in bars]
    changes = [last - first for first, last in zip(prices, prices[1:])]
    gains = wilder([max(0, move) for move in changes])
    losses = wilder([max(0, -move) for move in changes])
    ranges = [max(float(bar[2]), previous) - min(float(bar[3]), previous)
              for bar, previous in zip(bars[1:], prices)]
    macd = [fast - slow for fast, slow in zip(ema(prices, 12), ema(prices, 26))]
    hist = [value - signal for value, signal in zip(macd, ema(macd, 9))]
    atr = wilder(ranges)
    return dict(end=stamp(bars[-1][6]+1), close=prices[-1], pct=change(prices[-1], prices[-2]),
                ema9=ema(prices, 9)[-1], ema21=ema(prices, 21)[-1],
                rsi14=round(100*gains/(gains+losses), 2) if gains+losses else None,
                atr14=atr, atrPct=round(100*atr/prices[-1], 3), macdHist=hist[-3:])


def flow(bars):
    quote = sum(float(bar[7]) for bar in bars)
    quantity = sum(float(bar[5]) for bar in bars)
    buys = sum(float(bar[10]) for bar in bars)
    return dict(usdt=round(quote, 2), buyPct=round(100*buys/quote, 2) if quote else None,
                netUSDT=round(2*buys-quote, 2), vwap=quote/quantity if quantity else None,
                low=min(float(bar[3]) for bar in bars), high=max(float(bar[2]) for bar in bars))


def tape(bars):
    result = {f'{minutes}m': flow(bars[-minutes//5:]) for minutes in (5, 15, 30, 60, 90, 120, 240, 1440)
              if len(bars)*5 >= minutes}
    result['recent5m_end_OHLC'] = [[stamp(bar[6]+1)[6:], *map(float, bar[1:5])] for bar in bars[-12:]]
    return result


def history(rows, now, symbol):
    timeline = {}
    for row in rows:
        if row.get('symbol', symbol) != symbol:
            raise ValueError('合约不符')
        timestamp = row['timestamp']
        if timestamp % (5*MINUTE) or timestamp in timeline or timestamp > now:
            raise ValueError('统计时间无效')
        timeline[timestamp] = row
    if not timeline or now - max(timeline) > 15*MINUTE:
        raise ValueError('统计数据过期或缺失')
    return timeline


def positioning(rows, bars, now, symbol):
    timeline = history(rows, now, symbol)
    if any(not 0 < float(row['sumOpenInterest']) < math.inf for row in timeline.values()):
        raise ValueError('持仓时间序列含异常值')
    prices = {bar[6]+1: float(bar[4]) for bar in bars}
    end = max(timeline)
    latest = timeline[end]['sumOpenInterest']
    changes = {}
    for minutes in (15, 30, 60, 90, 120, 240, 1440):
        start = end - minutes*MINUTE
        if start in timeline and start in prices:
            changes[f'{minutes}m'] = dict(oiPct=change(latest, timeline[start]['sumOpenInterest']),
                                          pricePct=change(prices[end], prices[start]))
    return dict(end=stamp(end), oi=float(latest), price=prices[end], changes=changes)


def ratios(data, now, symbol):
    result = {}
    for name in (*RATIOS, 'takerlongshortRatio'):
        timeline = history(data[name], now, symbol)
        field = 'buySellRatio' if name == 'takerlongshortRatio' else 'longShortRatio'
        if any(not 0 <= float(row[field]) < math.inf for row in timeline.values()):
            raise ValueError('多空比异常')
        end = max(timeline)
        previous = timeline.get(end-60*MINUTE)
        result[name] = dict(timestamp=stamp(end), value=float(timeline[end][field]),
                            hourAgo=float(previous[field]) if previous else None)
    return result
