import asyncio
import base64
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from all_markets import (SendGate, demo_report, demo_snapshot, market_data_request,
                         run_connected, synthetic_fixture)
from catalog import (MetadataCollector, load_catalog, normalize_asset_config,
                     resolve_markets)
from fix_codec import Codec, Message, ProtocolError
from fix_runtime import Halt, Journal, Session, ZERO, dec, fmt, timestamp
from portfolio import Portfolio


def select(*symbols):
    return [m for m in load_catalog() if m["symbol"] in symbols]


def rows_for(markets):
    return [{55: m.symbol, 21009: "0", 48: m.market_id, 22: "8", 15: m.currency,
             561: fmt(m.lot), 21002: fmt(m.tick), 21003: fmt(m.min_notional),
             21004: fmt(m.maker_fee_bps), 21005: fmt(m.taker_fee_bps),
             21006: "Y" if m.paused else "N", 21007: m.base_token, 21008: m.quote_token} for m in markets]


def metadata_message(request, rows, total=None, last=None):
    fields = [(35, "y"), (320, request), (560, "0")]
    if total is not None:
        fields.append((393, str(total)))
    if last is not None:
        fields.append((893, last))
    fields.append((146, str(len(rows))))
    for row in rows:
        fields.append((55, row[55]))
        fields.extend((t, v) for t, v in row.items() if t != 55)
    return Message(fields)


class CatalogTests(unittest.TestCase):
    def test_observed_app_membership_and_union(self):
        expected = {"NStand": 14, "Maple": 5, "Covalent": 6, "Wallet Hub": 7, "ATrade": 7, "MATIC": 6}
        for app, count in expected.items():
            self.assertEqual(len(load_catalog([app])), count)
        self.assertEqual(len(load_catalog()), 42)
        self.assertEqual(len(load_catalog(["Maple", "MATIC"])), 8)
        self.assertEqual({m["pair"] for m in load_catalog(["ATrade"])},
                         {"EUR/USD", "EUR/JPY", "EUR/GBP", "EUR/CHF", "EUR/CNY", "EUR/HKD", "EUR/AUD"})

    def test_unknown_app_is_error(self):
        with self.assertRaises(Halt):
            load_catalog(["unknown"])

    def test_market_resolution_does_not_use_app_id_as_market_id(self):
        catalog = select("btc_usdt", "btc_usdc")
        markets, *_ = synthetic_fixture(catalog)
        resolved = resolve_markets(rows_for(markets), catalog)
        self.assertEqual([m.market_id for m in resolved], [m.market_id for m in markets])
        self.assertEqual(len(resolved[0].apps), 2)

    def test_missing_or_ambiguous_market_stops_all(self):
        catalog = select("btc_usdt", "btc_usdc")
        markets, *_ = synthetic_fixture(catalog)
        rows = rows_for(markets)
        for bad in (rows[:1], rows + rows[:1]):
            with self.assertRaises(Halt):
                resolve_markets(bad, catalog)

    def test_g13_missing_metadata_requires_pinned_override(self):
        catalog = select("btc_usdt")
        markets, *_ = synthetic_fixture(catalog)
        rows = rows_for(markets)
        del rows[0][21002]
        with self.assertRaises(Halt):
            resolve_markets(rows, catalog)
        with self.assertRaises(Halt):
            resolve_markets(rows, catalog, {"btc_usdt": {"tick": "0.01"}})
        result = resolve_markets(rows, catalog, {"btc_usdt": {"market_id": markets[0].market_id, "tick": "0.01"}})
        self.assertEqual(result[0].tick, dec("0.01"))

    def test_override_cannot_silently_replace_server_parameters(self):
        catalog = select("btc_usdt")
        markets, *_ = synthetic_fixture(catalog)
        with self.assertRaises(Halt):
            resolve_markets(rows_for(markets), catalog,
                            {"btc_usdt": {"market_id": markets[0].market_id, "tick": "1"}})

    def test_fragments_wait_for_complete_catalog(self):
        markets, *_ = synthetic_fixture(select("btc_usdt", "btc_usdc"))
        rows = rows_for(markets)
        collector = MetadataCollector("r")
        self.assertFalse(collector.accept(metadata_message("r", rows[:1], 2, "N")))
        self.assertTrue(collector.accept(metadata_message("r", rows[1:], 2, "Y")))
        self.assertEqual(len(collector.rows), 2)

    def test_fragment_truncation_rejected(self):
        markets, *_ = synthetic_fixture(select("btc_usdt"))
        with self.assertRaises(Halt):
            MetadataCollector("r").accept(metadata_message("r", rows_for(markets), 2, "Y"))

    def test_token_symbol_collision_requires_explicit_address(self):
        markets, balances, *_ = synthetic_fixture(select("btc_usdt", "eth_usdt"))
        markets[1] = replace(markets[1], quote_token="0x" + "f" * 64)
        with self.assertRaises(Halt):
            normalize_asset_config(balances, markets)

    def test_full_account_config_supports_app_subset(self):
        all_markets, balances, *_ = synthetic_fixture(load_catalog())
        selected = [m for m in all_markets if m.symbol == "btc_usdt"]
        result = normalize_asset_config(balances, selected)
        self.assertEqual(len(result), 2)

    def test_all_42_markets_share_one_subscription(self):
        markets, *_ = synthetic_fixture(load_catalog())
        fields = market_data_request(markets, "all")
        self.assertEqual(dict(fields)[146], "42")
        self.assertEqual(sum(t == 262 for t, _ in fields), 1)
        self.assertEqual(sum(t == 48 for t, _ in fields), 42)


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        self.catalog = select("btc_usdt", "eth_usdt", "btc_usdc")
        self.markets, self.balances, self.limits, self.policies = synthetic_fixture(self.catalog)
        self.engine = Portfolio(self.markets, self.balances, self.limits, self.policies, max_open_orders=6)
        self.wall = float(int(time.time()))  # Exact ISO round-trip; no sub-microsecond future time.
        for m in self.markets:
            self.engine.on_market_data(demo_snapshot(m), 1)
        self.seq = 0

    def make(self, now=1):
        action = self.engine.plan(now, self.wall)
        self.assertIsNotNone(action)
        o = self.engine.orders[dict(action.fields)[11]]
        self.seq += 1
        self.engine.report(demo_report(self.engine.markets[o.market_id], o, "0", "0", self.seq), now)
        return o

    def test_shared_usdt_cannot_be_reserved_twice(self):
        for m in self.markets:
            if m.quote_symbol == "USDT":
                self.engine.balances[m.quote_token] = dec("10")
        first = self.make()
        eth = next(m for m in self.markets if m.symbol == "eth_usdt")
        self.assertIsNone(self.engine.desired(eth.market_id, "1", 1, self.wall))
        self.assertTrue(first.active)
        self.engine.check_risk()

    def test_quote_balance_cap_counts_all_pending_sell_proceeds(self):
        m = self.markets[0]
        self.engine.limits[m.quote_token].maximum = self.engine.balances[m.quote_token] + dec("10")
        for _ in range(6):
            self.engine.plan(1, self.wall)
        _, incoming = self.engine.reserves()
        self.assertLessEqual(incoming.get(m.quote_token, dec("0")), dec("10"))
        self.engine.check_risk()

    def test_pending_cancel_keeps_shared_quote_reserved(self):
        first = self.make()
        m = self.engine.markets[first.market_id]
        self.engine.balances[m.quote_token] = dec("10")
        before = self.engine.reserves()[0][m.quote_token]
        self.engine.plan(2, self.wall, stopping=True)
        self.assertEqual(first.pending, "cancel")
        self.assertEqual(self.engine.reserves()[0][m.quote_token], before)

    def test_btc_inventory_cap_shared_across_usdt_usdc(self):
        btc = next(m for m in self.markets if m.symbol == "btc_usdt")
        other = next(m for m in self.markets if m.symbol == "btc_usdc")
        self.engine.limits[btc.base_token].maximum = dec("100.1")
        first = self.make()
        self.assertEqual(first.market_id, btc.market_id)
        self.assertIsNone(self.engine.desired(other.market_id, "1", 1, self.wall))

    def test_seven_eur_asks_share_one_balance(self):
        markets, balances, limits, policies = synthetic_fixture(load_catalog(["ATrade"]))
        balances["EUR"] = "0.1"
        limits["EUR"] = {"min": "0", "target": "0.1", "max": "1"}
        engine = Portfolio(markets, balances, limits, policies, max_open_orders=14)
        for m in markets:
            engine.on_market_data(demo_snapshot(m), 1)
        for i in range(14):
            action = engine.plan(1, self.wall)
            if not action:
                break
        euro = markets[0].base_token
        self.assertLessEqual(engine.reserves()[0].get(euro, ZERO), dec("0.1"))
        engine.check_risk()

    def test_inventory_skew_applies_to_every_quote_currency(self):
        btc = next(m for m in self.markets if m.symbol == "btc_usdt")
        other = next(m for m in self.markets if m.symbol == "btc_usdc")
        before = [self.engine.desired(m.market_id, "1", 1, self.wall)[0] for m in (btc, other)]
        self.engine.balances[btc.base_token] += 50
        after = [self.engine.desired(m.market_id, "1", 1, self.wall)[0] for m in (btc, other)]
        self.assertTrue(all(a < b for a, b in zip(after, before)))

    def test_duplicate_oe_dc_fill_updates_ledger_once(self):
        o = self.make()
        m = self.engine.markets[o.market_id]
        self.seq += 1
        trade = demo_report(m, o, "F", "1", self.seq, cum=m.lot, fill_qty=m.lot)
        before = dict(self.engine.balances)
        self.engine.report(trade, 2)
        once = dict(self.engine.balances)
        self.engine.report(trade, 2.1)
        self.assertEqual(once, self.engine.balances)
        self.assertEqual(once[m.base_token], before[m.base_token] + m.lot)
        self.assertEqual(once[m.quote_token], before[m.quote_token] - o.price * m.lot - dec("0.0001"))

    def test_fill_during_cancel_waits_for_terminal(self):
        o = self.make()
        m = self.engine.markets[o.market_id]
        cancel = self.engine.plan(2, self.wall, stopping=True)
        self.seq += 1
        self.engine.report(demo_report(m, o, "F", "1", self.seq, cum=m.lot, fill_qty=m.lot), 2.1)
        self.assertEqual(o.pending, "cancel")
        self.assertIsNone(self.engine.plan(2.2, self.wall, stopping=True))
        self.seq += 1
        self.engine.report(demo_report(m, o, "4", "4", self.seq, request=dict(cancel.fields)[11]), 2.3)
        self.assertEqual(len(self.engine.active()), 0)

    def test_terminal_fill_then_cancel_reject_does_not_reopen(self):
        o = self.make()
        m = self.engine.markets[o.market_id]
        self.engine.plan(2, self.wall, stopping=True)
        self.seq += 1
        self.engine.report(demo_report(m, o, "F", "2", self.seq, cum=o.qty, fill_qty=o.qty), 2.1)
        self.engine.report(Message([(35, "9"), (11, o.request_id), (434, "1"), (102, "0")]), 2.2)
        self.assertEqual(self.engine.active(), [])

    def test_cancel_pending_rejection_retains_reservation(self):
        o = self.make()
        self.engine.plan(2, self.wall, stopping=True)
        before = self.engine.reserves()
        self.engine.report(Message([(35, "9"), (11, o.request_id), (434, "1"), (102, "3")]), 2.1)
        self.assertEqual(self.engine.reserves(), before)
        self.assertIsNone(self.engine.plan(2.2, self.wall, stopping=True))
        self.assertEqual(self.engine.plan(3, self.wall, stopping=True).kind, "F")

    def test_unknown_outcome_never_resubmits(self):
        action = self.engine.plan(1, self.wall)
        with self.assertRaises(Halt):
            self.engine.plan(10, self.wall)
        self.assertEqual(len(self.engine.orders), 1)

    def test_stale_market_cancellation_has_global_priority(self):
        o = self.make()
        action = self.engine.plan(17, self.wall)
        self.assertEqual((action.kind, action.market_id), ("F", o.market_id))

    def test_new_ask_cannot_cross_own_pending_bid(self):
        o = self.make()
        mid = o.market_id
        self.engine.books[mid].bids = {dec("97"): dec("100")}
        self.engine.books[mid].asks = {dec("99"): dec("100")}
        self.engine.plan(4, self.wall)
        self.assertEqual(o.pending, "cancel")
        for _ in range(6):
            action = self.engine.plan(4.1, self.wall)
            if not action:
                break
        self.assertFalse(any(x.side == "2" for x in self.engine.active(mid)))

    def test_empty_book_needs_explicit_external_seed(self):
        m = self.markets[0]
        self.engine.books[m.market_id].bids = {}
        self.engine.books[m.market_id].asks = {}
        self.assertIsNone(self.engine.desired(m.market_id, "1", 1, self.wall))
        policy = self.engine.policies[m.market_id]
        policy.fair_source = "external"
        self.engine.set_references({"prices": {m.symbol: {"price": "100", "market_id": m.market_id,
                "asof_utc": datetime.fromtimestamp(self.wall, timezone.utc).isoformat(), "source": "test"}}})
        self.assertIsNone(self.engine.desired(m.market_id, "1", 1, self.wall))
        policy.allow_empty_book = True
        self.assertIsNotNone(self.engine.desired(m.market_id, "1", 1, self.wall))

    def test_expired_future_or_wrong_market_reference_suppresses_quotes(self):
        m = self.markets[0]
        self.engine.policies[m.market_id].fair_source = "external"
        for age, mid in ((100, m.market_id), (-1, m.market_id), (0, "wrong")):
            self.engine.set_references({"prices": {m.symbol: {"price": "100", "market_id": mid,
                "asof_utc": datetime.fromtimestamp(self.wall-age, timezone.utc).isoformat(), "source": "test"}}})
            self.assertIsNone(self.engine.desired(m.market_id, "1", 1, self.wall))

    def test_external_seed_respects_one_sided_opposing_book(self):
        m = self.markets[0]
        p = self.engine.policies[m.market_id]
        p.fair_source, p.allow_empty_book = "external", True
        self.engine.set_references({"prices": {m.symbol: {"price": "100", "market_id": m.market_id,
            "asof_utc": datetime.fromtimestamp(self.wall, timezone.utc).isoformat(), "source": "test"}}})
        book = self.engine.books[m.market_id]
        book.bids, book.asks = {}, {dec("90"): dec("100")}
        price, qty = self.engine.desired(m.market_id, "1", 1, self.wall)
        self.assertLess(price, dec("90"))
        book.bids, book.asks = {dec("110"): dec("100")}, {}
        price, qty = self.engine.desired(m.market_id, "2", 1, self.wall)
        self.assertGreater(price, dec("110"))

    def test_incremental_multiple_markets_have_independent_bookseq(self):
        fields = [(35, "X"), (268, "2")]
        for i, m in enumerate(self.markets[:2]):
            fields.extend([(279, "1"), (269, "0")] + m.instrument() + [(270, "99"), (271, "50"), (21032, str(i + 5))])
        self.engine.on_market_data(Message(fields), 2)
        self.assertEqual(self.engine.books[self.markets[0].market_id].seq, 5)
        self.assertEqual(self.engine.books[self.markets[1].market_id].seq, 6)

    def test_fee_currency_mismatch_and_trade_bust_halt(self):
        o = self.make()
        m = self.engine.markets[o.market_id]
        self.seq += 1
        trade = demo_report(m, o, "F", "1", self.seq, cum=m.lot, fill_qty=m.lot)
        trade.fields = [(t, "WRONG" if t == 479 else v) for t, v in trade.fields]
        before = dict(self.engine.balances)
        with self.assertRaises(Halt):
            self.engine.report(trade, 2)
        self.assertEqual(self.engine.balances, before)
        with self.assertRaises(Halt):
            self.engine.report(demo_report(m, o, "H", "0", self.seq), 2)

    def test_status_cannot_hide_missing_fill_economics(self):
        o = self.make()
        m = self.engine.markets[o.market_id]
        with self.assertRaises(Halt):
            self.engine.report(demo_report(m, o, "I", "1", "S-query", cum=m.lot), 2)

    def test_parameter_change_halts_paused_market_cancels(self):
        o = self.make()
        changed = [replace(m, tick=m.tick*2) for m in self.markets]
        with self.assertRaises(Halt):
            self.engine.apply_metadata(changed)
        changed = [replace(m, paused=True) for m in self.markets]
        self.engine.apply_metadata(changed)
        self.assertEqual(self.engine.plan(2, self.wall).kind, "F")

    def test_price_jump_and_per_market_loss(self):
        m = self.markets[0]
        self.engine.desired(m.market_id, "1", 1, self.wall)
        self.engine.books[m.market_id].bids = {dec("90"): dec("100")}
        self.engine.books[m.market_id].asks = {dec("92"): dec("100")}
        with self.assertRaises(Halt):
            self.engine.desired(m.market_id, "1", 1, self.wall)
        self.setUp()
        m = self.markets[0]
        self.engine.pnl_delta[m.market_id][1] = dec("-26")
        with self.assertRaises(Halt):
            self.engine.desired(m.market_id, "1", 1, self.wall)

    def test_all_42_can_have_84_orders_with_one_ledger(self):
        markets, balances, limits, policies = synthetic_fixture(load_catalog())
        engine = Portfolio(markets, balances, limits, policies)
        for m in markets:
            engine.on_market_data(demo_snapshot(m), 1)
        for _ in range(84):
            action = engine.plan(1, self.wall)
            self.assertEqual(action.kind, "D")
            self.assertEqual(dict(action.fields)[18], "6")
        self.assertEqual(len(engine.active()), 84)
        self.assertEqual(len(engine.balances), 35)
        self.assertIsNone(engine.plan(1, self.wall))
        engine.check_risk()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_byte_framing_checksum_and_repeated_fields(self):
        fields = [(35, "X"), (268, "2"), (279, "0"), (269, "0"), (48, "a"), (271, "1"),
                  (279, "0"), (269, "1"), (48, "b"), (271, "2")]
        frame = Codec.encode(fields)
        msg = Codec.decode(frame)
        self.assertEqual(msg.groups(268, 279)[1][271], "2")
        with self.assertRaises(ProtocolError):
            Codec.decode(frame.replace(b"271=1", b"271=3"))
        reader = asyncio.StreamReader()
        task = asyncio.create_task(Codec.read(reader))
        reader.feed_data(frame[:15])
        await asyncio.sleep(0)
        reader.feed_data(frame[15:] + frame)
        reader.feed_eof()
        self.assertEqual((await task).get(35), "X")
        self.assertEqual((await Codec.read(reader)).get(35), "X")

    async def test_transport_gapfill_and_sequence_gap_halt(self):
        session = Session("MD", {"sender_comp_id": "MM"}, None, asyncio.Queue(), None)
        for kind, seq in (("0", 2), ("4", 1)):
            with self.assertRaises(Halt):
                session.validate(Message([(35, kind), (49, "CURATED"), (56, "MM"), (34, str(seq)), (52, timestamp())]))

    async def test_rate_limit_is_global(self):
        gate = SendGate(100)
        sent = []
        class Fake:
            async def send(self, kind, fields):
                sent.append(time.monotonic())
        await gate.send(Fake(), "D", [])
        await gate.send(Fake(), "F", [])
        self.assertGreaterEqual(sent[1] - sent[0], 0.009)

    async def test_journal_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.sqlite3"
            journal = Journal(path)
            journal.record("test", {"value": dec("1.2")})
            journal.close()
            with self.assertRaises(FileExistsError):
                Journal(path)


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_markets_live_path_on_in_memory_gateway(self):
        """42 markets, 3 roles, fragmented discovery, shared 84 quotes, no network."""
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        selected = load_catalog()
        markets, balances, limits, _ = synthetic_fixture(selected)
        rowdata = rows_for(markets)
        by_id = {m.market_id: m for m in markets}
        key = Ed25519PrivateKey.generate()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mock.local")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, algorithm=None))
        der = cert.public_bytes(serialization.Encoding.DER)
        stop = asyncio.Event()
        writes, orders, sessions = [], {}, {}
        execseq = [0]
        test = self

        class Gateway:
            def __init__(self, reader):
                self.reader, self.seq, self.role = reader, 1, None
            def get_extra_info(self, name):
                return self
            def getpeercert(self, binary_form):
                return der
            def reply(self, fields):
                wire = Codec.encode([fields[0], (49, "CURATED"), (56, "MM"), (34, str(self.seq)), (52, timestamp())] + fields[1:])
                self.seq += 1
                self.reader.feed_data(wire)
            def er(self, order, typ, status, request=None, fill=False):
                execseq[0] += 1
                m = by_id[order.market_id]
                fields = demo_report(m, order, typ, status, execseq[0], cum=order.cum,
                                     request=request, fill_qty=m.lot if fill else None).fields
                self.reply(fields)
                if "DC" in sessions:
                    sessions["DC"].reply(fields)
            def write(self, wire):
                msg = Codec.decode(wire)
                kind = msg.require(35)
                writes.append(kind)
                if kind == "A":
                    self.role = msg.require(57)
                    sessions[self.role] = self
                    payload = "\x01".join(msg.require(t) for t in (35,49,56,34,52)).encode()
                    key.public_key().verify(base64.b64decode(msg.require(96)), payload)
                    if self.role == "OE":
                        test.assertEqual(msg.require(21000), "Y")
                    self.reply([(35, "A"), (108, "5"), (141, "Y")])
                elif kind == "x":
                    self.reply(metadata_message(msg.require(320), rowdata[:20], 42, "N").fields)
                    self.reply(metadata_message(msg.require(320), rowdata[20:], 42, "Y").fields)
                elif kind == "AF":
                    self.reply([(35, "8"), (584, msg.require(584)), (37, "NONE"), (911, "0"), (912, "Y")])
                elif kind == "V":
                    test.assertEqual(msg.require(146), "42")
                    for m in markets:
                        self.reply(demo_snapshot(m, request=msg.require(262)).fields)
                elif kind == "D":
                    from portfolio import Order
                    test.assertEqual(self.role, "OE")
                    test.assertEqual(msg.require(18), "6")
                    order = Order(msg.require(11), msg.require(48), msg.require(54), dec(msg.require(44)),
                                  dec(msg.require(38)), dec(msg.require(38)), 0, 0)
                    order.oid = "simulated-" + order.clid
                    orders[order.oid] = order
                    self.er(order, "A", "A")
                    self.er(order, "0", "0")
                    if len(orders) == 84:
                        buy = next(o for o in orders.values() if o.side == "1")
                        buy.cum = by_id[buy.market_id].lot
                        self.er(buy, "F", "1", fill=True)
                        stop.set()
                elif kind == "F":
                    self.er(orders[msg.require(37)], "4", "4", request=msg.require(11))
                elif kind == "1":
                    self.reply([(35, "0"), (112, msg.require(112))])
            async def drain(self):
                pass
            def close(self):
                self.reader.feed_eof()
            async def wait_closed(self):
                pass

        async def connect(*args, **kwargs):
            reader = asyncio.StreamReader()
            return reader, Gateway(reader)

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            (folder / "ca.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            cfg = {"transport": "standalone", "exclusive_account": True, "max_application_messages_per_second": 100,
                   "initial_state": {"asof_utc": now.isoformat(), "exec_seq": 0, "balances": balances},
                   "asset_limits": limits, "strategy_defaults": {},
                   "quote_budgets": {m.quote_symbol: {"order_notional": "10", "max_loss_quote": "25"} for m in markets},
                   "connection": {"host": "mock.local", "port": 1, "sender_comp_id": "MM", "heartbeat_seconds": 5,
                       "api_key": key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex(),
                       "private_key_file": "key.pem", "ca_file": "ca.pem", "certificate_sha256": hashlib.sha256(der).hexdigest()}}
            path = folder / "run.sqlite3"
            with patch("fix_runtime.asyncio.open_connection", side_effect=connect):
                await asyncio.wait_for(run_connected(cfg, selected, folder, path, stop_event=stop), 12)
            db = sqlite3.connect(str(path))
            final = json.loads(db.execute("SELECT data FROM events WHERE kind='STOP'").fetchone()[0])
            db.close()
            self.assertTrue(final["confirmed_terminal"])
            self.assertEqual(writes.count("A"), 3)
            self.assertEqual(writes.count("D"), 84)
            self.assertEqual(writes.count("F"), 84)
            self.assertEqual(final["state"]["market_count"], 42)
            self.assertEqual(len(final["state"]["balances"]), 35)


if __name__ == "__main__":
    unittest.main()
