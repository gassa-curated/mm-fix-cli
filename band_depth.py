"""Exact cumulative depth targets, denominated in each market's quote asset."""
from fix_runtime import dec, ceil, floor, fmt

DEFAULT_BANDS = [
    {'percent': '0.1', 'bid_target': '10000', 'ask_target': '10000'},
    {'percent': '0.5', 'bid_target': '50000', 'ask_target': '50000'},
    {'percent': '2', 'bid_target': '100000', 'ask_target': '100000'},
]


def validate_bands(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 5:
        raise ValueError('Configure 1–5 cumulative depth bands')
    result, previous, targets = [], dec(0), {'bid_target': dec(0), 'ask_target': dec(0)}
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError('Each depth band must have percent, bid_target and ask_target')
        percent = dec(raw.get('percent', 0))
        if not previous < percent <= 20:
            raise ValueError('Band percentages must increase and stay within 20%')
        row = {'percent': fmt(percent)}
        for key in targets:
            target = dec(raw.get(key, 0))
            if not 0 < target <= 1000000000 or target < targets[key]:
                raise ValueError('Cumulative targets must be positive, nondecreasing and at most 1 billion')
            row[key], targets[key] = fmt(target), target
        result.append(row)
        previous = percent
    return result


def measure_depth(orders, owner, symbol, reference, bands, fresh=True):
    """Only acknowledged, still-open leaves of this exact job count."""
    live = [x for x in orders if x.get('owner') == owner and x.get('symbol') == symbol
            and x.get('status') in ('0', '1') and x.get('listed_open', True)
            and dec(x.get('leaves') or 0) > 0 and dec(x.get('price') or 0) > 0]
    rows = []
    for band in bands:
        row = dict(band)
        for side, name in [('1', 'bid'), ('2', 'ask')]:
            amount = dec(0)
            if reference is not None:
                distance = reference * dec(band['percent']) / 100
                lower, upper = (reference - distance, reference) if side == '1' else (reference, reference + distance)
                amount = sum((dec(x['price']) * dec(x['leaves']) for x in live
                              if x['side'] == side and lower <= dec(x['price']) <= upper), dec(0))
                row[name + '_lower'], row[name + '_upper'] = fmt(lower), fmt(upper)
            target = dec(band[name + '_target'])
            row[name + '_actual'] = fmt(amount)
            row[name + '_shortfall'] = fmt(max(dec(0), target - amount))
            row[name + '_met'] = bool(fresh and reference is not None and amount >= target)
        rows.append(row)
    return rows


def plan_quotes(market, reference, bands, bid=None, ask=None):
    """One incremental quote per band/side; merge coincident tick prices.

    Start halfway through each annulus to leave room for reference movement.
    Clamp only inside the band's legal passive ticks, never move the reference.
    """
    if reference <= 0:
        raise ValueError('Reference must be positive')
    result, previous_percent = {}, dec(0)
    for index, band in enumerate(bands):
        pct = dec(band['percent']) / 100
        center = (previous_percent + pct) / 2
        for side, target_key in [('buy', 'bid_target'), ('sell', 'ask_target')]:
            if side == 'buy':
                lower = ceil(reference * (1 - pct), market.tick)
                upper = ceil(reference, market.tick) - market.tick
                if ask is not None:
                    upper = min(upper, floor(ask - market.tick, market.tick))
                price = max(lower, min(upper, floor(reference * (1 - center), market.tick)))
            else:
                lower = floor(reference, market.tick) + market.tick
                upper = floor(reference * (1 + pct), market.tick)
                if bid is not None:
                    lower = max(lower, ceil(bid + market.tick, market.tick))
                price = max(lower, min(upper, ceil(reference * (1 + center), market.tick)))
            if lower > upper or price <= 0:
                opposite = ask if side == 'buy' else bid
                detail = f'tick {fmt(market.tick)}, external reference {fmt(reference)}'
                if opposite is not None:
                    detail += ', opposing Curated price ' + fmt(opposite)
                raise ValueError(f'{band["percent"]}% {side} band has no post-only tick inside its boundary ({detail})')
            covered = sum((dec(q['notional']) for q in result.values() if q['side'] == side), dec(0))
            missing = max(dec(0), dec(band[target_key]) - covered)
            if missing == 0:
                continue
            key = side, price
            old_quantity = dec(result.get(key, {}).get('quantity', 0))
            quantity = old_quantity + ceil(missing / price, market.lot)
            quantity = max(quantity, ceil(market.min_notional / price, market.lot))
            result[key] = dict(symbol=market.symbol, side=side, band_percent=band['percent'],
                               price=fmt(price), quantity=fmt(quantity), notional=fmt(price * quantity),
                               post_only=True, tif='gtc')
        previous_percent = pct
    return list(result.values())
