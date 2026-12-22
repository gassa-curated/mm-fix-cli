"""config.example.ini parses; relative paths are relative to the file; mistakes are reported."""

import hashlib
import shutil
import ssl
from pathlib import Path

import pytest

from curated_fix import config

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.ini"


def test_example_config(tmp_path):
    ini = tmp_path / "config.ini"
    shutil.copy(EXAMPLE, ini)
    cfg = config.load(ini)
    assert (cfg.host, cfg.port, cfg.sender_comp_id, cfg.target_comp_id, cfg.kind, cfg.target_sub_id) == \
        ("fix.testnet.curated.finance", 39410, "MM01", "CURATED", "order_entry", "OE")
    assert cfg.ca_file == tmp_path / "testnet-fix-gateway.crt"
    assert cfg.key_file == Path("~/.curated/mm01-trade.key").expanduser()
    assert cfg.store_dir == tmp_path / "store" and cfg.log_dir == tmp_path / "logs"
    assert cfg.tls == "bridge" and cfg.server_name is None and cfg.sni == "fix.testnet.curated.finance"
    # One endpoint for every kind; the Logon's TargetSubID (57) names the kind.
    md, dc = cfg.with_kind(config.MARKET_DATA), cfg.with_kind(config.DROP_COPY)
    assert (md.host, md.port, md.sni, md.target_comp_id, md.target_sub_id) == \
        ("fix.testnet.curated.finance", 39410, "fix.testnet.curated.finance", "CURATED", "MD")
    assert (dc.host, dc.sni, dc.target_comp_id, dc.target_sub_id) == \
        ("fix.testnet.curated.finance", "fix.testnet.curated.finance", "CURATED", "DC")
    assert cfg.heartbeat == 30 and not cfg.reset_seq_num and not cfg.cancel_on_disconnect
    assert cfg.symbol == "btc_usdt" and cfg.dictionary.name == "FIX44-desk.xml"


def test_testnet_certificate_is_the_documented_one():
    root = EXAMPLE.parent
    der = ssl.PEM_cert_to_DER_cert((root / "testnet-fix-gateway.crt").read_text())
    fingerprint = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
    assert fingerprint.startswith("53:63:95:52") and fingerprint.endswith("14:6B:6E:61")
    assert fingerprint in (root / "README.md").read_text()
    assert fingerprint in (root.parent.parent / "docs" / "fix44-spec.html").read_text()


BASE = "[gateway]\nhost = h\nport = 1\n[session]\nsender_comp_id = MM01\nkey_file = k\n"


@pytest.mark.parametrize("extra, kind, sub_id", [
    ("", "order_entry", "OE"),
    ("session_kind = market_data\n", "market_data", "MD"),
    ("session_kind = Drop_Copy\n", "drop_copy", "DC"),
    ("session_kind = market_data\ntarget_comp_id = CURATED\n", "market_data", "MD"),
])
def test_session_kinds(tmp_path, extra, kind, sub_id):
    ini = tmp_path / "c.ini"
    ini.write_text(BASE + extra)
    cfg = config.load(ini)
    assert (cfg.target_comp_id, cfg.kind, cfg.target_sub_id) == ("CURATED", kind, sub_id)


def test_market_id(tmp_path):
    mid = "0x" + "Ab" * 32
    ini = tmp_path / "c.ini"
    ini.write_text(BASE + f"[market]\nsymbol = BTC_USDT\nmarket_id = {mid}\n")
    cfg = config.load(ini)
    assert (cfg.symbol, cfg.market_id) == ("btc_usdt", mid.lower())       # kept lowercase, as the gateway sends it
    assert cfg.market_id_for("btc_usdt") == cfg.market_id_for("BTC_USDT") == mid.lower()
    assert cfg.market_id_for("eth_usdt") is None                          # another symbol: Symbol only
    assert cfg.with_kind(config.MARKET_DATA).market_id == mid.lower()
    ini.write_text(BASE + "[market]\nsymbol = btc_usdt\n")
    assert config.load(ini).market_id is None and config.load(ini).market_id_for("btc_usdt") is None
    shutil.copy(EXAMPLE, ini)
    assert config.load(ini).market_id is None                             # commented out in the example


def test_by_address_with_a_server_name(tmp_path):
    # Connect by address and send the gateway's name (checked in the certificate); same for every kind.
    ini = tmp_path / "c.ini"
    ini.write_text("[gateway]\nhost = 10.30.50.55\nport = 39410\nserver_name = fix.testnet.curated.finance\n"
                   "[session]\nsender_comp_id = MM01\nkey_file = k\n")
    cfg = config.load(ini)
    assert (cfg.host, cfg.sni) == ("10.30.50.55", "fix.testnet.curated.finance")
    md, dc = cfg.with_kind(config.MARKET_DATA), cfg.with_kind(config.DROP_COPY)
    assert (md.host, md.port, md.sni, md.target_sub_id) == ("10.30.50.55", 39410, "fix.testnet.curated.finance", "MD")
    assert (dc.host, dc.sni, dc.target_sub_id) == ("10.30.50.55", "fix.testnet.curated.finance", "DC")
    assert md.with_kind(config.ORDER_ENTRY).target_sub_id == "OE"
    # Without server_name an address sends no server name; the gateway chooses nothing by it.
    ini.write_text("[gateway]\nhost = 10.30.50.55\nport = 39410\n[session]\nsender_comp_id = MM01\nkey_file = k\n")
    assert config.load(ini).with_kind(config.MARKET_DATA).sni is None


def test_each_kind_has_its_own_store_and_log_name(tmp_path):
    ini = tmp_path / "c.ini"
    ini.write_text(BASE + "cancel_on_disconnect = true\n")
    cfg = config.load(ini)
    assert cfg.session_name == "MM01"                     # order entry: as before session kinds
    md = cfg.with_kind(config.MARKET_DATA)
    assert (md.target_comp_id, md.session_name, md.cancel_on_disconnect) == ("CURATED", "MM01-MD", False)
    assert (md.session_qualifier, cfg.session_qualifier) == ("MD", "")
    assert (md.host, md.port) == (cfg.host, cfg.port)
    assert cfg.with_kind(config.DROP_COPY).session_name == "MM01-DC"
    assert cfg.with_kind(config.ORDER_ENTRY).cancel_on_disconnect and cfg.target_comp_id == "CURATED"
    with pytest.raises(ValueError):
        cfg.with_kind("quotes")


@pytest.mark.parametrize("text, error", [
    (BASE + "session_kind = quotes\n", "session_kind must be one of"),
    (BASE + "target_comp_id = CURATED-MD\n", "set session_kind = market_data"),
    (BASE + "session_kind = drop_copy\ntarget_comp_id = curated-dc\n", "TargetCompID is CURATED on every"),
    (BASE + "target_comp_id = OTHER\n", "target_comp_id must be CURATED"),
    (BASE + "target_comp_id = curated\n", "target_comp_id must be CURATED"),
    # spec rev 0.15's per-kind endpoints are withdrawn
    ("[gateway]\nhost = h\nport = 1\nhost_md = m\n[session]\nsender_comp_id = A\nkey_file = k\n",
     "host_md: per-kind endpoints are withdrawn"),
    ("[gateway]\nhost = h\nport = 1\nserver_name_dc = d\nport_oe = 2\n[session]\nsender_comp_id = A\nkey_file = k\n",
     "port_oe, server_name_dc: per-kind endpoints are withdrawn"),
    ("[gateway]\nhost = fix-oe.testnet.curated.finance\nport = 1\n[session]\nsender_comp_id = A\nkey_file = k\n",
     "use fix.testnet.curated.finance"),
    ("[gateway]\nhost = 10.0.0.1\nport = 1\nserver_name = FIX-MD.example.com\n[session]\nsender_comp_id = A\n"
     "key_file = k\n", "server_name = FIX-MD.example.com: the per-kind endpoints are withdrawn"),
    (BASE + "session_kind = drop_copy\ncancel_on_disconnect = true\n", "order entry sessions only"),
    ("[gateway]\nhost = h\nport = 1\n[session]\nkey_file = k\n", "sender_comp_id is required"),
    ("[gateway]\nport = 1\n[session]\nsender_comp_id = A\nkey_file = k\n", "host is required"),
    ("[gateway]\nhost = h\nport = 1\ntls = ssl\n[session]\nsender_comp_id = A\nkey_file = k\n", "tls must be"),
    ("[gateway]\nhost = h\nport = 1\n[session]\nsender_comp_id = A\nkey_file = k\nheartbeat = 90\n", "5 to 60"),
    (BASE + "[market]\nmarket_id = 0x12\n", r"\[market\] market_id must be 0x and 64 hex digits"),
    (BASE + "[market]\nmarket_id = btc_usdt\n", "list_markets.py prints it"),
])
def test_mistakes(tmp_path, text, error):
    ini = tmp_path / "c.ini"
    ini.write_text(text)
    with pytest.raises(ValueError, match=error):
        config.load(ini)
