"""Live secondary prices, then the newer of last secondary and auction prices.

Test token convention: one token represents USD 100 face value, clean-price
quotation (no accrued interest or coupon cash flows). USD prices are converted
to the actual quote stablecoin using a fresh external USD/stablecoin midpoint.
"""
import asyncio
from datetime import datetime, timezone
from decimal import DecimalException
import json
import os
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo

from fix_runtime import dec, fmt

AUCTIONS = 'https://www.treasurydirect.gov/TA_WS/securities/auctioned?format=json'
AUCTION_PAGE = 'https://www.treasurydirect.gov/auctions/auction-query/'
HERMES = 'https://pyth.dourolabs.app/hermes'
KRAKEN = 'https://api.kraken.com/0/public/Ticker?pair=USDTUSD,USDCUSD'
TENORS = {'us1m': ('Bill', '4-Week'), 'us3m': ('Bill', '13-Week'), 'us6m': ('Bill', '26-Week'),
          'us2y': ('Note', '2-Year'), 'us5y': ('Note', '5-Year'),
          'us10y': ('Note', '10-Year'), 'us30y': ('Bond', '30-Year')}
# Verified against the public catalog on 2026-12-22. These are CLEAN PRICE / USD
# IDs, not the similarly named yield or constant-maturity discount-factor feeds.
PRICE_IDS = {
    'us3m': 'c5334d47487e0d06a3af190583b8df4095b80c75946219a46500cfa6af9d5e03',
    'us2y': 'f2baf47547953a670b463b56ac369f2156ffbb9ecb559e3fdf0d2bd433395943',
    'us5y': '3c6fcb1453a0f1a05b50d41a1400cc5cda334b555f8b8ced8c3794861a92296c',
    'us10y': '8ecbd0cd544fadb22f3ca0632ed439872d8d659c639e9df494555013daff0722',
    'us30y': 'ceaa1bdc86d863ab6036573f0e374ac32ce30f0eddf04972a79239249b84281b',
}


def ny_date():
    return datetime.now(ZoneInfo('America/New_York')).date()


def date_value(value):
    return datetime.fromisoformat(str(value)[:10]).date()


def auction_timestamp(row):
    day = str(row.get('competitiveAuctionCloseDate') or row['auctionDate'])[:10]
    close = datetime.strptime(day + ' ' + row['competitiveAuctionCloseTime'], '%Y-%m-%d %I:%M %p')
    return close.replace(tzinfo=ZoneInfo('America/New_York')).timestamp()


def select_auctions(rows, today):
    """Select the latest issued nominal security, then its latest auction price.

    Bills use the auction's offered tenor (a 4-week bill can reopen an originally
    longer bill). Notes/bonds use original tenor and original issue date, so a
    reopening cannot displace a newer security with an older off-the-run bond.
    """
    selected = {}
    for tenor, (kind, term) in TENORS.items():
        eligible = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            description = str(row.get('securityDescription', '')).upper()
            if row.get('securityType') != kind or row.get('cashManagementBill') == 'Yes':
                continue
            if row.get('inflationProtected') == 'Yes' or row.get('floatingRate') == 'Yes' or any(x in description for x in ('TIPS', 'FRN')):
                continue
            offered = row.get('securityTerm') if kind == 'Bill' else row.get('originalSecurityTerm') or row.get('securityTerm')
            if offered != term:
                continue
            try:
                issued = date_value(row['issueDate'])
                auction = date_value(row.get('competitiveAuctionCloseDate') or row['auctionDate'])
                maturity = date_value(row['maturityDate'])
                original = date_value(row.get('originalIssueDate') or row['issueDate'])
                if auction > today or issued > today or maturity <= today:
                    continue
                if not re.fullmatch(r'[A-Z0-9]{9}', row['cusip']):
                    continue
                eligible.append(((issued if kind == 'Bill' else original, issued, auction), row))
            except (KeyError, ValueError, TypeError):
                continue
        if not eligible:
            continue
        _, row = max(eligible, key=lambda x: x[0])
        try:
            # In the upgraded Treasury API pricePerAmount is the DENOMINATOR,
            # normally 100. highPrice is the actual auction price.
            denominator = dec(row['pricePerAmount'])
            price = dec(row['highPrice']) * 100 / denominator
            auction_epoch = auction_timestamp(row)
            if denominator <= 0 or not 0 < price < 200:
                continue
        except Exception:
            continue
        selected[tenor] = dict(cusip=row['cusip'], auction_date=str(row.get('competitiveAuctionCloseDate') or row['auctionDate'])[:10],
                                issue_date=row['issueDate'][:10], maturity_date=row['maturityDate'][:10],
                                original_issue_date=(row.get('originalIssueDate') or row['issueDate'])[:10],
                                coupon=row.get('interestRate') or '0', usd_price=fmt(price),
                                auction_epoch=auction_epoch,
                                auction_at=datetime.fromtimestamp(auction_epoch, timezone.utc).isoformat(),
                                price_per_amount=fmt(denominator), original_price=row['highPrice'])
    return selected


def parse_live(row, expected_id, now, max_age=20):
    if row.get('id', '').removeprefix('0x') != expected_id:
        raise ValueError('Wrong Treasury price feed')
    p = row['price']
    exponent = int(p['expo'])
    if not -18 <= exponent <= 6:
        raise ValueError('Invalid Treasury price exponent')
    price, confidence = dec(p['price']) * dec(10) ** exponent, dec(p['conf']) * dec(10) ** exponent
    published = int(p['publish_time'])
    if not 0 < price < 200 or confidence < 0 or confidence / price > dec('.001'):
        raise ValueError('Invalid or uncertain Treasury clean price')
    if now - published < -5 or (max_age is not None and now - published > max_age):
        raise ValueError('Secondary-market price is stale or the market is closed')
    return dict(usd_price=fmt(price), confidence=fmt(confidence), published_epoch=published,
                published_at=datetime.fromtimestamp(published, timezone.utc).isoformat(), feed_id=expected_id)


class TreasuryPrices:
    def __init__(self, api_key_file=None, cache_file=None):
        self.api_key_file = Path(api_key_file) if api_key_file else None
        self.cache_file = Path(cache_file) if cache_file else None
        self.auctions, self.live, self.fx = {}, {}, {}
        self.last_secondary = {}
        self.auction_checked = self.last_auction_attempt = self.fx_checked = 0
        self.auction_error = self.fx_error = None
        self.live_errors = {}
        if self.cache_file:
            try:
                cached = json.loads(self.cache_file.read_text())
                for tenor, row in cached.items():
                    try:
                        self.last_secondary[tenor] = parse_live(dict(id=row['feed_id'], price=dict(
                            price=row['usd_price'], conf=row['confidence'], expo=0,
                            publish_time=row['published_epoch'])), PRICE_IDS[tenor], time.time(), max_age=None)
                    except (KeyError, ValueError, RuntimeError, TypeError, DecimalException):
                        continue
            except (OSError, ValueError, AttributeError):
                pass

    def save_secondary(self):
        if not self.cache_file:
            return
        tmp = self.cache_file.with_suffix('.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as handle:
            json.dump(self.last_secondary, handle)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.cache_file)

    async def get_json(self, http, url, **kwargs):
        async with http.get(url, **kwargs) as response:
            response.raise_for_status()
            return json.loads(await response.text(), parse_float=str)

    async def refresh(self, http):
        await asyncio.gather(self.refresh_auctions(http), self.refresh_live(http), self.refresh_fx(http))

    async def refresh_auctions(self, http):
        if self.last_auction_attempt and time.monotonic() - self.last_auction_attempt < (900 if not self.auction_error else 60):
            return
        self.last_auction_attempt = time.monotonic()
        try:
            rows = await self.get_json(http, AUCTIONS)
            if not isinstance(rows, list):
                raise ValueError('Invalid Treasury auction response')
            self.auctions = select_auctions(rows, ny_date())
            self.auction_checked, self.auction_error = time.monotonic(), None
        except Exception as exc:
            self.auction_error = 'Official auction refresh failed: ' + type(exc).__name__

    async def refresh_live(self, http):
        if not self.api_key_file:
            self.live_errors = {t:'Secondary-market API key not configured' for t in PRICE_IDS}
            return
        try:
            key = self.api_key_file.read_text().strip()
            if not key:
                raise ValueError('Empty configured API key file')
            # The key is sent only to the fixed official HTTPS host, never to a
            # user-selected URL, GUI response, journal, or log.
            async def fetch(tenor, feed_id):
                try:
                    # Isolate entitlements and missing feeds: one unavailable
                    # tenor must not force the other tenors onto auction prices.
                    payload = await self.get_json(http, HERMES + '/v2/updates/price/latest',
                        params=[('ids[]', feed_id)],
                        headers={'Authorization':'Bearer ' + key}, allow_redirects=False)
                    rows = {x['id'].removeprefix('0x'):x for x in payload.get('parsed', [])}
                    fresh = parse_live(rows[feed_id], feed_id, time.time())
                    previous = self.last_secondary.get(tenor)
                    if not previous or fresh['published_epoch'] >= previous['published_epoch']:
                        self.last_secondary[tenor] = fresh
                    self.live[tenor] = self.last_secondary[tenor]
                    self.live_errors.pop(tenor, None)
                except Exception as exc:
                    self.live_errors[tenor] = str(exc) if isinstance(exc, ValueError) else 'Secondary-market feed unavailable'
            await asyncio.gather(*(fetch(tenor, feed_id) for tenor, feed_id in PRICE_IDS.items()))
            self.save_secondary()
        except Exception as exc:
            self.live_errors = {t:'Secondary-market access unavailable: ' + type(exc).__name__ for t in PRICE_IDS}

    async def refresh_fx(self, http):
        try:
            data = await self.get_json(http, KRAKEN)
            if data.get('error'):
                raise ValueError('Kraken conversion unavailable')
            prices = {}
            for token, pair in [('usdt','USDTZUSD'),('usdc','USDCUSD')]:
                q = data['result'][pair]
                bid, ask = dec(q['b'][0]), dec(q['a'][0])
                if not 0 < bid <= ask or (ask-bid)/((ask+bid)/2) > dec('.005'):
                    raise ValueError('Invalid USD/stablecoin conversion quote')
                prices[token] = (bid+ask)/2
            self.fx, self.fx_checked, self.fx_error = prices, time.monotonic(), None
        except Exception as exc:
            self.fx_error = 'USD/stablecoin conversion unavailable: ' + type(exc).__name__

    def row(self, symbol):
        tenor, quote = symbol.split('_')
        result = dict(symbol=symbol, provider='Treasury secondary / auction price',
                      source_url=AUCTION_PAGE, cadence='Live first · otherwise newest historical price',
                      status='unavailable', eligible=False, reference_kind='treasury',
                      token_face_usd='100', price_convention='Clean price; excludes accrued interest',
                      reason='Waiting for Treasury and USD/stablecoin references')
        if tenor not in TENORS or quote not in ('usdt','usdc'):
            return result
        live = self.live.get(tenor)
        why = self.live_errors.get(tenor)
        if tenor not in PRICE_IDS:
            why = 'No matching secondary-market clean-price feed in the verified catalog'
        if live and not why and not -5 <= time.time() - live['published_epoch'] <= 20:
            why = 'Secondary-market price is stale or the market is closed'
        if live and not why:
            result.update(live, provider='Pyth Treasury clean price', source_url=HERMES + '/v2/price_feeds/' + PRICE_IDS[tenor],
                          cadence='5-second polling · provider timestamp', status='ready',
                          reference_kind='live', reason='', cusip=None,
                          identity_note='Provider on-the-run benchmark; CUSIP not supplied in Hermes price response')
        else:
            auction = self.auctions.get(tenor)
            previous = self.last_secondary.get(tenor)
            result['fallback_reason'] = why or 'No fresh secondary-market quote'
            if not auction and not previous:
                result['reason'] = self.auction_error or 'No completed auction found for the latest issued nominal security'
                return result
            max_days = 14 if TENORS[tenor][0]=='Bill' else 45
            # Compare ORIGINAL price times, never refresh/receipt time. Keep the
            # newest candidate; do not silently choose an older one if it fails
            # a validity check. Ties prefer the observed secondary-market price.
            use_previous = previous and (not auction or previous['published_epoch'] >= auction['auction_epoch'])
            result['candidate_times'] = dict(last_secondary=previous['published_at'] if previous else None,
                                             auction=auction['auction_at'] if auction else None)
            if use_previous:
                result.update(previous, provider='Pyth last secondary-market price',
                              source_url=HERMES + '/v2/price_feeds/' + PRICE_IDS[tenor],
                              status='secondary_fallback', reference_kind='last_secondary', cusip=None,
                              identity_note='Last observed provider benchmark; CUSIP not supplied in Hermes price response',
                              cadence='Historical secondary price · original provider timestamp',
                              reason='Using the last secondary price: newer than the auction price or no auction price is available. ' + result['fallback_reason'])
                if not -5 <= time.time() - previous['published_epoch'] <= max_days * 86400:
                    result.update(status='stale', reason='Newest fallback price exceeds the historical-price age limit')
                    return result
            else:
                result.update(auction)
                age_days = (ny_date() - date_value(auction['auction_date'])).days
                if not 0 <= age_days <= max_days or date_value(auction['maturity_date']) <= ny_date() or not self.auction_checked or time.monotonic()-self.auction_checked > 21600:
                    result.update(status='stale', reason='Newest fallback auction is expired, matured or has not been checked in six hours')
                    return result
                result.update(provider='U.S. Treasury auction price', source_url=AUCTION_PAGE,
                              status='auction_fallback', reference_kind='auction',
                              cadence='Auction price · checked every 15 minutes; USD conversion every 5 seconds',
                              asof_date=auction['auction_date'], auction_age_days=age_days,
                              reason='Using the auction price: newer than the last secondary price or no secondary history is available. ' + result['fallback_reason'])
                if self.auction_error:
                    result['reason'] += '; using last successful auction lookup (maximum six hours)'
        if self.fx_error or quote not in self.fx or time.monotonic()-self.fx_checked > 20:
            result.update(eligible=False, status='unavailable', reason=self.fx_error or 'USD/stablecoin conversion is stale')
            return result
        result.update(price=fmt(dec(result['usd_price']) / self.fx[quote]),
                      usd_per_quote_token=fmt(self.fx[quote]), conversion_source='Kraken ' + quote.upper() + '/USD midpoint',
                      conversion_source_url=KRAKEN, conversion_age_seconds=round(time.monotonic()-self.fx_checked,1), eligible=True)
        return result
