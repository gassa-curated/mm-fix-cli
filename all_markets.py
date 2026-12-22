#!/usr/bin/env python3
"""All observed Curated app markets. Default is a wholly offline simulation."""
import argparse
import asyncio
import json
import logging
import os
import re
import signal
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from catalog import (HERE, Market, MetadataCollector, asset_names, load_catalog,
                     resolve_markets)
from fix_codec import Message
from fix_runtime import Halt, Journal, Session, ZERO, dec, fmt, uid
from portfolio import Portfolio, utc_seconds

LOG = logging.getLogger("curated-all")


def market_data_request(markets, request_id, subscribe=True, depth=20):
    fields = [(262, request_id), (263, "1" if subscribe else "0"), (264, str(depth)),
              (265, "1"), (266, "Y"), (267, "2"), (269, "0"), (269, "1"), (146, str(len(markets)))]
    for market in markets:
        fields.extend(market.instrument())
    return fields


class SendGate:
    """One account-wide application-message limit; cancellations get priority."""
    def __init__(self, rate):
        self.rate = float(rate)
        if not 0 < self.rate <= 100:
            raise Halt("max_application_messages_per_second must be >0 and <=100")
        self.next_at = 0.0

    def ready(self):
        return time.monotonic() >= self.next_at

    async def send(self, session, kind, fields):
        delay = self.next_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        await session.send(kind, fields)
        self.next_at = time.monotonic() + 1 / self.rate


def load_credentials(connection, config_dir):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    cfg = dict(connection)
    for field in ("private_key_file", "ca_file"):
        cfg[field] = str((config_dir / cfg[field]).resolve())
    if not re.fullmatch(r"[!-~]{1,32}", cfg["sender_comp_id"]):
        raise Halt("invalid registered SenderCompID")
    if not 5 <= int(cfg.get("heartbeat_seconds", 5)) <= 60:
        raise Halt("heartbeat_seconds must be 5..60")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", cfg["certificate_sha256"].replace(":", "")):
        raise Halt("invalid certificate fingerprint")
    password = os.environ.get("CURATED_KEY_PASSWORD")
    key = serialization.load_pem_private_key(Path(cfg["private_key_file"]).read_bytes(), password.encode() if password else None)
    if not isinstance(key, Ed25519PrivateKey):
        raise Halt("requires Ed25519 private key")
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    if cfg["api_key"].lower().removeprefix("0x") != public:
        raise Halt("API public key does not match private key")
    cfg["api_key"] = public
    return cfg, key


async def next_event(queue, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Halt("response timeout")
    role, msg = await asyncio.wait_for(queue.get(), remaining)
    if role == "ERROR":
        raise Halt(msg)
    return role, msg


def old_execution(msg, baseline):
    return msg.get(35) == "8" and msg.get(17, "").isdigit() and int(msg.require(17)) <= baseline


async def discover(dc, queue, gate, baseline=None):
    reqid = uid()
    collector = MetadataCollector(reqid)
    await gate.send(dc, "x", [(320, reqid), (559, "4")])
    deadline = time.monotonic() + 15
    while not collector.done:
        role, msg = await next_event(queue, deadline)
        if role == "DC" and msg.require(35) == "y":
            collector.accept(msg)
        elif msg.require(35) == "8" and (baseline is None or old_execution(msg, baseline)):
            continue
        else:
            raise Halt("unexpected discovery event: %s %s" % (msg.get(35), msg.get(58)))
    return collector.rows


async def require_empty_account(dc, queue, gate, baseline):
    request = uid()
    await gate.send(dc, "AF", [(584, request), (585, "7")])
    deadline = time.monotonic() + 15
    while True:
        role, msg = await next_event(queue, deadline)
        if msg.require(35) == "8" and msg.get(584) == request:
            if msg.require(911) != "0" or msg.require(37) != "NONE" or msg.require(912) != "Y":
                raise Halt("existing account orders; reconcile before starting")
            return
        if not old_execution(msg, baseline):
            raise Halt("account activity after baseline; reconcile before starting")


def policies_for(markets, cfg):
    result = {}
    for m in markets:
        if m.quote_symbol not in cfg["quote_budgets"]:
            raise Halt("missing quote-currency budget: " + m.quote_symbol)
        result[m.symbol] = dict(cfg["strategy_defaults"], **cfg["quote_budgets"][m.quote_symbol])
        result[m.symbol].update(cfg.get("market_overrides", {}).get(m.symbol, {}))
    return result


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")


async def run_connected(cfg, selected, config_dir, journal_path, mode="live", output=None, stop_event=None):
    live = mode == "live"
    baseline = None
    if live:
        if cfg.get("exclusive_account") is not True:
            raise Halt("requires dedicated account; OE COD cancels account-wide orders/algorithms")
        initial = cfg["initial_state"]
        baseline = initial["exec_seq"]
        if not isinstance(baseline, int) or baseline < 0:
            raise Halt("invalid reconciled execution cursor")
        if not 0 <= time.time() - utc_seconds(initial["asof_utc"]) <= 60:
            raise Halt("balances and cursor must be reconciled within 60 seconds")
        # Explicitly reject incomplete templates before opening a connection.
        if any(v is None for v in initial["balances"].values()):
            raise Halt("fill all initial balances; null is not a balance")
        for limit in cfg["asset_limits"].values():
            if limit.get("target") is None:
                raise Halt("fill asset inventory limits before live mode")
    transport = cfg.get("transport", "quickfix")
    if transport == "quickfix":
        from quickfix_adapter import create_session_factory
        make_session = create_session_factory(cfg, config_dir, journal_path)
    elif transport == "standalone":
        connection, key = load_credentials(cfg["connection"], config_dir)
        make_session = lambda role, queue, journal: Session(role, connection, key, queue, journal)
    else:
        raise Halt("unknown transport: " + str(transport))
    gate = SendGate(cfg.get("max_application_messages_per_second", 4))
    probe_interval = float(cfg.get("snapshot_interval_seconds", 3))
    meta_interval = float(cfg.get("metadata_interval_seconds", 30))
    stale = float(cfg.get("stale_seconds", 15))
    response_timeout = float(cfg.get("response_timeout_seconds", 10))
    if (not 0 < probe_interval < stale <= 3600 or not 0 < response_timeout <= stale or
            not 1 <= meta_interval <= 3600 or gate.rate * probe_interval < 2):
        raise Halt("invalid timing/rate configuration")
    depth = int(cfg.get("market_depth", 20))
    if not 1 <= depth <= 500:
        raise Halt("market_depth must be 1..500")
    queue = asyncio.Queue()
    journal = Journal(journal_path)
    sessions, engine = [], None
    clean, oe_opened = False, False
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals = stop_event is None
    if installed_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
    try:
        journal.record("START", {"mode": mode, "transport": transport, "symbols": [m["symbol"] for m in selected]})
        dc = make_session("DC", queue, journal)
        sessions.append(dc)
        await dc.start()
        rows = await discover(dc, queue, gate, baseline)
        if output:
            write_json(output, {"received_at_utc": datetime.now(timezone.utc).isoformat(),
                               "raw_fix_instruments": [{str(t): v for t, v in row.items()} for row in rows]})
        markets = resolve_markets(rows, selected, cfg.get("manual_metadata", {}))
        if output:
            write_json(output, {"received_at_utc": datetime.now(timezone.utc).isoformat(),
                               "markets": [asdict(m) for m in markets],
                               "asset_symbols": {s: sorted(ids) for s, ids in asset_names(markets).items()}})
        if not live:
            LOG.info("resolved %d unique markets; no OE session opened", len(markets))
            clean = True
            return
        await require_empty_account(dc, queue, gate, baseline)
        engine = Portfolio(markets, initial["balances"], cfg["asset_limits"], policies_for(markets, cfg),
                           baseline, stale, cfg.get("ack_timeout_seconds", 8),
                           cfg.get("reference_max_age_seconds", 15), min(cfg.get("max_open_orders", 84), 2 * len(markets)))
        journal.record("RESOLVED_MARKETS", [asdict(m) for m in markets])
        journal.record("INITIAL_STATE", initial)
        md = make_session("MD", queue, journal)
        sessions.append(md)
        await md.start()
        subscription = uid()
        await gate.send(md, "V", market_data_request(markets, subscription, depth=depth))
        initial_remaining = set(engine.markets)
        initial_deadline = time.monotonic() + response_timeout
        # Wait for a snapshot for EVERY selected market before opening OE/COD.
        while initial_remaining:
            role, msg = await next_event(queue, initial_deadline)
            if role == "MD" and msg.require(35) in ("W", "X") and msg.require(262) == subscription:
                changed = engine.on_market_data(msg, time.monotonic())
                if msg.require(35) == "W":
                    initial_remaining -= changed
            elif role == "DC" and old_execution(msg, baseline):
                continue
            else:
                raise Halt("initial subscription failed or account changed: " + str(msg.get(58)))
        oe = make_session("OE", queue, journal)
        sessions.append(oe)
        oe_opened = True
        await oe.start()
        now = time.monotonic()
        next_probe, next_meta, next_reference = now + probe_interval, now + meta_interval, now
        probe = None
        meta = None
        shutdown_at = None
        reference_path = config_dir / cfg["reference_file"] if cfg.get("reference_file") else None
        reference_error = None
        while True:
            now = time.monotonic()
            if stop.is_set() and shutdown_at is None:
                shutdown_at = now
                LOG.info("stopping: canceling %d orders", len(engine.active()))
            # Check deadlines even under a busy receive stream.
            if probe and now > probe["deadline"]:
                raise Halt("snapshot refresh incomplete; missing markets: " + str(sorted(probe["remaining"])))
            if meta and now > meta[1]:
                raise Halt("metadata refresh timeout")
            processed = 0
            while not queue.empty() and processed < 1000:
                role, msg = queue.get_nowait()
                processed += 1
                if role == "ERROR":
                    raise Halt(msg)
                journal.record("RX", {"session": role, "fields": msg.fields})
                if role == "MD":
                    request = msg.get(262)
                    if msg.require(35) not in ("W", "X") or request not in (subscription, probe["id"] if probe else None):
                        raise Halt("market data rejected/unavailable: " + str(msg.get(58)))
                    changed = engine.on_market_data(msg, time.monotonic())
                    if probe and request == probe["id"]:
                        if msg.require(35) != "W":
                            raise Halt("snapshot request returned incremental")
                        probe["remaining"] -= changed
                        if not probe["remaining"]:
                            probe = None
                elif role == "DC" and msg.require(35) == "y":
                    if meta is None:
                        raise Halt("unsolicited metadata response")
                    if meta[0].accept(msg):
                        refreshed = resolve_markets(meta[0].rows, selected, cfg.get("manual_metadata", {}))
                        engine.apply_metadata(refreshed)
                        meta = None
                elif role in ("OE", "DC"):
                    engine.report(msg, time.monotonic())  # OE/DC copies dedup by account ExecID.
                    journal.record("STATE", engine.snapshot())
                else:
                    raise Halt("unrecognized session role")
            if not queue.empty():
                await asyncio.sleep(0)
                continue
            now, wall = time.monotonic(), time.time()
            if reference_path and now >= next_reference:
                next_reference = now + 0.5
                try:
                    engine.set_references(json.loads(reference_path.read_text()))
                    reference_error = None
                except (OSError, ValueError, Halt) as exc:
                    engine.references = {}
                    if str(exc) != reference_error:
                        LOG.warning("external references invalidated: %s", exc)
                        reference_error = str(exc)
            if gate.ready():
                action = engine.plan(now, wall, stopping=shutdown_at is not None, allow_new=False)
                if action:
                    journal.record("STATE_BEFORE_SEND", engine.snapshot())
                    await gate.send(oe, action.kind, action.fields)
                elif shutdown_at is None and now >= next_probe and probe is None:
                    reqid = uid()
                    probe = {"id": reqid, "remaining": set(engine.markets), "deadline": now + response_timeout}
                    await gate.send(md, "V", market_data_request(markets, reqid, subscribe=False, depth=depth))
                    next_probe = now + probe_interval
                elif shutdown_at is None and now >= next_meta and meta is None:
                    collector = MetadataCollector(uid())
                    meta = (collector, now + response_timeout)
                    await gate.send(dc, "x", [(320, collector.request_id), (559, "4")])
                    next_meta = now + meta_interval
                elif shutdown_at is None:
                    action = engine.plan(now, wall)
                    if action:
                        engine.check_risk()
                        journal.record("STATE_BEFORE_SEND", engine.snapshot())
                        await gate.send(oe, action.kind, action.fields)
            if shutdown_at is not None:
                if not engine.active():
                    clean = True
                    break
                deadline = max(30, 2 * engine.max_open_orders / gate.rate + engine.ack_timeout)
                if now - shutdown_at > deadline:
                    raise Halt("shutdown cancellation unconfirmed")
            await asyncio.sleep(0.02)
    finally:
        for session in sorted(sessions, key=lambda s: s.role != "OE"):
            await session.close()
        journal.record("STOP", {"confirmed_terminal": clean, "oe_opened": oe_opened,
                                "state": engine.snapshot() if engine else None})
        journal.close()
        if installed_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
        if oe_opened and not clean:
            LOG.error("orders may remain; OE closed to trigger account-wide COD; reconcile before restart")


def synthetic_fixture(selected):
    """Only offline: fabricated IDs, prices, fees and balances, NEVER live inputs."""
    names = sorted({s for row in selected for s in row["pair"].split("/")})
    tokens = {s: "0x" + format(i + 1, "064x") for i, s in enumerate(names)}
    markets, policies = [], {}
    bases = {row["pair"].split("/")[0] for row in selected}
    for i, row in enumerate(selected):
        base, quote = row["pair"].split("/")
        markets.append(Market("0x" + format(1000 + i, "064x"), row["symbol"], base, quote,
                              tokens[base], tokens[quote], quote, dec("0.01"), dec("0.001"),
                              dec("1"), dec("2"), dec("20"), False, tuple(row["apps"])))
        policies[row["symbol"]] = {"order_notional": "10", "max_loss_quote": "25"}
    balances = {s: "100" if s in bases else "100000" for s in names}
    limits = {s: {"min": "0", "target": balances[s], "max": "200" if s in bases else None} for s in names}
    return markets, balances, limits, policies


def demo_snapshot(m, seq=1, request="demo"):
    return Message([(35, "W"), (262, request)] + m.instrument() + [(21032, str(seq)), (268, "2"),
                   (269, "0"), (270, "99"), (271, "100"), (269, "1"), (270, "101"), (271, "100")])


def demo_report(m, o, typ, status, exec_id, cum=None, request=None, fill_qty=None):
    cum = o.cum if cum is None else dec(cum)
    leaves = ZERO if status in ("2", "4", "8", "C") else o.qty - cum
    fields = [(35, "8"), (37, o.oid or "simulated-" + o.clid), (11, request or o.clid),
              (17, str(exec_id)), (150, typ), (39, status)] + m.instrument() + [
              (54, o.side), (38, fmt(o.qty)), (14, fmt(cum)), (151, fmt(leaves))]
    if typ == "F":
        fields += [(32, fmt(fill_qty)), (31, fmt(o.price)), (12, "0.0001"), (13, "3"), (479, m.currency), (851, "1")]
    return Message(fields)


def demo(selected, output=None):
    markets, balances, limits, policies = synthetic_fixture(selected)
    engine = Portfolio(markets, balances, limits, policies, max_open_orders=2 * len(markets))
    for m in markets:
        engine.on_market_data(demo_snapshot(m), 1)
    seq, quotes = 0, []
    for i in range(2 * len(markets)):
        action = engine.plan(1 + i * 0.001, time.time())
        if action is None or action.kind != "D":
            raise Halt("offline demonstration failed to quote all markets")
        o = engine.orders[dict(action.fields)[11]]
        m = engine.markets[o.market_id]
        seq += 1
        engine.report(demo_report(m, o, "0", "0", seq), 1)
        quotes.append({"symbol": m.symbol, "side": o.side, "price": fmt(o.price), "quantity": fmt(o.qty)})
    first = engine.active()[0]
    m = engine.markets[first.market_id]
    seq += 1
    trade = demo_report(m, first, "F", "1", seq, cum=m.lot, fill_qty=m.lot)
    engine.report(trade, 2)
    engine.report(trade, 2.1)
    cancels = 0
    while engine.active():
        action = engine.plan(3 + cancels * 0.001, time.time(), stopping=True)
        if not action:
            raise Halt("offline cancellation stalled")
        o = engine.orders[engine.requests[dict(action.fields)[11]]]
        seq += 1
        engine.report(demo_report(engine.markets[o.market_id], o, "4", "4", seq, request=o.request_id), 3)
        cancels += 1
    result = {"mode": "OFFLINE_SYNTHETIC_NOT_MARKET_PRICES", "markets": len(markets), "quotes": quotes,
              "confirmed_cancels": cancels, "remaining_orders": len(engine.active()), "state": engine.snapshot()}
    if output:
        write_json(output, result)
    print("OFFLINE: fabricated prices, IDs and balances; no exchange connection")
    print("Markets: %d | initial post-only quotes: %d | confirmed cancels: %d" % (len(markets), len(quotes), cancels))
    for m in markets:
        print("%-14s %s" % (m.symbol, ", ".join(m.apps)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("demo", "list", "discover", "live"), default="demo")
    parser.add_argument("--apps", nargs="+", help='Optional app selection, e.g. --apps Maple "Wallet Hub"')
    parser.add_argument("--config", type=Path)
    parser.add_argument("--transport", choices=("quickfix", "standalone"), help="Connected mode defaults to repository QuickFIX client")
    parser.add_argument("--fix-config", type=Path, help="Optional existing examples/python config.ini for connection and key settings")
    parser.add_argument("--fix-python", type=Path, help="Use this examples/python source tree instead of the bundled snapshot")
    parser.add_argument("--journal", type=Path, default=Path("state/run.sqlite3"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        selected = load_catalog(args.apps)
        if args.mode == "list":
            for m in selected:
                print(m["pair"], ", ".join(m["apps"]))
            print("Unique markets:", len(selected))
        elif args.mode == "demo":
            demo(selected, args.output)
        else:
            if not args.config:
                parser.error("--config is required for discover/live")
            cfg = json.loads(args.config.read_text())
            if args.transport:
                cfg["transport"] = args.transport
            if args.fix_config:
                cfg["fix_config_file"] = str(args.fix_config.resolve())
            if args.fix_python:
                cfg["fix_python_path"] = str(args.fix_python.resolve())
            asyncio.run(run_connected(cfg, selected, args.config.resolve().parent,
                                      args.journal, args.mode, args.output))
    except Exception as exc:
        LOG.error("HALTED: %s", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
