"""Linear USDT risk scenarios. Fees and slippage are per fill, funding per settlement."""

import argparse
import json
import math
from decimal import Decimal, ROUND_FLOOR


def walk(depth, quantity):
    """Use a single snapshot midpoint, including half-spread in each VWAP impact."""
    bid, ask = (float(depth[key][0][0]) for key in ('bids', 'asks'))
    if not 0 < bid < ask or not math.isfinite(ask) or not 0 < quantity < math.inf:
        raise ValueError('深度价格或数量异常')
    mid = (bid+ask)/2
    result = dict(mid=mid, quantity=quantity, probeUSDT=quantity*mid)
    for key, side, sign in [('asks', 'buy', 1), ('bids', 'sell', -1)]:
        previous, remaining, total = None, quantity, 0
        for row in depth[key]:
            price, size = map(float, row[:2])
            if (not 0 < price < math.inf or not 0 < size < math.inf or
                    previous is not None and sign*(price-previous) <= 0):
                raise ValueError('深度档位异常')
            previous = price
            fill = min(size, remaining)
            total += price*fill
            remaining -= fill
        full = remaining <= quantity*1e-12
        result[side+'Bps'] = max(0, sign*(total/quantity/mid-1)*10000) if full else None
        result[side+'FilledPct'] = round(100*(1-remaining/quantity), 2)
    return result


def evaluate(side, entry, stop, targets, budget=None, *, fee_bps=0, slippage_bps=0,
             exit_bps=None, funding_pct=0, settlements=0, step=None):
    numbers = [entry, stop, *targets] + [value for value in (budget, step) if value is not None]
    if not targets or not all(math.isfinite(number) and number > 0 for number in numbers):
        raise ValueError('价格、目标和风险预算必须是正数')
    exit_bps = slippage_bps if exit_bps is None else exit_bps
    if (not all(0 <= value < 10000 for value in (fee_bps, slippage_bps, exit_bps)) or
            not math.isfinite(funding_pct) or not isinstance(settlements, int) or settlements < 0):
        raise ValueError('请核对单边费率、滑点及结算参数')
    direction = {'long': 1, 'short': -1}[side]
    loss = direction * (entry-stop)
    gains = [direction * (target-entry) for target in targets]
    if loss <= 0 or min(gains) <= 0 or any(first >= second for first, second in zip(gains, gains[1:])):
        raise ValueError('请核对方向、入场、止损和由近到远的目标')
    funding = entry*max(0, direction*funding_pct)*settlements/100

    def costs(price):
        return (entry*(fee_bps+slippage_bps)+price*(fee_bps+exit_bps))/10000 + funding

    net_loss = loss+costs(stop)
    result = dict(side=side, entry=entry, stop=stop, stopPct=round(100*loss/entry, 4),
                  gross=[dict(price=target, movePct=round(100*gain/entry, 4), rewardRisk=round(gain/loss, 3))
                         for target, gain in zip(targets, gains)],
                  assumptions=dict(feeBpsPerSide=fee_bps, entrySlipBps=slippage_bps, exitSlipBps=exit_bps,
                                   ratePct=funding_pct, settlements=settlements, fundingDebitPerUnit=funding),
                  lossPerUnit=net_loss,
                  net=[dict(price=target, costPerUnit=costs(target), rewardRisk=(gain-costs(target))/net_loss)
                       for target, gain in zip(targets, gains)])
    if budget is not None:
        qty = budget/net_loss
        if step is not None:
            unit = Decimal(str(step))
            qty = float((Decimal(str(qty))/unit).to_integral_value(rounding=ROUND_FLOOR)*unit)
        result.update(riskUSDT=budget, quantityBeforeCosts=budget/loss, notionalUSDT=budget*entry/loss,
                      quantityAfterCosts=qty, netNotionalUSDT=qty*entry, estimatedLossUSDT=qty*net_loss)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('side', choices=['long', 'short'])
    parser.add_argument('entry', type=float)
    parser.add_argument('stop', type=float)
    parser.add_argument('targets', type=float, nargs='+')
    parser.add_argument('--budget', type=float)
    parser.add_argument('--fee-bps', type=float, default=0)
    parser.add_argument('--slippage-bps', type=float, default=0)
    parser.add_argument('--exit-bps', type=float)
    parser.add_argument('--funding-pct', type=float, default=0)
    parser.add_argument('--settlements', type=int, default=0)
    parser.add_argument('--step', type=float)
    try:
        print(json.dumps(evaluate(**vars(parser.parse_args())), allow_nan=False))
    except ValueError as error:
        parser.error(str(error))
