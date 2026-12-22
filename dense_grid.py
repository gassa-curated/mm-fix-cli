"""Compact, exact every-tick grids around an external reference price.

A segment is an inclusive range of integer tick indices with one fixed,
lot-rounded quantity at every index. There are at most two segments per band;
counting and funding a million-order grid never constructs a million orders.
"""
from dataclasses import dataclass
from itertools import zip_longest

from band_depth import validate_bands
from fix_runtime import dec, ceil, floor, fmt


@dataclass
class GridSegment:
    side: str
    first: int
    last: int
    quantity: object
    band_percent: str
    tick: object

    @property
    def count(self):
        return self.last - self.first + 1

    @property
    def price_sum(self):
        return self.tick * (self.first + self.last) * self.count / 2

    @property
    def notional(self):
        return self.quantity * self.price_sum


class GridPlan:
    def __init__(self, market, reference, bands, segments, full_bounds):
        self.market = market
        self.reference = reference
        self.segments = tuple(segments)
        self.count = sum(s.count for s in segments)
        self.required_base = sum((s.quantity * s.count for s in segments if s.side == 'sell'), dec(0))
        self.required_quote = sum((s.notional for s in segments if s.side == 'buy'), dec(0))
        self.bid_notional = self.required_quote
        self.ask_notional = sum((s.notional for s in segments if s.side == 'sell'), dec(0))
        self.bands = []
        for index, band in enumerate(bands):
            row = dict(band)
            for side, label in [('buy', 'bid'), ('sell', 'ask')]:
                lo, hi = full_bounds[index][side]
                full_count = max(0, hi - lo + 1)
                eligible = [s for s in segments if s.side == side and lo <= s.first <= s.last <= hi]
                count = sum(s.count for s in eligible)
                actual = sum((s.notional for s in eligible), dec(0))
                target = dec(band[label + '_target'])
                blocked = full_count - count
                reason = ''
                if not full_count:
                    reason = 'No native price tick exists strictly on this side inside the band'
                elif not count:
                    reason = 'The opposing book blocks every post-only price tick inside the band'
                elif blocked:
                    reason = str(blocked) + ' price ticks are blocked by the opposing book'
                row.update({label + '_actual': fmt(actual), label + '_shortfall': fmt(max(dec(0), target - actual)),
                            label + '_met': actual >= target, label + '_full_ticks': full_count,
                            label + '_feasible_ticks': count, label + '_blocked_ticks': blocked,
                            label + '_blocked_reason': reason, label + '_lower': fmt(market.tick * lo),
                            label + '_upper': fmt(market.tick * hi)})
            self.bands.append(row)
        self.full_count = self.bands[-1]['bid_full_ticks'] + self.bands[-1]['ask_full_ticks']
        self.all_targets_met = all(b['bid_met'] and b['ask_met'] for b in self.bands)
        self.full_coverage = self.count == self.full_count

    def _quote(self, segment, index):
        price = self.market.tick * index
        return dict(symbol=self.market.symbol, side=segment.side, band_percent=segment.band_percent,
                    price=fmt(price), quantity=fmt(segment.quantity), notional=fmt(price * segment.quantity),
                    post_only=True, tif='gtc')

    def quote_at(self, side, price):
        """Return the desired order for an exact legal tick, else None."""
        side = {'1': 'buy', '2': 'sell'}.get(side, side)
        price = dec(price)
        index = price / self.market.tick
        if index != index.to_integral_value():
            return None
        index = int(index)
        for segment in self.segments:
            if segment.side == side and segment.first <= index <= segment.last:
                return self._quote(segment, index)
        return None

    def _side_quotes(self, side, frontier=None):
        boundary = None
        if frontier is not None:
            frontier = dec(frontier)
            boundary = (int(ceil(frontier, self.market.tick) / self.market.tick) - 1 if side == 'buy'
                        else int(floor(frontier, self.market.tick) / self.market.tick) + 1)
        for segment in self.segments:
            if segment.side != side:
                continue
            if side == 'buy':
                last = segment.last if boundary is None else min(segment.last, boundary)
                indices = range(last, segment.first - 1, -1)
            else:
                first = segment.first if boundary is None else max(segment.first, boundary)
                indices = range(first, segment.last + 1)
            for index in indices:
                yield self._quote(segment, index)

    def iter_quotes(self):
        """Yield closest ticks first on each side, alternating buy and sell."""
        return self.iter_quotes_after({})

    def iter_quotes_after(self, frontiers):
        """Continue outward beyond each side's last constructed price.

        Buy prices are strictly below their buy frontier; sell prices strictly
        above their sell frontier. An absent/None frontier starts at the nearest
        legal tick. Segment boundaries are clipped arithmetically, so even a
        distant frontier requires no iteration over previously built ticks.
        Repriced ticks newly exposed inside a frontier belong to the caller's
        separate gap-repair pass, not this outward construction iterator.
        """
        for buy, sell in zip_longest(self._side_quotes('buy', frontiers.get('buy')),
                                   self._side_quotes('sell', frontiers.get('sell'))):
            if buy is not None:
                yield buy
            if sell is not None:
                yield sell


def build_grid(market, reference, bands, bid=None, ask=None):
    """Plan every passive native tick, with exact cumulative notional targets.

    Targets are minima, not caps. Every tick receives at least one lot and its
    exchange minimum notional. That requirement can cost more than the target.
    No quote is placed exactly at the reference on either side, preventing an
    exact-grid midpoint from creating a crossing buy/sell pair.

    A zero-tick inner band stays unmet but does not suppress feasible outer
    bands. When a later band adds no new ticks, its extra target is spread as a
    common lot-rounded quantity increment over all existing ticks on that side.
    """
    reference, tick, lot = dec(reference), dec(market.tick), dec(market.lot)
    minimum = dec(market.min_notional)
    if reference <= 0 or tick <= 0 or lot <= 0 or minimum < 0:
        raise ValueError('Reference, tick and lot must be positive; minimum notional must be nonnegative')
    bid, ask = dec(bid) if bid is not None else None, dec(ask) if ask is not None else None
    if bid is not None and bid <= 0 or ask is not None and ask <= 0:
        raise ValueError('Opposing book prices must be positive')
    bands = validate_bands(bands)
    center_buy = int(ceil(reference, tick) / tick) - 1
    center_sell = int(floor(reference, tick) / tick) + 1
    passive_buy = int(ceil(ask, tick) / tick) - 1 if ask is not None else center_buy
    passive_sell = int(floor(bid, tick) / tick) + 1 if bid is not None else center_sell
    previous = {'buy': center_buy + 1, 'sell': center_sell - 1}
    segments, full_bounds = [], []
    for band in bands:
        percent = dec(band['percent']) / 100
        bounds = {'buy': (max(1, int(ceil(reference * (1-percent), tick) / tick)), center_buy),
                  'sell': (center_sell, int(floor(reference * (1+percent), tick) / tick))}
        full_bounds.append(bounds)
        for side, target_name in [('buy', 'bid_target'), ('sell', 'ask_target')]:
            lo, hi = bounds[side]
            if side == 'buy':
                first, last = lo, min(previous[side] - 1, passive_buy)
                previous[side] = lo
            else:
                first, last = max(previous[side] + 1, passive_sell), hi
                previous[side] = hi
            existing = [s for s in segments if s.side == side]
            covered = sum((s.notional for s in existing), dec(0))
            missing = max(dec(0), dec(band[target_name]) - covered)
            if first <= last:
                price_sum = tick * (first + last) * (last - first + 1) / 2
                quantity = max(lot, ceil(minimum / (tick * first), lot), ceil(missing / price_sum, lot))
                segments.append(GridSegment(side, first, last, quantity, band['percent'], tick))
            elif missing and existing:
                price_sum = sum((s.price_sum for s in existing), dec(0))
                extra = ceil(missing / price_sum, lot)
                for segment in existing:
                    segment.quantity += extra
    return GridPlan(market, reference, bands, segments, full_bounds)
