"""Every-tick coverage and compact funding estimates, without an exchange."""
from decimal import Decimal as D
from itertools import islice
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from dense_grid import build_grid


def market(tick='.01', lot='.001', minimum='1'):
    return NS(symbol='test_usdt', tick=D(tick), lot=D(lot), min_notional=D(minimum))


def bands(*rows):
    return [dict(percent=str(p), bid_target=str(b), ask_target=str(a)) for p, b, a in rows]


class DenseGridTests(unittest.TestCase):
    def test_every_native_tick_in_empty_book_and_near_to_far_iteration(self):
        p = build_grid(market(), D(100), bands(('.1', 10, 10), ('.5', 50, 50), ('2', 100, 100)))
        quotes = list(p.iter_quotes())
        self.assertEqual(p.count, 400)
        self.assertEqual(len(quotes), p.count)
        self.assertEqual([(q['side'], D(q['price'])) for q in quotes[:4]], [('buy', D('99.99')), ('sell', D('100.01')), ('buy', D('99.98')), ('sell', D('100.02'))])
        self.assertEqual({D(q['price']) for q in quotes if q['side']=='buy'}, {D(98)+D('.01')*i for i in range(200)})
        self.assertEqual({D(q['price']) for q in quotes if q['side']=='sell'}, {D('100.01')+D('.01')*i for i in range(200)})
        self.assertTrue(p.full_coverage)
        self.assertTrue(p.all_targets_met)
        self.assertEqual(p.required_quote, sum(D(q['notional']) for q in quotes if q['side']=='buy'))
        self.assertEqual(p.required_base, sum(D(q['quantity']) for q in quotes if q['side']=='sell'))

    def test_quote_lookup_is_exact_and_never_crosses_midpoint(self):
        p = build_grid(market(), D('100.005'), bands(('.1', 100, 100)))
        self.assertIsNotNone(p.quote_at('buy', '100'))
        self.assertIsNotNone(p.quote_at('sell', '100.01'))
        self.assertIsNone(p.quote_at('buy', '100.005'))
        self.assertIsNone(p.quote_at('buy', '100.01'))
        self.assertIsNone(p.quote_at('sell', '100'))
        self.assertEqual(p.quote_at('1', '100'), p.quote_at('buy', '100'))

    def test_funding_matches_cumulative_target_and_lot_minimum_requirements(self):
        m = market(tick='.1', lot='.3', minimum='50')
        requested = bands(('.1', 100, 300), ('.5', 1100, 1700), ('2', 4000, 6000))
        p = build_grid(m, D(100), requested)
        quotes = list(p.iter_quotes())
        for quote in quotes:
            self.assertEqual(D(quote['quantity']) % m.lot, 0)
            self.assertGreaterEqual(D(quote['notional']), m.min_notional)
        for target, summary in zip(requested, p.bands):
            distance = D(target['percent'])
            for side, name in [('buy', 'bid'), ('sell', 'ask')]:
                eligible = [q for q in quotes if q['side']==side and abs(D(q['price'])-100) <= distance]
                actual = sum(D(q['notional']) for q in eligible)
                self.assertEqual(actual, D(summary[name+'_actual']))
                self.assertGreaterEqual(actual, D(target[name+'_target']))

    def test_minimum_lot_cost_can_exceed_requested_depth(self):
        p = build_grid(market(tick='.01', lot='1', minimum='0'), 100, bands(('2', 100, 100)))
        self.assertEqual(p.count, 400)
        self.assertGreater(p.required_quote, D(19000))
        self.assertEqual(p.required_base, 200)

    def test_zero_tick_inner_band_keeps_feasible_outer_bands(self):
        p = build_grid(market(tick='1', lot='.1'), D(100), bands(('.1', 10, 10), ('2', 100, 100)))
        self.assertEqual(p.count, 4)
        self.assertFalse(p.bands[0]['bid_met'])
        self.assertEqual(p.bands[0]['bid_full_ticks'], 0)
        self.assertIn('No native', p.bands[0]['bid_blocked_reason'])
        self.assertTrue(p.bands[1]['bid_met'])
        self.assertTrue(p.bands[1]['ask_met'])
        self.assertFalse(p.all_targets_met)

    def test_opposing_book_removes_only_crossing_ticks(self):
        p = build_grid(market(), 100, bands(('.1', 10, 10), ('2', 100, 100)), bid=D('100.50'), ask=D('99.50'))
        quotes = list(p.iter_quotes())
        self.assertEqual(p.count, 300)
        self.assertTrue(all(D(q['price']) < D('99.50') for q in quotes if q['side']=='buy'))
        self.assertTrue(all(D(q['price']) > D('100.50') for q in quotes if q['side']=='sell'))
        self.assertFalse(p.bands[0]['bid_met'])
        self.assertEqual(p.bands[-1]['bid_blocked_ticks'], 50)
        self.assertTrue(p.bands[-1]['bid_met'])
        self.assertFalse(p.full_coverage)

    def test_larger_target_with_no_new_tick_increases_existing_quantity(self):
        p = build_grid(market(tick='1', lot='.001'), D(100), bands(('1', 100, 100), ('1.5', 1000, 1000)))
        self.assertEqual(p.count, 2)
        self.assertTrue(p.all_targets_met)
        self.assertGreaterEqual(D(p.quote_at('buy', 99)['notional']), 1000)
        self.assertEqual(p.bands[0]['bid_actual'], p.bands[1]['bid_actual'])

    def test_band_boundary_tick_is_unique(self):
        p = build_grid(market(tick='.1'), 100, bands(('.1', 10, 10), ('.5', 50, 50), ('2', 100, 100)))
        quotes = list(p.iter_quotes())
        self.assertEqual(len(quotes), len({(q['side'], q['price']) for q in quotes}))
        self.assertEqual(p.bands[0]['bid_feasible_ticks'], 1)
        self.assertEqual(p.bands[1]['bid_feasible_ticks'], 5)
        self.assertEqual(p.bands[-1]['bid_feasible_ticks'], 20)

    def test_huge_grid_stays_compact_and_is_lazy(self):
        p = build_grid(market(tick='.000001', lot='.000001'), 100, bands(('.1', 10000, 10000), ('.5', 50000, 50000), ('2', 100000, 100000)))
        self.assertEqual(p.count, 4000000)
        self.assertEqual(len(p.segments), 6)
        self.assertEqual(len(list(islice(p.iter_quotes(), 8))), 8)
        self.assertGreater(p.required_quote, D(1900000))

    def test_repriced_frontier_skips_prior_ticks_without_generating_them(self):
        m = market(tick='.000001', lot='.000001')
        # These frontiers already cover 10,000 native ticks on each side of the
        # old 100 reference. A changed reference must not restart construction.
        p = build_grid(m, D('100.001'), bands(('.1', 10000, 10000), ('2', 100000, 100000)))
        with patch.object(p, '_quote', wraps=p._quote) as make_quote:
            rows = list(islice(p.iter_quotes_after({'buy': D('99.99'), 'sell': D('100.01')}), 4))
        self.assertEqual([(q['side'], D(q['price'])) for q in rows], [
            ('buy', D('99.989999')), ('sell', D('100.010001')),
            ('buy', D('99.989998')), ('sell', D('100.010002'))])
        self.assertEqual(make_quote.call_count, 4)
        self.assertEqual(len(p.segments), 4)

    def test_frontiers_can_be_absent_off_grid_or_beyond_the_outer_edge(self):
        p = build_grid(market(tick='.1'), 100, bands(('2', 100, 100)))
        first = list(islice(p.iter_quotes_after({'buy': D('99.85')}), 2))
        self.assertEqual([(q['side'], D(q['price'])) for q in first], [('buy', D('99.8')), ('sell', D('100.1'))])
        sell_only = list(p.iter_quotes_after({'buy': D(98), 'sell': D('101.85')}))
        self.assertEqual([(q['side'], D(q['price'])) for q in sell_only], [('sell', D('101.9')), ('sell', D(102))])
        self.assertEqual(list(p.iter_quotes_after({'buy': D(98), 'sell': D(102)})), [])
        self.assertEqual(list(p.iter_quotes_after({'buy': None, 'sell': None})), list(p.iter_quotes()))

    def test_invalid_inputs_fail_before_grid_creation(self):
        for m, ref in [(market(tick='0'), 100), (market(lot='0'), 100), (market(minimum='-1'), 100), (market(), 0)]:
            with self.subTest(m=m, ref=ref):
                with self.assertRaises(ValueError): build_grid(m, ref, bands(('2', 100, 100)))


if __name__ == '__main__':
    unittest.main()
