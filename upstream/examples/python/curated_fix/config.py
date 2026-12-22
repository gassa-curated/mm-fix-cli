"""The client's settings, read from an INI file (see config.example.ini)."""

from __future__ import annotations

import configparser
import ipaddress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from .dictionary import DEFAULT_PATH as DEFAULT_DICTIONARY
from .messages import market_id_text

# Session kinds (spec 3.1). Every kind connects to the same host and port; the Logon's TargetSubID
# (57) names the kind: OE, MD or DC. The TargetCompID is CURATED on every kind. A SenderCompID may
# have one session of each kind logged on at once; each kind has its own sequence numbers.
ORDER_ENTRY = "order_entry"
MARKET_DATA = "market_data"
DROP_COPY = "drop_copy"
KINDS = (ORDER_ENTRY, MARKET_DATA, DROP_COPY)
TARGET_COMP_ID = "CURATED"
# The short names the gateway and the spec use, sent as the Logon's TargetSubID (57): OE, MD, DC.
SHORT = {ORDER_ENTRY: "OE", MARKET_DATA: "MD", DROP_COPY: "DC"}
# Spec rev 0.15's per-kind endpoints (fix-oe.<domain>, ...) and their keys, withdrawn in rev 0.16.
WITHDRAWN_LABELS = ("fix-oe", "fix-md", "fix-dc")
WITHDRAWN_KEYS = tuple(f"{name}_{k}" for name in ("host", "port", "server_name") for k in ("oe", "md", "dc"))


def is_address(name: Optional[str]) -> bool:
    """Whether ``name`` is an IP address (TLS sends no server name for one)."""
    if not name:
        return False
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        return False


@dataclass
class Config:
    host: str
    port: int
    sender_comp_id: str
    key_file: Path
    kind: str = ORDER_ENTRY
    target_comp_id: str = TARGET_COMP_ID
    ca_file: Optional[Path] = None
    server_name: Optional[str] = None
    tls: str = "bridge"
    heartbeat: int = 30
    reconnect_interval: int = 5
    logon_timeout: int = 10
    reset_seq_num: bool = False
    cancel_on_disconnect: bool = False
    store_dir: Path = Path("store")
    log_dir: Path = Path("logs")
    dictionary: Path = DEFAULT_DICTIONARY
    symbol: str = "btc_usdt"
    # The market id of ``symbol``'s market (SecurityID 48, spec 4.1), lowercase; None: not sent.
    market_id: Optional[str] = None

    def market_id_for(self, symbol: Optional[str]) -> Optional[str]:
        """The market id to send with requests for ``symbol``: ``market_id`` when ``symbol`` is the
        configured one, else None (requests then name the market by Symbol only, as in rev 0.16)."""
        return self.market_id if symbol and symbol.lower() == self.symbol else None

    @property
    def short(self) -> str:
        """``OE``, ``MD`` or ``DC``."""
        return SHORT[self.kind]

    @property
    def target_sub_id(self) -> str:
        """The Logon's TargetSubID (57): ``OE``, ``MD`` or ``DC``, the session kind (spec 3.1)."""
        return SHORT[self.kind]

    @property
    def sni(self) -> Optional[str]:
        """The TLS server name this session sends and checks the certificate against: ``server_name``,
        else ``host``. None when that is an IP address (then no server name is sent). The gateway
        chooses nothing by it."""
        name = self.server_name or self.host
        return None if is_address(name) else name

    @property
    def session_name(self) -> str:
        """The name of the session's store subdirectory, raw log and transcript.

        ``<SenderCompID>`` for order entry (as before session kinds existed, so stored sequence
        numbers carry on); ``<SenderCompID>-MD`` and ``<SenderCompID>-DC`` for the others. Each
        kind keeps its own sequence numbers.
        """
        if self.kind == ORDER_ENTRY:
            return self.sender_comp_id
        return f"{self.sender_comp_id}-{self.short}"

    @property
    def session_qualifier(self) -> str:
        """QuickFIX's SessionQualifier. The three kinds have the same CompIDs (SenderCompID ->
        CURATED), so QuickFIX tells their sessions apart by it. Empty for order entry."""
        return "" if self.kind == ORDER_ENTRY else self.short

    def with_kind(self, kind: str) -> "Config":
        """A copy for another session kind of the same SenderCompID: the same host, port and key.

        CancelOnDisconnect stays on only for order entry: the other kinds place no orders.
        """
        if kind not in KINDS:
            raise ValueError(f"session kind: one of {', '.join(KINDS)}, not {kind!r}")
        return replace(self, kind=kind, cancel_on_disconnect=self.cancel_on_disconnect and kind == ORDER_ENTRY)


def _path(base: Path, value: Optional[str]) -> Optional[Path]:
    if value is None or not value.strip():
        return None
    p = Path(value.strip()).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def _kind(path: Path, se) -> str:
    kind = (se.get("session_kind") or "").strip().lower() if se else ""
    if kind and kind not in KINDS:
        raise ValueError(f"{path}: [session] session_kind must be one of {', '.join(KINDS)}, not {kind!r}")
    return kind or ORDER_ENTRY


def _target_comp_id(path: Path, se) -> str:
    """TargetCompID: CURATED on every kind (spec 3.1). Any other value is refused here, rather than by
    the gateway; the former CURATED-MD / CURATED-DC with what to set instead."""
    target = (se.get("target_comp_id") or "").strip() if se else ""
    if target.upper() in ("CURATED-MD", "CURATED-DC"):
        kind = MARKET_DATA if target.upper() == "CURATED-MD" else DROP_COPY
        raise ValueError(f"{path}: [session] target_comp_id = {target}: the TargetCompID is CURATED on every "
                         f"session kind (spec 3.1); remove target_comp_id and set session_kind = {kind}: the "
                         f"Logon's TargetSubID (57 = {SHORT[kind]}) names the kind")
    if target and target != TARGET_COMP_ID:
        raise ValueError(f"{path}: [session] target_comp_id must be {TARGET_COMP_ID} (the gateway refuses any "
                         f"other), not {target!r}; leave it out")
    return TARGET_COMP_ID


def _no_withdrawn_endpoints(path: Path, gw) -> None:
    """Spec rev 0.15's per-kind endpoints are withdrawn: every kind connects to host / port (spec 3.1)."""
    keys = [k for k in WITHDRAWN_KEYS if gw and k in gw]
    if keys:
        raise ValueError(f"{path}: [gateway] {', '.join(keys)}: per-kind endpoints are withdrawn (spec rev 0.16); "
                         f"remove them: every session kind connects to host and port, and the Logon's "
                         f"TargetSubID (57) names the kind ([session] session_kind)")
    for name in ("host", "server_name"):
        value = (gw.get(name) or "").strip() if gw else ""
        first, dot, rest = value.partition(".")
        if dot and first.lower() in WITHDRAWN_LABELS:
            raise ValueError(f"{path}: [gateway] {name} = {value}: the per-kind endpoints are withdrawn (spec rev "
                             f"0.16); use fix.{rest}, the one endpoint for every session kind")


def _market_id(path: Path, mk) -> Optional[str]:
    """``[market] market_id``: the market id (SecurityID 48) of ``[market] symbol``, or None."""
    value = (mk.get("market_id") or "").strip() if mk else ""
    if not value:
        return None
    try:
        return market_id_text(value)
    except ValueError:
        raise ValueError(f"{path}: [market] market_id must be 0x and 64 hex digits (the market's SecurityID "
                         f"48; examples/list_markets.py prints it), not {value!r}") from None


def load(path: str | Path) -> Config:
    """Read the INI file. Relative paths in it are relative to the file's directory."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"config file not found: {path}")
    ini = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    ini.read(path)
    base = path.parent
    gw = ini["gateway"] if ini.has_section("gateway") else {}
    se = ini["session"] if ini.has_section("session") else {}
    mk = ini["market"] if ini.has_section("market") else {}

    def need(section, name):
        value = (section.get(name) or "").strip() if section else ""
        if not value:
            where = "gateway" if section is gw else "session"
            raise ValueError(f"{path}: [{where}] {name} is required")
        return value

    def flag(section, name, default):
        if not section or name not in section or not section.get(name).strip():
            return default
        return ini.getboolean(section.name, name)

    host, port = need(gw, "host"), int(need(gw, "port"))
    _no_withdrawn_endpoints(path, gw)
    cfg = Config(
        host=host,
        port=port,
        sender_comp_id=need(se, "sender_comp_id"),
        key_file=_path(base, need(se, "key_file")),
        kind=_kind(path, se),
        target_comp_id=_target_comp_id(path, se),
        ca_file=_path(base, gw.get("ca_file")),
        server_name=(gw.get("server_name") or "").strip() or None,
        tls=(gw.get("tls") or "bridge").strip().lower(),
        heartbeat=int(se.get("heartbeat") or 30),
        reconnect_interval=int(se.get("reconnect_interval") or 5),
        logon_timeout=int(se.get("logon_timeout") or 10),
        reset_seq_num=flag(se, "reset_seq_num", False),
        cancel_on_disconnect=flag(se, "cancel_on_disconnect", False),
        store_dir=_path(base, se.get("store_dir")) or (base / "store"),
        log_dir=_path(base, se.get("log_dir")) or (base / "logs"),
        dictionary=_path(base, se.get("dictionary")) or DEFAULT_DICTIONARY,
        symbol=(mk.get("symbol") or "btc_usdt").strip().lower(),
        market_id=_market_id(path, mk),
    )
    if cfg.tls not in ("bridge", "quickfix"):
        raise ValueError(f"{path}: [gateway] tls must be 'bridge' or 'quickfix', not {cfg.tls!r}")
    if not 5 <= cfg.heartbeat <= 60:
        raise ValueError(f"{path}: [session] heartbeat must be 5 to 60 seconds (spec 3.1)")
    if cfg.cancel_on_disconnect and cfg.kind in (MARKET_DATA, DROP_COPY):
        raise ValueError(f"{path}: [session] cancel_on_disconnect is for order entry sessions only")
    return cfg
