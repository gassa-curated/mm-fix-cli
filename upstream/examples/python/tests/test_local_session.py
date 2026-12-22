"""The whole client against a local stand-in gateway (tests/fake_gateway.py): TLS through the
bridge with a pinned self-signed certificate, the signed Logon, a request and its report,
a refused Logon, a certificate that does not verify, and a reconnect that signs again."""

import io
import json
import select
import subprocess
import sys
import threading
from pathlib import Path

import pytest

quickfix = pytest.importorskip("quickfix")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from curated_fix import logon  # noqa: E402
from curated_fix import messages as m  # noqa: E402
from curated_fix.config import Config  # noqa: E402
from curated_fix.report import md_entries  # noqa: E402
from curated_fix.session import FixSession, LogonError  # noqa: E402

from fake_gateway import MARKET_IDS, self_signed  # noqa: E402

HERE = Path(__file__).resolve().parent


def write_key(path, key):
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    return path


class Gateway:
    """The fake gateway in its own process."""

    def __init__(self, workdir: Path, **api_keys):
        self.workdir = workdir
        args = [f"{comp_id}={key}" for comp_id, key in api_keys.items()]
        self.proc = subprocess.Popen([sys.executable, str(HERE / "fake_gateway.py"), str(workdir), *args],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        ready = select.select([self.proc.stdout], [], [], 20)[0]
        if not ready:
            self.stop()
            raise RuntimeError("the fake gateway did not start within 20 s")
        info = json.loads(self.proc.stdout.readline())
        self.port, self.cert = info["port"], Path(info["cert"])

    @property
    def logons(self):
        path = self.workdir / "logons.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def stop(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)


@pytest.fixture
def setup(tmp_path):
    key = Ed25519PrivateKey.generate()
    gw = Gateway(tmp_path, MM01=logon.public_key_hex(key))
    # By address, sending the stand-in's name (it chooses nothing); every kind connects here.
    cfg = Config(host="127.0.0.1", port=gw.port, server_name="fix.fake.test", sender_comp_id="MM01",
                 key_file=write_key(tmp_path / "mm01.pem", key),
                 ca_file=gw.cert, heartbeat=5, reconnect_interval=1, logon_timeout=5,
                 store_dir=tmp_path / "store", log_dir=tmp_path / "logs")
    yield gw, cfg, tmp_path
    gw.stop()


def test_logon_order_cancel_logout(setup):
    gw, cfg, tmp = setup
    out = io.StringIO()
    with FixSession(cfg, cancel_on_disconnect=True, out=out) as s:
        assert s.logged_on
        order = s.send(m.limit("btc_usdt", "buy", "0.01", "90"))
        new = s.wait_report(order.cl_ord_id, "0", timeout=5)
        assert new[39] == "0" and new[37].startswith("0x")
        cxl = s.send(m.cancel(order.cl_ord_id, "btc_usdt", "buy"))
        done = s.wait_report(cxl.cl_ord_id, "4", timeout=5)
        assert done[21017] == "cancel_intent"
    assert len(gw.logons) == 1
    first = gw.logons[0]
    assert first["553"] == logon.public_key_hex(logon.load_private_key(cfg.key_file))
    assert first["95"] == "88" and first["21000"] == "Y" and first["57"] == "OE"
    text = out.getvalue()
    assert "logged on as MM01" in text
    assert "ExecutionReport (8)  ExecType=0 (NEW) OrdStatus=0 (NEW)" in text
    assert "CloseReason=cancel_intent" in text
    log = (tmp / "logs" / "MM01.messages.log").read_text()
    assert "96=<signature>" in log and "35=D" in log


def test_three_session_kinds_side_by_side(setup):
    gw, cfg, tmp = setup
    out = io.StringIO()
    md_cfg, dc_cfg = cfg.with_kind("market_data"), cfg.with_kind("drop_copy")
    # One host, port and key; the Logon's TargetSubID (57) names the kind.
    assert {(c.host, c.port, c.target_comp_id) for c in (cfg, md_cfg, dc_cfg)} == {(cfg.host, cfg.port, "CURATED")}
    assert [c.target_sub_id for c in (cfg, md_cfg, dc_cfg)] == ["OE", "MD", "DC"]
    with FixSession(cfg, out=out) as oe, FixSession(md_cfg, out=out) as md, FixSession(dc_cfg, out=out) as dc:
        assert oe.logged_on and md.logged_on and dc.logged_on and (md.name, dc.name) == ("MM01-MD", "MM01-DC")
        # the gateway's Logon answers: SenderCompID CURATED, no SenderSubID (50)
        for s in (oe, md, dc):
            answer = s.wait(lambda x: x.msg_type == "A", timeout=5, what="Logon")
            assert answer[49] == "CURATED" and 50 not in answer
        # each kind takes its own messages; the other gets BusinessMessageReject 380 = 3
        j = oe.request(m.market_data_request("btc_usdt", 1), lambda x: x.msg_type == "j", timeout=5)
        assert j[380] == "3" and j[372] == "V" and "use MD" in j[58]
        j = md.request(m.limit("btc_usdt", "buy", "0.01", "90"), lambda x: x.msg_type == "j", timeout=5)
        assert j[380] == "3" and j[372] == "D" and "use OE" in j[58]
        j = dc.request(m.limit("btc_usdt", "buy", "0.01", "90"), lambda x: x.msg_type == "j", timeout=5)
        assert j[380] == "3" and j[372] == "D" and j[58] == "D is not taken on DC sessions; use OE"
        sub = m.market_data_request("btc_usdt", 1, ["bid", "offer"])
        w = md.request(sub, lambda x: x.msg_type == "W", timeout=5)
        assert w[262] == sub.get(262) and w[21032] == "841" and w[21009] == "0" and w[49] == "CURATED"
        x = md.wait(lambda x: x.msg_type == "X", timeout=5, what="X")
        entry = md_entries(x)[0]
        assert entry[21009] == "0" and 270 in entry   # MarketType inside the entry does not cut it short
        md.send(m.market_data_unsubscribe(sub))
        order = oe.send(m.limit("btc_usdt", "buy", "0.01", "90"))
        new = oe.wait_report(order.cl_ord_id, "0", timeout=5)
        assert new[55] == "btc_usdt" and new[21009] == "0"
    assert [x["553"] for x in gw.logons] == [oe.api_key] * 3
    assert [x["57"] for x in gw.logons] == ["OE", "MD", "DC"]      # 57 arrived on every Logon
    # sequence numbers and logs kept apart, per kind
    assert all((tmp / "store" / name).is_dir() for name in ("MM01", "MM01-MD", "MM01-DC"))
    md_log = (tmp / "logs" / "MM01-MD.messages.log").read_text()
    assert "35=V" in md_log and "|56=CURATED|" in md_log and "CURATED-MD" not in md_log
    assert "|35=A|" in md_log and "|57=MD|" in md_log
    assert "35=V" in (tmp / "logs" / "MM01.messages.log").read_text()       # the refused one
    assert "logged on as MM01 (MD session;" in out.getvalue()
    assert "(DC: TargetSubID=DC; TLS via bridge, server name fix.fake.test;" in out.getvalue()


def test_a_market_type_with_no_market_is_refused(setup):
    gw, cfg, tmp = setup
    with FixSession(cfg.with_kind("market_data"), out=io.StringIO()) as md:
        # MarketType (21009) right after Symbol in the related-symbol entry; the dictionary takes it there
        sub = m.market_data_request("btc_usdt", 1, ["bid"])
        fields = tuple(f for pair in sub.fields for f in ([pair, (21009, "1")] if pair[0] == 55 else [pair]))
        y = md.request(m.Request("V", fields), lambda x: x.msg_type == "Y", timeout=5)
        assert y[281] == "0" and y[58] == "no market btc_usdt with MarketType 1"


BTC_ID, ETH_ID = MARKET_IDS["btc_usdt"], MARKET_IDS["eth_usdt"]
UNKNOWN_ID = "0x" + "ee" * 32


def names_market(msg, symbol, market_id):
    """Whether ``msg`` names the market by 55, 21009 = 0, 48 = the market id and 22 = 8 (QuickFIX writes
    a message's body fields in tag order, so they are not checked to be in a row here)."""
    return (msg[55], msg[21009], msg[48], msg[22]) == (symbol, "0", market_id, "8")


def test_the_market_id_is_on_every_message_that_names_a_market(setup):
    gw, cfg, tmp = setup
    with FixSession(cfg, out=io.StringIO()) as oe, FixSession(cfg.with_kind("market_data"), out=io.StringIO()) as md:
        # ExecutionReport: 48 = the market id and 22 = 8, right after 55 and 21009
        order = oe.send(m.limit("btc_usdt", "buy", "0.01", "90"))
        new = oe.wait_report(order.cl_ord_id, "0", timeout=5)
        assert names_market(new, "btc_usdt", BTC_ID)
        # SecurityList (y): each entry
        y = oe.request(m.asset_list(), lambda x: x.msg_type == "y", timeout=5)
        listed = y.groups(146, 55, oe.names.group_fields[146])
        assert [(e[55], e[21009], e[48], e[22]) for e in listed] == [("btc_usdt", "0", BTC_ID, "8"),
                                                                    ("eth_usdt", "0", ETH_ID, "8")]
        # OrderMassCancelReport (r) for one market
        q = m.mass_cancel("btc_usdt")
        r = oe.request(q, lambda x: x.msg_type == "r", timeout=5)
        assert r[531] == "1" and names_market(r, "btc_usdt", BTC_ID)
        # W, and each X entry
        sub = m.market_data_request("btc_usdt", 3)
        w = md.request(sub, lambda x: x.msg_type == "W", timeout=5)
        assert names_market(w, "btc_usdt", BTC_ID)
        x = md.wait(lambda x: x.msg_type == "X", timeout=5, what="X")
        (entry,) = md_entries(x)
        assert (entry[48], entry[22], entry[270], entry[271]) == (BTC_ID, "8", "64999.5", "0.38")
        md.send(m.market_data_unsubscribe(sub))


def test_an_order_named_by_its_market_id_alone(setup):
    gw, cfg, tmp = setup
    with FixSession(cfg, out=io.StringIO()) as oe:
        order = oe.send(m.limit(None, "buy", "0.01", "90", market_id=BTC_ID))
        assert 55 not in order.tags() and (order.get(48), order.get(22)) == (BTC_ID, "8")
        new = oe.wait_report(order.cl_ord_id, "0", timeout=5)
        assert names_market(new, "btc_usdt", BTC_ID)     # the report names the market by all four
        # with the matching Symbol too, in another case; the cancel by market id alone
        both = oe.send(m.limit("BTC_USDT", "sell", "0.01", "110", market_id=BTC_ID.upper().replace("0X", "0x")))
        assert oe.wait_report(both.cl_ord_id, "0", timeout=5)[48] == BTC_ID
        cxl = oe.send(m.cancel(order.cl_ord_id, None, "buy", market_id=BTC_ID))
        assert oe.wait_report(cxl.cl_ord_id, "4", timeout=5)[48] == BTC_ID


def with_source(request, source):
    """``request`` with SecurityIDSource (22) = ``source``."""
    return m.Request(request.msg_type, tuple((t, source if t == 22 else v) for t, v in request.fields))


@pytest.mark.parametrize("make, text", [
    (lambda: m.limit("eth_usdt", "buy", "0.01", "90", market_id=BTC_ID),
     f"SecurityID {BTC_ID} is not eth_usdt with MarketType 0"),
    (lambda: m.limit(None, "buy", "0.01", "90", market_id=UNKNOWN_ID), f"no market with SecurityID {UNKNOWN_ID}"),
    (lambda: with_source(m.limit("btc_usdt", "buy", "0.01", "90", market_id=BTC_ID), "4"),
     "SecurityIDSource (22) must be 8"),
], ids=["another-market", "unknown", "source-not-8"])
def test_an_order_whose_market_id_does_not_fit_is_refused(setup, make, text):
    gw, cfg, tmp = setup
    with FixSession(cfg, out=io.StringIO()) as oe:
        order = oe.send(make())
        refused = oe.wait_report(order.cl_ord_id, "8", timeout=5)
        assert (refused[39], refused[103], refused[58], refused[37]) == ("8", "1", text, "NONE")
        # the report echoes how the request named the market
        assert refused[48] == order.get(48) and refused[22] == order.get(22)


def test_other_requests_refuse_a_market_id_that_does_not_fit(setup):
    gw, cfg, tmp = setup
    with FixSession(cfg, out=io.StringIO()) as oe, FixSession(cfg.with_kind("market_data"), out=io.StringIO()) as md:
        text = f"SecurityID {BTC_ID} is not eth_usdt with MarketType 0"
        # MarketDataRequest: MarketDataRequestReject 281 = 0 with the Text
        y = md.request(m.market_data_request("eth_usdt", 1, market_ids={"eth_usdt": BTC_ID}),
                       lambda x: x.msg_type == "Y", timeout=5)
        assert (y[281], y[58]) == ("0", text)
        # OrderMassStatusRequest: BusinessMessageReject 380 = 0
        j = oe.request(m.mass_status(market_id=UNKNOWN_ID), lambda x: x.msg_type == "j", timeout=5)
        assert (j[372], j[380], j[58]) == ("AF", "0", f"no market with SecurityID {UNKNOWN_ID}")
        # OrderMassCancelRequest: 531 = 0, 532 = 1
        r = oe.request(m.mass_cancel("eth_usdt", market_id=BTC_ID), lambda x: x.msg_type == "r", timeout=5)
        assert (r[531], r[532], r[58]) == ("0", "1", text)
        # SecurityListRequest: no Text, 560 = 2
        found = oe.request(m.asset_list("eth_usdt", market_id=BTC_ID), lambda x: x.msg_type == "y", timeout=5)
        assert found[560] == "2" and 146 not in found
        # OrderCancelRequest: OrderCancelReject 102 = 99
        order = oe.send(m.limit("btc_usdt", "buy", "0.01", "90"))
        oe.wait_report(order.cl_ord_id, "0", timeout=5)
        cxl = oe.send(with_source(m.cancel(order.cl_ord_id, "btc_usdt", "buy", market_id=BTC_ID), "4"))
        rej = oe.wait(lambda x: x.msg_type == "9" and x[11] == cxl.cl_ord_id, timeout=5, what="OrderCancelReject")
        assert (rej[102], rej[58]) == ("99", "SecurityIDSource (22) must be 8")


class _No57(FixSession):
    """Sends the Logon without TargetSubID (57), or with ``sub_id``."""
    sub_id = None

    def _sign_logon(self, message):
        super()._sign_logon(message)
        if self.sub_id is None:
            message.getHeader().removeField(57)
        else:
            message.getHeader().setField(quickfix.StringField(57, self.sub_id))


@pytest.mark.parametrize("sub_id", [None, "md", "XX"])
def test_a_logon_without_a_valid_target_sub_id_is_refused(setup, sub_id):
    gw, cfg, tmp = setup
    session = _No57(cfg, out=io.StringIO())
    session.sub_id = sub_id
    with pytest.raises(LogonError) as e:
        session.start(timeout=10)
    assert "'TargetSubID (57) must be OE, MD or DC'" in str(e.value)
    assert "session_kind" in str(e.value)          # the hint
    assert gw.logons == []


def test_a_logon_to_the_former_market_data_comp_id_is_refused(setup):
    gw, cfg, tmp = setup
    # config.load refuses target_comp_id = CURATED-MD; set here directly, the Logon goes out and the
    # stand-in answers with the gateway's Logout. Its SenderCompID is CURATED, not the CURATED-MD this
    # session expects, so QuickFIX drops it as a CompID problem: the client sees the connection close.
    cfg.target_comp_id = "CURATED-MD"
    with pytest.raises(LogonError):
        FixSession(cfg, out=io.StringIO()).start(timeout=10)
    assert gw.logons == []


def test_wrong_key_is_refused(setup):
    gw, cfg, tmp = setup
    cfg.key_file = write_key(tmp / "other.pem", Ed25519PrivateKey.generate())
    with pytest.raises(LogonError) as e:
        FixSession(cfg, out=io.StringIO()).start(timeout=10)
    assert "Logout" in str(e.value)


def test_a_certificate_that_does_not_verify_is_refused(setup):
    gw, cfg, tmp = setup
    other_dir = tmp / "other"
    other_dir.mkdir()
    cfg.ca_file, _ = self_signed(other_dir, "someone-else")
    with pytest.raises(LogonError) as e:
        FixSession(cfg, out=io.StringIO()).start(timeout=10)
    assert "certificate" in str(e.value)
    assert gw.logons == []


def test_reconnect_signs_the_logon_again(setup):
    gw, cfg, tmp = setup
    logons = []
    again = threading.Event()

    def hook(session):
        logons.append(1)
        if len(logons) == 2:
            again.set()

    s = FixSession(cfg, out=io.StringIO())
    s.on_logon(hook)
    with s:
        s.drop_connection()
        assert again.wait(15), "no second Logon after the connection was dropped"
        order = s.send(m.limit("btc_usdt", "sell", "0.01", "110"))
        s.wait_report(order.cl_ord_id, "0", timeout=5)
    assert len(gw.logons) == 2
    assert int(gw.logons[1]["34"]) > int(gw.logons[0]["34"])  # sequence numbers continue


def test_tls_quickfix_needs_a_quickfix_built_with_openssl(setup):
    from curated_fix.session import quickfix_has_ssl
    gw, cfg, tmp = setup
    if quickfix_has_ssl():
        pytest.skip("this QuickFIX build has OpenSSL")
    cfg.tls = "quickfix"
    with pytest.raises(RuntimeError, match="tls = bridge"):
        FixSession(cfg, out=io.StringIO()).start()


def test_a_refused_logons_text_gets_a_hint():
    from curated_fix.session import logout_hint
    assert "192.0.2.7" in logout_hint("address not allowed", "192.0.2.7")
    assert "reset_seq_num = true" in logout_hint("MsgSeqNum too low, expecting 3 but received 1")
    assert "NTP" in logout_hint("sending_time is outside 5 s before to 1 s after the desk's clock")
    assert "key_file" in logout_hint("the signature does not verify")
    assert "one connection per SenderCompID" in logout_hint("already logged on")
    assert "remove target_comp_id" in logout_hint("TargetCompID must be CURATED")
    assert "session_kind" in logout_hint("TargetSubID (57) must be OE, MD or DC")
    assert logout_hint("something new") is None
