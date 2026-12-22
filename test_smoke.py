import time
import unittest
from types import SimpleNamespace

from fix_runtime import Book, Halt, dec
from testnet_smoke import quote_terms, validate_target


class SmokeGuards(unittest.TestCase):
    def setUp(self):
        self.market = SimpleNamespace(tick=dec('0.01'), lot=dec('0.0001'), min_notional=dec('1'), paused=False)
        self.book = Book(self.market)
        self.book.bids = {dec('45762.67'): dec('1'), dec('45762.66'): dec('1')}
        self.book.asks = {dec('45785.57'): dec('1'), dec('45785.58'): dec('1')}
        self.book.updated = time.monotonic()

    def test_small_passive_quotes_skip_occupied_levels(self):
        result = quote_terms(self.market, self.book, '0.0001', '10')
        self.assertEqual([p for side, p, q in result], [dec('45762.65'), dec('45785.59')])
        self.assertTrue(all(dec('1') <= p*q <= dec('10') for side, p, q in result))

    def test_reject_invalid_or_oversized_quantity_and_stale_book(self):
        for quantity, cap in [('0', '10'), ('0.00001', '10'), ('1', '10'), ('0.0001', '1')]:
            with self.subTest(quantity=quantity, cap=cap), self.assertRaises(Halt):
                quote_terms(self.market, self.book, quantity, cap)
        self.book.updated -= 10
        with self.assertRaises(Halt):
            quote_terms(self.market, self.book, '0.0001', '10')

    def test_reject_mainnet_and_hidden_connection_overrides(self):
        good = {'connection': {'host': 'fix.testnet.curated.finance', 'port': 39410}}
        validate_target(good)
        for cfg in [dict(good, fix_config_file='some.ini'),
                    {'connection': {'host': 'fix.curated.finance', 'port': 39410}},
                    {'connection': {'host': 'fix.testnet.curated.finance', 'port': 443}}]:
            with self.assertRaises(Halt):
                validate_target(cfg)


if __name__ == '__main__':
    unittest.main()
