"""The example scripts run start to finish against the local stand-in gateway."""

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("quickfix")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from curated_fix import logon  # noqa: E402
from curated_fix.report import market_label  # noqa: E402
from fake_gateway import MARKET_IDS  # noqa: E402
from test_local_session import Gateway, write_key  # noqa: E402

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
BTC_ID, ETH_ID = MARKET_IDS["btc_usdt"], MARKET_IDS["eth_usdt"]
# How a line names a market: its Symbol with its market id (SecurityID 48), shortened.
BTC, ETH = market_label("btc_usdt", BTC_ID), market_label("eth_usdt", ETH_ID)


@pytest.fixture
def config(tmp_path):
    key = Ed25519PrivateKey.generate()
    gw = Gateway(tmp_path, MM01=logon.public_key_hex(key))
    write_key(tmp_path / "mm01.pem", key)
    ini = tmp_path / "config.ini"
    ini.write_text(f"""[gateway]
host = 127.0.0.1
port = {gw.port}
server_name = fix.fake.test
ca_file = {gw.cert}

[session]
sender_comp_id = MM01
key_file = mm01.pem
heartbeat = 5
reconnect_interval = 1

[market]
symbol = btc_usdt
""")
    yield ini
    gw.stop()


def run(script, *args, timeout=60):
    proc = subprocess.run([sys.executable, str(EXAMPLES / script), *args], capture_output=True, text=True,
                          timeout=timeout)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def test_place_and_cancel(config):
    out = run("place_and_cancel.py", "--config", str(config), "--qty", "0.02", "--price", "90")
    for line in [f"market {BTC}: tick 0.01, lot 0.0001, min notional 1 USDT",
                 "-> NewOrderSingle (D)", "ExecType=A (PENDING_NEW)", "accepted: OrderID 0x",
                 "ExecType=I (ORDER_STATUS)", "replaced: Price 89.99, OrderQty 0.0201, same OrderID: True",
                 "cancelled: OrdStatus 4, CloseReason cancel_intent", "0 live order(s) on btc_usdt",
                 "=== Logout"]:
        assert line in out, line
    assert "SecurityID=" not in out.split("<- ExecutionReport")[0]   # no [market] market_id: 48 not sent


def with_market_id(config, market_id):
    """config.ini with ``[market] market_id`` (the [market] section is the file's last)."""
    config.write_text(config.read_text() + f"market_id = {market_id}\n")
    return config


def test_place_and_cancel_with_the_market_id(config):
    # [market] market_id (any case): every request also sends SecurityID (48) and SecurityIDSource (22) = 8
    out = run("place_and_cancel.py", "--config", str(with_market_id(config, BTC_ID.upper().replace("0X", "0x"))),
              "--qty", "0.02", "--price", "90")
    sent = ["Symbol=btc_usdt", f"SecurityID={BTC_ID}", "SecurityIDSource=8"]   # in QuickFIX's field order
    for line in ["-> SecurityListRequest (x)", "-> NewOrderSingle (D)", "-> OrderCancelRequest (F)",
                 "-> OrderCancelReplaceRequest (G)", "-> OrderMassStatusRequest (AF)",
                 f"market {BTC}: tick 0.01", "replaced: Price 89.99", "cancelled: OrdStatus 4", "=== Logout"]:
        assert line in out, line
    requests = [x for x in out.splitlines() if " -> " in x and "Logon" not in x and "Heartbeat" not in x
                and "Logout" not in x and "OrderStatusRequest (H)" not in x]
    assert len(requests) == 5 and all(f" {s}" in x for x in requests for s in sent), requests


def test_a_market_id_of_another_market_is_refused(config):
    # eth_usdt's market id with [market] symbol btc_usdt: the AssetList finds no market (560 = 2)
    proc = subprocess.run([sys.executable, str(EXAMPLES / "place_and_cancel.py"), "--config",
                           str(with_market_id(config, ETH_ID)), "--qty", "0.02", "--price", "90"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"market 'btc_usdt' with market id {ETH_ID} not found (SecurityRequestResult 2)" in proc.stderr
    assert "NewOrderSingle" not in proc.stdout


def test_list_markets(config):
    out = run("list_markets.py", "--config", str(config))
    for line in ["(DC: TargetSubID=DC;", "-> SecurityListRequest (x)", "SecurityListRequestType=4",
                 f"btc_usdt        0  {BTC_ID}  tick 0.01, lot 0.0001, min notional 1 USDT, maker 0 / taker 10 bps",
                 f"eth_usdt        0  {ETH_ID}  tick 0.01, lot 0.001, min notional 1 USDT",
                 "=== Logout"]:
        assert line in out, line
    out = run("list_markets.py", "--config", str(config), "--market-id", ETH_ID)
    assert f"SecurityID={ETH_ID}" in out and "SecurityIDSource=8" in out and "SecurityListRequestType=0" in out
    assert f"btc_usdt        0  {BTC_ID}" not in out
    proc = subprocess.run([sys.executable, str(EXAMPLES / "list_markets.py"), "--config", str(config),
                           "btc_usdt", "--market-id", ETH_ID], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1 and "no market found (SecurityRequestResult 2)" in proc.stdout
    proc = subprocess.run([sys.executable, str(EXAMPLES / "list_markets.py"), "--config", str(config),
                           "--market-id", "0x12"], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1 and "bad request: market_id: 0x and 64 hex digits" in proc.stderr


def test_stop_and_oco(config):
    out = run("stop_and_oco.py", "--config", str(config), "--qty", "0.02", "--ref-price", "100")
    for line in ["1. stop-limit sell 0.02: trigger 90.00, limit 89.10",
                 "stop-limit accepted: OrderID 0x", "replaced: StopPx 80.00", "stop-limit: cancelled",
                 "2. market-if-touched buy 0.02: trigger 90.00", "TriggerPriceDirection D",
                 "3. OCO sell 0.02: take-profit stop-limit at 110.00, stop-loss stop-market at 90.00",
                 "-> NewOrderList (E)", "ListStatus (N)", "2 leg(s) cancelled; ListOrderStatus 6",
                 "limit with TP/SL accepted", "=== Logout"]:
        assert line in out, line
    assert "cleanup" not in out


def book_row(out, *cells):
    """Whether a printed book line reads ``bid size, bid | offer, offer size`` (blank cells left out)."""
    return any(line.split() == list(cells) for line in out.splitlines())


def test_market_data_subscription(config):
    # The fake gateway's script (tests/fake_gateway.py MD_SCRIPT) at depth 3.
    out = run("market_data.py", "--config", str(config), "--depth", "3", "--top", "3", "--seconds", "3")
    for line in ["[MM01-MD] connecting to 127.0.0.1:", "(MD: TargetSubID=MD; TLS via bridge, server name fix.fake.test;",
                 "-> Logon (A)", "TargetSubID=MD", "logged on as MM01 (MD session;",
                 "-> MarketDataRequest (V)  MDReqID=", "SubscriptionRequestType=1 (SNAPSHOT_AND_UPDATES) MarketDepth=3",
                 "<- MarketDataSnapshotFullRefresh (W)  MDReqID=",
                 f"Symbol={BTC} MarketType=0 BookSeq=841 NoMDEntries=7 [BID 64999.5 x 0.42]",
                 f"{BTC} snapshot (W), BookSeq 841",
                 f"{BTC} last trade: 0.004 @ 65000, aggressor buyer, TradeID 7351-1-0",
                 f"[CHANGE BID {BTC} 64999.5 x 0.38 BookSeq=842]", f"{BTC} change (X), BookSeq 842",
                 f"{BTC} trade: 0.13 @ 65000.25, aggressor buyer, TradeID 7351-2-0",
                 # Deletes first; a level leaving the top 3 is deleted, the one coming in is new
                 f"[DELETE OFFER {BTC} 65000.25 BookSeq=843] [NEW OFFER {BTC} 65002 x 3 BookSeq=843]",
                 f"[DELETE BID {BTC} 64998.5 BookSeq=844] [NEW BID {BTC} 64999.75 x 0.1 BookSeq=844]",
                 f"{BTC} snapshot (W) again: the book is replaced, BookSeq 849",
                 "(no bids or offers)", "no bids or offers: the book is empty or not available",
                 f"{BTC} snapshot (W) again: the book is replaced, BookSeq 850",
                 "=== MarketDataRequest: unsubscribe (263 = 2)", "SubscriptionRequestType=2 (DISABLE_PREVIOUS_SNAPSHOT)",
                 "=== Logout"]:
        assert line in out, line
    assert book_row(out, "0.42", "64999.5", "|", "65000.25", "0.13")     # the first W
    assert book_row(out, "0.8", "64998.5", "|", "65001", "1.1")          # its third level; 64998 is past depth 3
    assert not book_row(out, "2", "64998", "|", "65002", "3")
    assert book_row(out, "0.38", "64999.5", "|", "65000.25", "0.13")     # the Change
    assert book_row(out, "0.1", "64999.75", "|", "65000.5", "0.7")       # the New after the Delete
    assert book_row(out, "0.5", "64999.6", "|", "65000.5", "0.9")        # the fresh W replaced the book
    assert "!!" not in out
    assert out.index("BookSeq 849") < out.index("no bids or offers: the book") < out.index("BookSeq 850")
    assert out.count("TradeID 7351-2-0") == 1  # a W repeating the last trade does not print it again


def test_market_data_snapshot_of_two_symbols(config):
    out = run("market_data.py", "--config", str(config), "--snapshot", "btc_usdt", "eth_usdt", "--depth", "1",
              "--types", "bid,offer")
    for line in ["SubscriptionRequestType=0 (SNAPSHOT) MarketDepth=1 AggregatedBook=Y (YES) NoRelatedSym=2 "
                 "Symbol=btc_usdt Symbol=eth_usdt NoMDEntryTypes=2 MDEntryType=0 (BID) MDEntryType=1 (OFFER)",
                 f"{BTC} snapshot (W), BookSeq 841", f"{ETH} snapshot (W), BookSeq 120", "=== Logout"]:
        assert line in out, line
    assert book_row(out, "0.42", "64999.5", "|", "65000.25", "0.13")
    assert book_row(out, "4", "3199.9", "|", "3200.1", "2.5")
    assert not book_row(out, "1.2", "64999", "|", "65000.5", "0.7")      # depth 1
    assert "trade" not in out and "unsubscribe" not in out


def test_market_data_refused(config):
    proc = subprocess.run([sys.executable, str(EXAMPLES / "market_data.py"), "--config", str(config), "xyz_usdt"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "<- MarketDataRequestReject (Y)" in proc.stdout
    assert "request refused: MDReqRejReason 0 (UNKNOWN_SYMBOL), Text 'unknown symbol xyz_usdt'" in proc.stdout
    assert "unsubscribe" not in proc.stdout
    proc = subprocess.run([sys.executable, str(EXAMPLES / "market_data.py"), "--config", str(config),
                           "--types", "bid,8"], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1 and "bad request: entry type" in proc.stderr
    assert "logged on" not in proc.stdout


def test_market_data_with_the_market_id(config):
    out = run("market_data.py", "--config", str(with_market_id(config, BTC_ID)), "--snapshot", "btc_usdt",
              "eth_usdt", "--depth", "1", "--types", "bid,offer")
    # [market] symbol's entry also carries SecurityID (48) and 22 = 8; the others name theirs by Symbol
    assert f"NoRelatedSym=2 Symbol=btc_usdt SecurityID={BTC_ID} SecurityIDSource=8 Symbol=eth_usdt NoMDEntryTypes=2" \
        in out
    assert f"{BTC} snapshot (W), BookSeq 841" in out and f"{ETH} snapshot (W), BookSeq 120" in out


def test_listen_reconciles_after_logon(config):
    out = run("listen.py", "--config", str(config), "--duration", "2", "--cancel-on-disconnect")
    assert "CancelOnDisconnect=Y" in out
    assert "reconciled: 0 live order(s)" in out


def test_cross_two_market_makers(tmp_path):
    keys = {name: Ed25519PrivateKey.generate() for name in ("MM01", "MM02")}
    gw = Gateway(tmp_path, **{name: logon.public_key_hex(k) for name, k in keys.items()})
    try:
        inis = []
        for name, key in keys.items():
            write_key(tmp_path / f"{name}.pem", key)
            ini = tmp_path / f"{name}.ini"
            ini.write_text(f"[gateway]\nhost = 127.0.0.1\nport = {gw.port}\nca_file = {gw.cert}\n"
                           f"[session]\nsender_comp_id = {name}\nkey_file = {name}.pem\n")
            inis.append(str(ini))
        out = run("cross.py", "--maker-config", inis[0], "--taker-config", inis[1], "--qty", "0.03",
                  "--price", "101")
        for line in ["[maker] -> NewOrderSingle (D)", "ExecInst=6 (PARTICIPATE_DO_NOT_INITIATE)",
                     "[taker] -> NewOrderSingle (D)", "TimeInForce=3 (IMMEDIATE_OR_CANCEL)",
                     "taker fill: LastQty 0.03 @ LastPx 101 (taker)",
                     "taker order over: OrdStatus 2, CumQty 0.03",
                     "maker fill: LastQty 0.03 @ LastPx 101 (maker)", "=== Logout"]:
            assert line in out, line
        assert "cancel what is left" not in out
    finally:
        gw.stop()
