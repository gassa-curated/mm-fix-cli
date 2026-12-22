"""One FIX session to the gateway, on QuickFIX.

:class:`FixSession` owns a QuickFIX ``SocketInitiator`` and its
:class:`Application`:

- the Logon is signed in ``toAdmin`` (spec 3.4), on every (re)connect;
- QuickFIX keeps the heartbeat, answers TestRequests, keeps sequence numbers
  in ``store_dir`` and reconnects every ``reconnect_interval`` seconds;
- every message in and out is printed as one readable line and written raw
  (signature hidden) to ``log_dir/<SenderCompID>.messages.log``;
- received messages also go to an inbox the caller waits on
  (:meth:`FixSession.wait`, :meth:`FixSession.wait_report`).

TLS: see :mod:`curated_fix.tls_bridge` (default) or ``tls = quickfix`` for a
QuickFIX build with OpenSSL.
"""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

import quickfix as fix

from . import dictionary, logon
from .config import Config
from .messages import Request, fix_time
from .report import Message, format_message, format_request, redact
from .tls_bridge import TlsBridge

SOH = "\x01"
QUIET = {"0"}  # Heartbeats: printed only with verbose=True


def to_quickfix(request: Request, dd: "fix.DataDictionary", sender: str, target: str) -> "fix.Message":
    """The QuickFIX message for ``request``, repeating groups laid out by the data dictionary.

    34 and 52 are placeholders: QuickFIX sets MsgSeqNum and SendingTime when it sends.
    """
    header = (f"8=FIX.4.4{SOH}9=0{SOH}35={request.msg_type}{SOH}49={sender}{SOH}56={target}{SOH}"
              f"34=1{SOH}52={fix_time()}{SOH}")
    body = "".join(f"{t}={v}{SOH}" for t, v in request.fields)
    return fix.Message(header + body + f"10=000{SOH}", dd, False)


class LogonError(RuntimeError):
    """The Logon was refused or never answered."""


# The gateway's Logout Text (58) for a refused Logon -> what to do about it.
_LOGOUT_HINTS = [
    ("unknown SenderCompID", "ask the operator to register this SenderCompID for your API key"),
    ("address not allowed", "ask the operator to register your source address {source} for this SenderCompID"),
    ("already logged on", "another connection with this SenderCompID is logged on to this session kind; one "
                          "connection per SenderCompID and kind (use a second API key for a second session)"),
    ("TargetCompID must be CURATED", "send TargetCompID CURATED on every session kind (remove target_comp_id); "
                                     "the Logon's TargetSubID (57) names the kind: set [session] session_kind"),
    ("TargetSubID (57) must be", "the Logon needs TargetSubID (57) = OE, MD or DC (uppercase), the session kind; "
                                 "this client sets it from [session] session_kind: is the Logon changed on the "
                                 "way (a proxy, an old QuickFIX settings file)?"),
    ("signature does not verify", "key_file is not the private key of the API key in 553, or the Logon was "
                                  "changed after signing"),
    ("not the key's", "this SenderCompID is registered for another API key: check sender_comp_id and key_file"),
    ("unknown or revoked key", "the API key is not known to the exchange or was revoked"),
    ("sending_time", "your clock is off: SendingTime must be from 5 s behind to 1 s ahead of the exchange's "
                     "clock; sync it (NTP)"),
    ("already accepted", "the same signed Logon was sent twice (two clients with the same store?)"),
    ("MsgSeqNum too low", "your sequence numbers are behind the gateway's (a new machine or a deleted "
                          "store_dir): set reset_seq_num = true for one run, then back to false"),
]


def logout_hint(text: str, source: Optional[str] = None) -> Optional[str]:
    """What to do about a refused Logon, from the gateway's Logout Text (58)."""
    for needle, hint in _LOGOUT_HINTS:
        if needle in text:
            return hint.format(source=source or "(the address the gateway sees)")
    return None


class NotLoggedOn(RuntimeError):
    """A message was to be sent while the session is not logged on."""


class _Probe(fix.Application):
    def onCreate(self, sid): pass
    def onLogon(self, sid): pass
    def onLogout(self, sid): pass
    def toAdmin(self, message, sid): pass
    def fromAdmin(self, message, sid): pass
    def toApp(self, message, sid): pass
    def fromApp(self, message, sid): pass


def quickfix_has_ssl() -> bool:
    """Whether this QuickFIX build has OpenSSL (the PyPI build does not).

    Without it, ``SSLSocketInitiator`` is a stub that throws ``HAVE_SSL not enabled`` once the
    settings themselves are valid; nothing is connected either way.
    """
    settings = fix.SessionSettings()
    session = fix.Dictionary()
    for name, value in [("ConnectionType", "initiator"), ("HeartBtInt", "30"), ("StartTime", "00:00:00"),
                        ("EndTime", "00:00:00"), ("UseDataDictionary", "N"), ("SocketConnectHost", "127.0.0.1"),
                        ("SocketConnectPort", "1")]:
        session.setString(name, value)
    settings.set(fix.SessionID("FIX.4.4", "PROBE", "PROBE-TARGET"), session)
    try:
        fix.SSLSocketInitiator(_Probe(), fix.MemoryStoreFactory(), settings)
    except fix.ConfigError as e:
        return "HAVE_SSL" not in str(e)
    return True


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def _parse_fix_time(text: str) -> Optional[datetime]:
    for fmt in ("%Y%m%d-%H:%M:%S.%f", "%Y%m%d-%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


class Application(fix.Application):
    """QuickFIX callbacks. They run on QuickFIX's threads; keep them short."""

    def __init__(self, session: "FixSession"):
        super().__init__()
        self.s = session

    def onCreate(self, session_id):
        pass

    def onLogon(self, session_id):
        self.s._on_logon()

    def onLogout(self, session_id):
        self.s._on_logout()

    def toAdmin(self, message, session_id):
        try:
            if message.getHeader().getField(35) == "A":
                self.s._sign_logon(message)
        except Exception as e:  # noqa: BLE001 - never let an exception escape into QuickFIX
            self.s.say(f"!! could not sign the Logon: {e!r}")
        self.s._record("OUT", message.toString())

    def fromAdmin(self, message, session_id):
        self.s._record("IN", message.toString())

    def toApp(self, message, session_id):
        self.s._record("OUT", message.toString())

    def fromApp(self, message, session_id):
        self.s._record("IN", message.toString())


class FixSession:
    """A FIX 4.4 session to the gateway. Use as a context manager or call start() / stop().

    The session kind (spec 3.1) is ``cfg.kind``: every kind connects to the same host and port, and
    the Logon's TargetSubID (57) names it, ``cfg.target_sub_id`` (``OE``, ``MD`` or ``DC``; set in
    ``toAdmin``, as QuickFIX C++ has no TargetSubID session setting). TargetCompID is ``CURATED`` on
    every kind. Each kind has its own store subdirectory and raw log, ``cfg.session_name``, and
    QuickFIX SessionQualifier (the three sessions of one SenderCompID have the same CompIDs).
    """

    def __init__(self, cfg: Config, name: Optional[str] = None, cancel_on_disconnect: Optional[bool] = None,
                 verbose: bool = False, out=None):
        self.cfg = cfg
        self.name = name or cfg.session_name
        self.cancel_on_disconnect = cfg.cancel_on_disconnect if cancel_on_disconnect is None else cancel_on_disconnect
        self.verbose = verbose
        self.out = out or sys.stdout
        self.names = dictionary.load(cfg.dictionary)
        self.key = logon.load_private_key(cfg.key_file)
        self.api_key = logon.public_key_hex(self.key)
        self.session_id = fix.SessionID("FIX.4.4", cfg.sender_comp_id, cfg.target_comp_id, cfg.session_qualifier)
        self._dd = fix.DataDictionary(str(cfg.dictionary))
        self._cv = threading.Condition()
        self._inbox: list = []
        self._logged_on = threading.Event()
        self._logon_answered = threading.Event()
        self._logout_text: Optional[str] = None
        self._on_logon_hooks: list = []
        self._initiator = None
        self._bridge: Optional[TlsBridge] = None
        self._print_lock = threading.Lock()
        self._log_file = None
        self.clock_offset_ms: Optional[float] = None

    # ------------------------------------------------------------ printing
    def say(self, line: str) -> None:
        with self._print_lock:
            print(f"{_stamp()} [{self.name}] {line}", file=self.out, flush=True)

    def _record(self, direction: str, raw: str) -> None:
        if self._log_file:
            with self._print_lock:
                self._log_file.write(f"{_stamp()} {direction} {redact(raw)}\n")
                self._log_file.flush()
        m = Message(raw)
        if m.msg_type not in QUIET or self.verbose:
            arrow = "->" if direction == "OUT" else "<-"
            self.say(f"{arrow} {format_message(m, self.names)}")
        if direction == "IN":
            self._note_admin(m)
            with self._cv:
                self._inbox.append(m)
                self._cv.notify_all()

    def _note_admin(self, m: Message) -> None:
        if m.msg_type == "A":
            sent = _parse_fix_time(m[52] or "")
            if sent:
                self.clock_offset_ms = (datetime.now(timezone.utc) - sent).total_seconds() * 1000
            self._logon_answered.set()
        elif m.msg_type == "5":
            self._logout_text = m[58] or ""
            if not self._logged_on.is_set():
                sent = _parse_fix_time(m[52] or "")
                if sent:
                    self.clock_offset_ms = (datetime.now(timezone.utc) - sent).total_seconds() * 1000
                self._logon_answered.set()

    # ------------------------------------------------------------ logon
    def _sign_logon(self, message) -> None:
        header = message.getHeader()
        # The session kind (spec 3.1). QuickFIX C++ has no TargetSubID session setting, so it is set
        # here, on the Logon only (the gateway does not check 57 on later messages). Not signed.
        header.setField(fix.StringField(57, self.cfg.target_sub_id))
        if self.cancel_on_disconnect:
            message.setField(fix.StringField(21000, "Y"))
        # The signature covers the header fields exactly as QuickFIX filled them.
        sender, target = header.getField(49), header.getField(56)
        seq, sending_time = header.getField(34), header.getField(52)
        signature = logon.sign_logon(self.key, sender, target, seq, sending_time)
        message.setField(fix.StringField(553, self.api_key))
        message.setField(fix.StringField(95, str(len(signature))))
        message.setField(fix.StringField(96, signature))

    def _on_logon(self) -> None:
        self._logged_on.set()
        offset = (f"; local clock - gateway SendingTime: {self.clock_offset_ms:+.0f} ms incl. latency"
                  if self.clock_offset_ms is not None else "")
        self.say(f"logged on as {self.cfg.sender_comp_id} ({self.cfg.short} session; API key {self.api_key[:8]}...{offset})")
        for hook in list(self._on_logon_hooks):
            threading.Thread(target=self._run_hook, args=(hook,), daemon=True).start()

    def _run_hook(self, hook) -> None:
        try:
            hook(self)
        except Exception as e:  # noqa: BLE001
            self.say(f"!! on_logon hook failed: {e!r}")

    def _on_logout(self) -> None:
        was = self._logged_on.is_set()
        self._logged_on.clear()
        if was:
            why = f": {self._logout_text}" if self._logout_text else ""
            self.say(f"logged out{why}" + (f"; reconnecting every {self.cfg.reconnect_interval}s"
                                           if self._initiator else ""))

    def on_logon(self, hook: Callable[["FixSession"], None]) -> None:
        """Run ``hook(session)`` after each Logon, the first and every reconnect (e.g. to reconcile)."""
        self._on_logon_hooks.append(hook)

    @property
    def logged_on(self) -> bool:
        return self._logged_on.is_set()

    # ------------------------------------------------------------ start / stop
    def _settings_text(self, store: Path, host: str, port: int) -> str:
        lines = [
            "[DEFAULT]",
            "ConnectionType=initiator",
            "BeginString=FIX.4.4",
            f"SenderCompID={self.cfg.sender_comp_id}",
            f"TargetCompID={self.cfg.target_comp_id}",
        ] + ([f"SessionQualifier={self.cfg.session_qualifier}"] if self.cfg.session_qualifier else []) + [
            f"HeartBtInt={self.cfg.heartbeat}",
            f"ReconnectInterval={self.cfg.reconnect_interval}",
            f"LogonTimeout={self.cfg.logon_timeout}",
            f"FileStorePath={store}",
            # Always on, no daily reset: sequence numbers continue across days (spec 3.1).
            "NonStopSession=Y",
            "UseDataDictionary=Y",
            f"DataDictionary={self.cfg.dictionary}",
            "ValidateUserDefinedFields=Y",
            "ValidateFieldsOutOfOrder=N",
            f"ResetOnLogon={'Y' if self.cfg.reset_seq_num else 'N'}",
            "ResetOnLogout=N",
            "ResetOnDisconnect=N",
            # The gateway resends nothing in v1 and we resend nothing either: a ResendRequest from it
            # is answered with a GapFill, never with stale orders. No message bodies kept on disk.
            "PersistMessages=N",
            "SocketNodelay=Y",  # QuickFIX's default is N: each small message would wait for Nagle
            f"SocketConnectHost={host}",
            f"SocketConnectPort={port}",
        ]
        if self.cfg.tls == "quickfix":
            lines += ["SSLProtocol=+TLSv1_2 +TLSv1_3", f"CertificationAuthoritiesFile={self.cfg.ca_file}"]
        return "\n".join(lines + ["[SESSION]", ""]) + "\n"

    def start(self, timeout: Optional[float] = None) -> "FixSession":
        """Connect and log on; raise :class:`LogonError` when the Logon is refused or unanswered."""
        timeout = timeout or self.cfg.logon_timeout + 5
        if self.cfg.tls == "quickfix":
            if not quickfix_has_ssl():
                raise RuntimeError("tls = quickfix, but this QuickFIX build has no OpenSSL "
                                   "(the PyPI build has none); use tls = bridge")
            if not self.cfg.ca_file:
                raise RuntimeError("tls = quickfix needs ca_file: without it QuickFIX verifies nothing")
        # One store per session kind: its sequence numbers are its own (spec 3.1).
        store = self.cfg.store_dir / self.cfg.session_name
        store.mkdir(parents=True, exist_ok=True)
        self.cfg.log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = open(self.cfg.log_dir / f"{self.cfg.session_name}.messages.log", "a")

        if self.cfg.tls == "quickfix":
            host, port = self.cfg.host, self.cfg.port
        else:
            self._bridge = TlsBridge(self.cfg.host, self.cfg.port, self.cfg.ca_file, self.cfg.server_name,
                                     on_event=lambda line: self.say(f"tls: {line}"))
            self._bridge.start()
            host, port = "127.0.0.1", self._bridge.local_port

        cfg_path = store / "client.cfg"
        cfg_path.write_text(self._settings_text(store, host, port))
        settings = fix.SessionSettings(str(cfg_path))
        self._app = Application(self)
        store_factory = fix.FileStoreFactory(settings)
        initiator_class = fix.SSLSocketInitiator if self.cfg.tls == "quickfix" else fix.SocketInitiator
        self._initiator = initiator_class(self._app, store_factory, settings)
        cod = "CancelOnDisconnect=Y, " if self.cancel_on_disconnect else ""
        sni = self.cfg.host if self.cfg.tls == "quickfix" else self.cfg.sni
        self.say(f"connecting to {self.cfg.host}:{self.cfg.port} ({self.cfg.short}: TargetSubID={self.cfg.target_sub_id}; "
                 f"TLS via {self.cfg.tls}, "
                 f"server name {sni or 'none'}; {cod}"
                 f"HeartBtInt={self.cfg.heartbeat}s; store {store})")
        self._logon_answered.clear()
        self._logout_text = None
        self._initiator.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._logged_on.wait(0.2):
                return self
            if self._logon_answered.is_set() and not self._logged_on.is_set():
                break
            if self._bridge and self._bridge.last_error:
                # No TCP / TLS, or the gateway closed the connection: give QuickFIX a moment
                # to hand over a Logout that may have come just before the close.
                self._logon_answered.wait(1.0)
                break
        why = self._logon_failure()
        self.stop()
        raise LogonError(why)

    def _logon_failure(self) -> str:
        hints = []
        if self._logout_text is not None:
            hints.append(f"the gateway answered the Logon with a Logout: {self._logout_text!r}")
            hint = logout_hint(self._logout_text, self._bridge.source_address if self._bridge else None)
            if hint:
                hints.append(hint)
            # Accepted: SendingTime from 5 s behind to 1 s ahead of the exchange clock.
            if self.clock_offset_ms is not None and not -5000 <= self.clock_offset_ms <= 1000:
                hints.append(f"your clock is about {self.clock_offset_ms:+.0f} ms off the gateway's: "
                             "sync it (NTP)")
        elif self._bridge and self._bridge.last_error:
            hints.append(self._bridge.last_error)
            if "closed" in self._bridge.last_error:
                hints.append("the gateway closed the connection without a Logout: the first message was not a "
                             "FIX Logon, or it did not arrive within 10 s")
        else:
            hints.append("no answer to the Logon")
        return "; ".join(hints)

    def stop(self) -> None:
        """Log out (QuickFIX sends Logout and waits up to 10 s for the answer) and disconnect."""
        initiator, self._initiator = self._initiator, None
        if initiator is not None:
            initiator.stop()
            # Destroy it now: QuickFIX keeps a process-wide registry of sessions by SessionID,
            # and a new session with the same CompIDs is only registered once the old one is gone.
            del initiator
        if self._bridge:
            self._bridge.stop()
            self._bridge = None
        if self._log_file:
            self._log_file.close()
            self._log_file = None

    def drop_connection(self) -> None:
        """Abort the TCP connection without a Logout (bridge mode only). QuickFIX will reconnect."""
        if self._bridge:
            self._bridge.drop()

    def __enter__(self) -> "FixSession":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ------------------------------------------------------------ sending
    def send(self, request: Request) -> Request:
        """Send ``request``; returns it (so ``req = s.send(messages.limit(...))`` keeps its ClOrdID)."""
        if not self._logged_on.is_set():
            raise NotLoggedOn(f"not logged on: {format_request(request.msg_type, request.fields, self.names)}")
        message = to_quickfix(request, self._dd, self.cfg.sender_comp_id, self.cfg.target_comp_id)
        if not fix.Session.sendToTarget(message, self.session_id):
            raise RuntimeError("QuickFIX has no such session")
        return request

    # ------------------------------------------------------------ receiving
    def mark(self) -> int:
        """A position in the inbox: wait(..., since=mark) looks only at messages after it."""
        with self._cv:
            return len(self._inbox)

    def wait(self, predicate: Callable[[Message], bool], timeout: float = 10.0, since: int = 0,
             what: str = "message") -> Message:
        """The first received message (from ``since``) matching ``predicate``; TimeoutError otherwise."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                for m in self._inbox[since:]:
                    if predicate(m):
                        return m
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"[{self.name}] no {what} within {timeout:g}s")
                self._cv.wait(left)

    def receive(self, since: int, timeout: float) -> tuple:
        """The messages received after position ``since`` and the new position.

        Waits up to ``timeout`` seconds for the first one; an empty list after that. For reading
        a stream (market data) in order: ``batch, pos = s.receive(pos, 0.5)``.
        """
        deadline = time.monotonic() + timeout
        with self._cv:
            while len(self._inbox) <= since:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            return self._inbox[since:], len(self._inbox)

    def collect(self, predicate: Callable[[Message], bool], since: int = 0) -> list:
        with self._cv:
            return [m for m in self._inbox[since:] if predicate(m)]

    def wait_report(self, cl_ord_id: Optional[str] = None, exec_type: Optional[Iterable[str] | str] = None,
                    order_id: Optional[str] = None, since: int = 0, timeout: float = 10.0) -> Message:
        """The next ExecutionReport for this ClOrdID / OrderID, of one of the ExecTypes if given.

        An OrderCancelReject (35=9) for the ClOrdID also ends the wait (it is returned).
        """
        types = {exec_type} if isinstance(exec_type, str) else set(exec_type or ())

        def match(m: Message) -> bool:
            if m.msg_type == "9":
                return cl_ord_id is not None and m[11] == cl_ord_id
            if m.msg_type != "8":
                return False
            if cl_ord_id is not None and m[11] != cl_ord_id:
                return False
            if order_id is not None and m[37] != order_id:
                return False
            return not types or m[150] in types

        what = f"ExecutionReport{' ' + '/'.join(sorted(types)) if types else ''} for {cl_ord_id or order_id}"
        return self.wait(match, timeout, since, what)

    def request(self, request: Request, until: Callable[[Message], bool], timeout: float = 10.0,
                what: str = "answer") -> Message:
        """Send and wait for the first message after it that matches ``until``."""
        since = self.mark()
        self.send(request)
        return self.wait(until, timeout, since, what)


def open_sessions(configs: Iterable[Config], **kw) -> list:
    """Start several sessions (e.g. two market makers); stops the started ones if one fails."""
    started = []
    try:
        for cfg in configs:
            started.append(FixSession(cfg, **kw).start())
    except BaseException:
        for s in started:
            s.stop()
        raise
    return started

