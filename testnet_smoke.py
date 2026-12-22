#!/usr/bin/env python3
"""Bounded testnet validation: discover all markets, subscribe, optionally quote and cancel one pair."""
import argparse
import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from all_markets import SendGate, discover, market_data_request, next_event, write_json
from catalog import load_catalog, resolve_markets
from fix_codec import Message
from fix_runtime import Book, Halt, Journal, ceil, dec, floor, fmt, timestamp, uid
from quickfix_adapter import create_session_factory


def validate_target(cfg):
    if cfg.get('fix_config_file'):
        raise Halt('smoke testing requires JSON connection settings, without a fix_config_file override')
    connection = cfg['connection']
    if (connection['host'], int(connection['port'])) != ('fix.testnet.curated.finance', 39410):
        raise Halt('smoke testing is restricted to fix.testnet.curated.finance:39410')
    if connection.get('server_name') not in (None, 'fix.testnet.curated.finance'):
        raise Halt('unexpected testnet TLS server name')


def quote_terms(market, book, quantity, max_notional):
    quantity, max_notional = dec(quantity), dec(max_notional)
    if market.paused or quantity <= 0 or quantity % market.lot or max_notional <= 0:
        raise Halt('invalid quantity/cap or paused market')
    if not book.bbo() or time.monotonic() - book.updated > 5:
        raise Halt('a fresh two-sided order book is required for the order test')
    bid, ask = book.bbo()
    prices = [floor(bid - market.tick, market.tick), ceil(ask + market.tick, market.tick)]
    # Prefer unused levels close enough to appear in the subscribed top 20.
    for index, levels, step in ((0, book.bids, -market.tick), (1, book.asks, market.tick)):
        for _ in range(16):
            if prices[index] not in levels:
                break
            prices[index] += step
        else:
            raise Halt('no unused passive level within the test subscription depth')
    if prices[0] <= 0 or prices[0] >= prices[1]:
        raise Halt('invalid passive quote prices')
    for price in prices:
        if not market.min_notional <= quantity * price <= max_notional:
            raise Halt('test quote is below the market minimum or above --max-notional')
    return [(str(side), price, quantity) for side, price in enumerate(prices, 1)]


class SmokeRun:
    def __init__(self, cfg, config_dir, journal_path, *, orders=False, symbol='btc_usdt',
                 quantity='0.0001', max_notional='10'):
        validate_target(cfg)
        self.cfg, self.orders_enabled = cfg, orders
        self.symbol, self.quantity, self.max_notional = symbol, quantity, max_notional
        self.journal = Journal(journal_path)
        self.queue = None
        # This bounded test cancels only its own IDs; it must not enable account-wide COD.
        try:
            self.make = create_session_factory(cfg, config_dir, journal_path, cancel_on_disconnect=False)
        except BaseException:
            self.journal.close()
            raise
        self.gate = SendGate(min(cfg.get('max_application_messages_per_second', 4), 4))
        self.sessions, self.quotes, self.books, self.snapshots = {}, [], {}, set()
        self.mass_status, self.subscription, self.markets = {}, None, []
        self.result = {'started_at_utc': datetime.now(timezone.utc).isoformat(),
                       'sender_comp_id': cfg['connection']['sender_comp_id'],
                       'endpoint': 'fix.testnet.curated.finance:39410', 'status': 'running',
                       'account_wide_cancel_on_disconnect': False, 'logons': [], 'orders': self.quotes,
                       'snapshot_count': 0, 'incremental_messages': 0}

    async def open(self, role):
        session = self.make(role, self.queue, self.journal)
        self.sessions[role] = session
        await session.start()
        self.result['logons'].append(role)

    def receive(self, role, msg):
        self.journal.record('RX', {'session': role, 'fields': msg.fields})
        kind = msg.require(35)
        if role == 'MD' and kind in ('W', 'X'):
            if msg.get(262) != self.subscription:
                raise Halt('unexpected MDReqID')
            if kind == 'W':
                market_id = msg.require(48)
                self.books[market_id].apply(msg, time.monotonic())
                self.snapshots.add(market_id)
                self.result['snapshot_count'] = len(self.snapshots)
            else:
                self.result['incremental_messages'] += 1
                groups = msg.groups(268, 279)
                for market_id in {row[48] for row in groups}:
                    rows = [row for row in groups if row[48] == market_id]
                    part = Message([(35, 'X'), (262, self.subscription), (268, str(len(rows)))] +
                                   [(tag, value) for row in rows for tag, value in row.items()])
                    self.books[market_id].apply(part, time.monotonic())
                for quote in self.quotes:
                    for row in groups:
                        if (row[48] == quote['market_id'] and row[269] == ('0' if quote['side'] == '1' else '1')
                                and dec(row[270]) == dec(quote['price'])):
                            if row[279] in ('0', '1'):
                                quote['md_seen'] = True
                            elif row[279] == '2':
                                quote['md_removed'] = True
            return
        if kind == '8':
            if msg.get(584):
                self.mass_status.setdefault(msg.get(584), []).append(dict(msg.fields))
                return
            for quote in self.quotes:
                if (msg.get(11) in quote['request_ids'] or msg.get(41) in quote['request_ids'] or
                        quote.get('order_id') and msg.get(37) == quote['order_id']):
                    if msg.get(37) and msg.get(37) != 'NONE':
                        quote['order_id'] = msg.get(37)
                    quote['events'].setdefault(role, []).append({str(tag): msg.get(tag) for tag in (17, 150, 39, 14, 151, 58) if msg.get(tag) is not None})
                    if msg.get(150) == '0':
                        quote['new_seen'][role] = True
                    if msg.get(39) in ('2', '4', '8', 'C'):
                        quote['terminal'][role] = msg.get(39)
                    if dec(msg.get(14, '0')) > 0:
                        quote['filled_quantity'] = msg.get(14)
                    if msg.get(150) == '8':
                        raise Halt('test quote rejected: ' + str(msg.get(58)))
                    return
            # Account events that predate these test requests are never treated as this run's orders.
            return
        if kind in ('j', 'Y', '9'):
            raise Halt('FIX rejection: ' + str(msg.fields))
        raise Halt('unexpected application message: ' + kind)

    async def wait(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while not predicate():
            role, msg = await next_event(self.queue, deadline)
            self.receive(role, msg)

    async def audit_empty(self):
        req = uid()
        await self.gate.send(self.sessions['DC'], 'AF', [(584, req), (585, '7')])
        await self.wait(lambda: any(row.get(912) == 'Y' for row in self.mass_status.get(req, [])))
        rows = self.mass_status[req]
        empty = len(rows) == 1 and rows[0].get(911) == '0' and rows[0].get(37) == 'NONE'
        if not empty:
            raise Halt('account has active orders; this test requires an empty initial/final order set')
        return 0

    async def cancel_pending(self):
        oe = self.sessions.get('OE')
        if not oe:
            return
        for quote in self.quotes:
            if quote['terminal'].get('OE'):
                continue
            request = uid()
            quote['request_ids'].append(request)
            fields = [(11, request), (41, quote['cl_ord_id']), (54, quote['side']), (60, timestamp())]
            if quote.get('order_id'):
                fields.append((37, quote['order_id']))
            market = next(m for m in self.markets if m.market_id == quote['market_id'])
            await self.gate.send(oe, 'F', fields + market.instrument())

    async def run(self):
        # Python 3.9 binds Queue to its creation loop; create it inside asyncio.run.
        self.queue = asyncio.Queue()
        try:
            await self.open('DC')
            rows = await discover(self.sessions['DC'], self.queue, self.gate)
            self.markets = resolve_markets(rows, load_catalog(), self.cfg.get('manual_metadata', {}))
            self.result['market_count'] = len(self.markets)
            self.result['initial_open_orders'] = await self.audit_empty()
            self.books = {m.market_id: Book(m) for m in self.markets}
            await self.open('MD')
            self.subscription = uid()
            await self.gate.send(self.sessions['MD'], 'V', market_data_request(self.markets, self.subscription, depth=20))
            await self.wait(lambda: len(self.snapshots) == len(self.markets), 20)
            self.result['two_sided_markets'] = [m.symbol for m in self.markets if self.books[m.market_id].bbo()]
            self.result['empty_or_one_sided_markets'] = [m.symbol for m in self.markets if not self.books[m.market_id].bbo()]
            if self.orders_enabled:
                market = next((m for m in self.markets if m.symbol == self.symbol), None)
                if market is None:
                    raise Halt('test symbol is not in the curated market catalog')
                await self.open('OE')
                while not self.queue.empty():
                    role, msg = await next_event(self.queue, time.monotonic() + 1)
                    self.receive(role, msg)
                for side, price, quantity in quote_terms(market, self.books[market.market_id], self.quantity, self.max_notional):
                    client_id = uid()
                    quote = {'cl_ord_id': client_id, 'request_ids': [client_id], 'market_id': market.market_id,
                             'symbol': market.symbol, 'side': side, 'price': fmt(price), 'quantity': fmt(quantity),
                             'new_seen': {}, 'terminal': {}, 'events': {}, 'md_seen': False, 'md_removed': False}
                    self.quotes.append(quote)
                    fields = [(11, client_id), (54, side), (60, timestamp()), (38, fmt(quantity)),
                              (40, '2'), (44, fmt(price)), (59, '1'), (18, '6')]
                    await self.gate.send(self.sessions['OE'], 'D', fields + market.instrument())
                await self.wait(lambda: all(all(q['new_seen'].get(role) for role in ('OE', 'DC')) and q['md_seen'] for q in self.quotes))
                await self.cancel_pending()
                await self.wait(lambda: all(all(q['terminal'].get(role) for role in ('OE', 'DC')) and q['md_removed'] for q in self.quotes))
                if any(q.get('filled_quantity') or any(q['terminal'].get(role) != '4' for role in ('OE', 'DC')) for q in self.quotes):
                    raise Halt('test orders reached a terminal state other than unfilled cancellation; inspect the report')
                self.result['final_open_orders'] = await self.audit_empty()
            self.result['status'] = 'passed'
        except asyncio.CancelledError:
            self.result['status'] = 'interrupted'
            self.result['error'] = 'Interrupted; cleanup of this run\'s orders was attempted'
        except Exception as exc:
            self.result['status'] = 'failed'
            self.result['error'] = str(exc)
        finally:
            if any(not q['terminal'].get('OE') for q in self.quotes):
                try:
                    await self.cancel_pending()
                    await self.wait(lambda: all(q['terminal'].get('OE') for q in self.quotes), 15)
                    self.result['cleanup_open_orders'] = await self.audit_empty()
                except Exception as exc:
                    self.result['cleanup_error'] = str(exc)
            self.result['unconfirmed_order_ids'] = [q.get('order_id', q['cl_ord_id']) for q in self.quotes if not q['terminal'].get('OE')]
            for session in reversed(list(self.sessions.values())):
                try:
                    await session.close()
                except Exception as exc:
                    self.result.setdefault('close_errors', []).append(str(exc))
            self.result['finished_at_utc'] = datetime.now(timezone.utc).isoformat()
            self.journal.record('SMOKE_RESULT', self.result)
            self.journal.close()
        return self.result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--journal', type=Path, required=True, help='Fresh journal path for this run')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--orders', action='store_true', help='Place one small post-only buy and sell, then cancel only their IDs')
    parser.add_argument('--symbol', default='btc_usdt')
    parser.add_argument('--quantity', default='0.0001')
    parser.add_argument('--max-notional', default='10', help='Maximum quote-currency notional per test order')
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    run = SmokeRun(cfg, args.config.resolve().parent, args.journal, orders=args.orders,
                   symbol=args.symbol, quantity=args.quantity, max_notional=args.max_notional)
    result = asyncio.run(run.run())
    write_json(args.output, result)
    print(json.dumps({key: result.get(key) for key in ('status', 'logons', 'market_count', 'snapshot_count',
          'two_sided_markets', 'incremental_messages', 'final_open_orders', 'unconfirmed_order_ids', 'error', 'cleanup_error')}, indent=2))
    return 0 if result['status'] == 'passed' else 1


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    raise SystemExit(main())
