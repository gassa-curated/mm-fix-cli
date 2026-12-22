"""Treasury identity, price selection, failover/recovery and USD conversion."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from treasury_prices import TreasuryPrices, select_auctions, parse_live, PRICE_IDS, HERMES

TODAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, 18, tzinfo=timezone.utc).timestamp()


def auction(**kw):
    row = dict(securityType='Note', securityTerm='2-Year', originalSecurityTerm='2-Year',
               issueDate='2026-11-30T00:00:00', originalIssueDate='2026-11-30T00:00:00',
               maturityDate='2028-11-30T00:00:00', competitiveAuctionCloseDate='2026-11-23T00:00:00',
               competitiveAuctionCloseTime='01:00 PM', cusip='91282CRY9', highPrice='99.858415',
               pricePerAmount='100', interestRate='4.625', inflationProtected='No', floatingRate='No')
    return dict(row, **kw)


def live(epoch=NOW, price='100125000', conf='1000', feed_id=None):
    return dict(id=feed_id or PRICE_IDS['us2y'], price=dict(price=price, conf=conf, expo=-6, publish_time=int(epoch)))


class SelectionTests(unittest.TestCase):
    def test_normalizes_actual_price_not_denominator(self):
        result = select_auctions([auction(highPrice='199.716830', pricePerAmount='200')], TODAY)['us2y']
        self.assertEqual(D(result['usd_price']), D('99.858415'))
        self.assertEqual(result['auction_at'], '2026-11-23T18:00:00+00:00')

    def test_bill_uses_offered_tenor_and_excludes_future_issues(self):
        bill = auction(securityType='Bill', securityTerm='4-Week', originalSecurityTerm='17-Week',
                       issueDate='2026-12-22', maturityDate='2027-01-19', competitiveAuctionCloseDate='2026-12-17')
        future = dict(bill, issueDate='2026-12-24', cusip='912797ZZ9')
        selected = select_auctions([future, bill], TODAY)
        self.assertEqual(selected['us1m']['cusip'], bill['cusip'])
        self.assertNotIn('us3m', selected)

    def test_latest_original_issue_wins_then_latest_reopening(self):
        current = auction()
        older_reopened = auction(originalIssueDate='2026-10-31', issueDate='2026-12-15',
                                 competitiveAuctionCloseDate='2026-12-08', cusip='91282CXX1')
        new_reopening = auction(issueDate='2026-12-15', competitiveAuctionCloseDate='2026-12-08', highPrice='101')
        self.assertEqual(select_auctions([older_reopened, current], TODAY)['us2y']['cusip'], current['cusip'])
        self.assertEqual(D(select_auctions([older_reopened, new_reopening, current], TODAY)['us2y']['usd_price']), D(101))

    def test_filters_non_nominal_matured_and_malformed(self):
        for changes in [dict(inflationProtected='Yes'), dict(floatingRate='Yes'), dict(cashManagementBill='Yes'),
                        dict(securityDescription='TIPS'), dict(maturityDate='2026-12-01'),
                        dict(pricePerAmount='0'), dict(highPrice='NaN'), dict(highPrice=None),
                        dict(cusip='bad'), dict(competitiveAuctionCloseTime='')]:
            with self.subTest(changes=changes):
                self.assertEqual(select_auctions([auction(**changes), None], TODAY), {})

    def test_missing_newest_price_does_not_silently_select_older_issue(self):
        older = auction(originalIssueDate='2026-10-31', issueDate='2026-10-31')
        self.assertEqual(select_auctions([older, auction(highPrice='')], TODAY), {})

    def test_live_feed_checks_identity_time_confidence_and_numbers(self):
        self.assertEqual(parse_live(live(), PRICE_IDS['us2y'], NOW)['usd_price'], '100.125000')
        for row in [live(epoch=NOW-21), live(epoch=NOW+6), live(price='0'), live(price='NaN'),
                    live(conf='1000000'), live(conf='-1'), live(feed_id=PRICE_IDS['us5y'])]:
            with self.subTest(row=row):
                with self.assertRaises(Exception): parse_live(row, PRICE_IDS['us2y'], NOW)


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch('treasury_prices.time.time', return_value=NOW); self.clock.start(); self.addCleanup(self.clock.stop)
        self.day = patch('treasury_prices.ny_date', return_value=TODAY); self.day.start(); self.addCleanup(self.day.stop)
        self.p = TreasuryPrices()
        self.p.auctions = select_auctions([auction()], TODAY)
        self.p.auction_checked = self.p.fx_checked = time.monotonic()
        self.p.fx = {'usdt': D('.998'), 'usdc': D('1.002')}

    def previous(self, epoch):
        q = parse_live(live(epoch=epoch), PRICE_IDS['us2y'], NOW, max_age=None)
        self.p.last_secondary['us2y'] = q
        return q

    def test_available_live_price_has_priority(self):
        self.p.live['us2y'] = self.previous(NOW)
        row = self.p.row('us2y_usdt')
        self.assertEqual(row['status'], 'ready')
        self.assertEqual(D(row['price']), D('100.125') / D('.998'))
        self.assertIsNone(row['cusip'])

    def test_no_live_chooses_newer_secondary_even_when_stale_for_live_use(self):
        self.p.live['us2y'] = self.previous(NOW-86400)
        row = self.p.row('us2y_usdt')
        self.assertEqual(row['status'], 'secondary_fallback')
        self.assertTrue(row['eligible'])
        self.assertGreater(row['candidate_times']['last_secondary'], row['candidate_times']['auction'])

    def test_newer_auction_wins_over_old_secondary(self):
        self.previous(self.p.auctions['us2y']['auction_epoch']-1)
        row = self.p.row('us2y_usdc')
        self.assertEqual(row['status'], 'auction_fallback')
        self.assertEqual(D(row['price']), D('99.858415') / D('1.002'))
        self.assertEqual(row['cusip'], '91282CRY9')

    def test_same_day_compares_price_times_not_dates_or_fetch_times(self):
        stamp = self.p.auctions['us2y']['auction_epoch']
        self.previous(stamp-1)
        self.assertEqual(self.p.row('us2y_usdt')['status'], 'auction_fallback')
        self.previous(stamp+1)
        self.assertEqual(self.p.row('us2y_usdt')['status'], 'secondary_fallback')
        self.p.auction_checked = time.monotonic()+1
        self.assertEqual(self.p.row('us2y_usdt')['status'], 'secondary_fallback')

    def test_missing_either_candidate_uses_the_other(self):
        self.assertEqual(self.p.row('us2y_usdt')['status'], 'auction_fallback')
        self.previous(NOW-60); self.p.auctions.clear()
        self.assertEqual(self.p.row('us2y_usdt')['status'], 'secondary_fallback')
        self.p.last_secondary.clear()
        self.assertFalse(self.p.row('us2y_usdt')['eligible'])

    def test_conversion_failure_blocks_all_modes(self):
        for mode in ('auction', 'secondary', 'live'):
            if mode != 'auction': self.previous(NOW-60)
            if mode == 'live': self.p.live['us2y'] = self.previous(NOW)
            with self.subTest(mode=mode):
                self.p.fx_checked = time.monotonic()-21
                self.assertFalse(self.p.row('us2y_usdt')['eligible'])
        self.p.fx_checked = time.monotonic(); self.p.fx_error = 'Fetch failed'
        self.assertFalse(self.p.row('us2y_usdt')['eligible'])

    def test_historical_age_and_auction_lookup_expiry(self):
        self.p.auction_checked -= 21601
        self.assertFalse(self.p.row('us2y_usdt')['eligible'])
        self.p.auctions.clear(); self.previous(NOW-46*86400)
        self.assertFalse(self.p.row('us2y_usdt')['eligible'])

    def test_cache_survives_restart_and_keeps_original_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'secondary.json'
            self.p.cache_file = path; self.previous(NOW-60); self.p.save_secondary()
            restored = TreasuryPrices(cache_file=path)
            restored.fx = self.p.fx; restored.fx_checked = time.monotonic()
            self.assertEqual(restored.row('us2y_usdt')['status'], 'secondary_fallback')
            self.assertEqual(restored.last_secondary['us2y']['published_epoch'], NOW-60)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('Authorization', path.read_text())
            data = json.loads(path.read_text()); data['us2y']['usd_price']='not-a-number'
            path.write_text(json.dumps(data))
            self.assertEqual(TreasuryPrices(cache_file=path).last_secondary, {})


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_failure_retains_previous_then_recovers_and_isolates_tenors(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp)/'key'; key.write_text('unit-test-key')
            p = TreasuryPrices(key, Path(tmp)/'cache.json')
            async def fetch(http, url, **kwargs):
                self.assertTrue(url.startswith(HERMES+'/'))
                self.assertFalse(kwargs['allow_redirects'])
                feed = kwargs['params'][0][1]
                if feed != PRICE_IDS['us2y']: raise OSError('No access')
                return {'parsed':[live(epoch=time.time(), feed_id=feed)]}
            p.get_json = AsyncMock(side_effect=fetch)
            await p.refresh_live(None)
            self.assertIn('us2y', p.live); self.assertNotIn('us2y', p.live_errors)
            self.assertIn('us5y', p.live_errors)
            previous = dict(p.last_secondary['us2y'])
            p.get_json = AsyncMock(side_effect=OSError('offline'))
            await p.refresh_live(None)
            self.assertEqual(p.last_secondary['us2y'], previous)
            self.assertIn('us2y', p.live_errors)
            p.get_json = AsyncMock(side_effect=fetch)
            await p.refresh_live(None)
            self.assertNotIn('us2y', p.live_errors)
            self.assertNotIn('unit-test-key', json.dumps(p.last_secondary))

    async def test_missing_key_preserves_cache_without_request(self):
        p = TreasuryPrices(); p.get_json = AsyncMock()
        p.last_secondary['us2y'] = {'sentinel':True}
        await p.refresh_live(None)
        p.get_json.assert_not_awaited()
        self.assertTrue(p.last_secondary['us2y']['sentinel'])

    async def test_fx_validates_both_distinct_stablecoins(self):
        p = TreasuryPrices()
        q = {'error':[], 'result':{'USDTZUSD':{'b':['.998'], 'a':['1']}, 'USDCUSD':{'b':['1'], 'a':['1.002']}}}
        p.get_json = AsyncMock(return_value=q)
        await p.refresh_fx(None)
        self.assertEqual(p.fx, {'usdt':D('.999'), 'usdc':D('1.001')})
        q['result']['USDTZUSD']['b']=['2']
        await p.refresh_fx(None)
        self.assertIsNotNone(p.fx_error)


if __name__ == '__main__':
    unittest.main()
