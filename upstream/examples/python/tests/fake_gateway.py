"""A stand-in for the gateway, for tests: TLS in front of a QuickFIX acceptor that checks the
Logon signature the way the exchange does and answers a few requests.

Each CompID has an order entry (OE), a market data (MD) and a drop copy (DC) session, all on one
port. As at the gateway, the client's TargetCompID is ``CURATED`` on every kind and the Logon's
TargetSubID (57) chooses the kind: ``OE``, ``MD`` or ``DC``. A Logon without 57, or with another
value, gets the gateway's Logout (``TargetSubID (57) must be OE, MD or DC``); one whose
TargetCompID is not ``CURATED`` gets ``TargetCompID must be CURATED``. Inside, QuickFIX keeps the
MD and DC sessions under the CompIDs ``CURATED-MD`` and ``CURATED-DC``: the TLS relay swaps the
header CompIDs of each message (and BodyLength and CheckSum with them). Messages with Symbol (55)
carry MarketType (21009) ``0`` right after it, then SecurityID (48) = the market id (``MARKET_IDS``)
and SecurityIDSource (22) = 8. Requests name their market as at the gateway (spec 4.1): by Symbol
and MarketType (absent = 0), or by SecurityID, which then picks the market; a request is refused
the way that message refuses an unknown symbol, with the gateway's Texts: ``no market btc_usdt with
MarketType 1``, ``SecurityIDSource (22) must be 8``, ``no market with SecurityID 0x…`` and
``SecurityID 0x… is not eth_usdt with MarketType 0``. The market data session answers a
MarketDataRequest with a W per symbol and,
for a subscription, plays a fixed script of changes (``MD_SCRIPT``): X for book changes and
trades, then a fresh W (as after a gap in the gateway's feed), a W with no bids or offers (the
book not available) and a full W again. A message on the wrong session kind gets
BusinessMessageReject 380 = 3, as from the gateway.

It runs in its own process (``python fake_gateway.py <dir> <CompID>=<API key hex> ...``), as the
real gateway does: it prints ``{"port": ..., "cert": ...}`` on stdout when it is ready, appends
every Logon it accepts the kind of to ``<dir>/logons.jsonl`` (with its 57), and exits when its
stdin closes.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import ipaddress
import json
import os
import select
import socket
import ssl
import sys
import threading
from decimal import Decimal
from pathlib import Path

import quickfix as fix
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from curated_fix import dictionary  # noqa: E402
from curated_fix.logon import logon_payload  # noqa: E402
from curated_fix.report import Message  # noqa: E402

SOH = "\x01"
# QuickFIX's CompIDs for the three kinds inside the stand-in; clients send and see only CURATED.
ORDER_ENTRY, MARKET_DATA, DROP_COPY = "CURATED", "CURATED-MD", "CURATED-DC"
KINDS = (ORDER_ENTRY, MARKET_DATA, DROP_COPY)
# The Logon's TargetSubID (57) -> the kind, and back.
BY_SUB_ID = {"OE": ORDER_ENTRY, "MD": MARKET_DATA, "DC": DROP_COPY}
SHORT = {kind: sub for sub, kind in BY_SUB_ID.items()}
# The name in the stand-in's certificate (with localhost and 127.0.0.1); it chooses nothing.
DOMAIN = "fake.test"
NAMES = [f"fix.{DOMAIN}"]
# The market type of every market here (spec 4.1): 0 = spot.
MARKET_TYPE = "0"
# Each market's id, its SecurityID (48): 0x and 64 lowercase hex digits, like the chain's pair id.
MARKET_IDS = {s: "0x" + hashlib.sha256(f"pair {s} {MARKET_TYPE}".encode()).hexdigest()
              for s in ("btc_usdt", "eth_usdt")}
BY_MARKET_ID = {market_id: s for s, market_id in MARKET_IDS.items()}
# SecurityIDSource (22) 8, Exchange Symbol: the exchange's own id.
EXCHANGE_SYMBOL = "8"
# The AssetList's terms of each market: Currency, RoundLot, MinTradeVol, TickSize, MinNotional, fees.
TERMS = {
    "btc_usdt": dict(name="BTC/USDT", lot="0.0001", tick="0.01", min_notional="1"),
    "eth_usdt": dict(name="ETH/USDT", lot="0.001", tick="0.01", min_notional="1"),
}
# Orders and other messages the drop copy session does not take.
ORDER_MESSAGES = {"D", "F", "G", "E", "q"}

# The books the market data session starts from: BookSeq, bids and offers (price -> size), last trade.
MD_BOOKS = {
    "btc_usdt": dict(seq=841, bids={"64999.5": "0.42", "64999": "1.2", "64998.5": "0.8", "64998": "2"},
                     offers={"65000.25": "0.13", "65000.5": "0.7", "65001": "1.1", "65002": "3"},
                     trade=("65000", "0.004", "1", "7351-1-0")),
    "eth_usdt": dict(seq=120, bids={"3199.9": "4"}, offers={"3200.1": "2.5"}, trade=None),
}
MD_STEP = 0.15  # seconds between the script's steps


# What happens to each subscribed book (btc_usdt's prices), step by step: ("book", bids, offers)
# sets levels (size None removes one) and becomes one X of the changes in the subscribed depth;
# ("trade", price, size, aggressor, TradeID) one X; ("gap", bids, offers) changes the book and
# sends it as a fresh W; ("unavailable",) a W with no bids or offers; ("back",) the full W again.
MD_SCRIPT = [
    ("book", {"64999.5": "0.38"}, {}),                    # a Change
    ("trade", "65000.25", "0.13", "1", "7351-2-0"),       # a buyer takes the best offer...
    ("book", {}, {"65000.25": None}),                     # ...which is gone: a Delete
    ("book", {"64999.75": "0.1"}, {}),                    # a New; with a small depth a level leaves: a Delete first
    ("gap", {"64999.75": None, "64999.6": "0.5"}, {"65000.5": "0.9"}),  # the gateway reloads the book: a fresh W
    ("unavailable",),                                     # a W with no bids or offers
    ("back",),                                            # a full W again
]


def instrument(symbol: str) -> list:
    """The fields that name a market on a message the gateway builds: 55, 21009, 48, 22 = 8."""
    return [(55, symbol), (21009, MARKET_TYPE), (48, MARKET_IDS[symbol]), (22, EXCHANGE_SYMBOL)]


def resolve(fields: dict):
    """The market a request names, as the gateway does (spec 4.1): ``(symbol, None)``; ``(None, Text)``
    when refused with a Text; ``(None, None)`` for an unknown Symbol (no MarketType, no SecurityID).

    ``fields``: tag -> value (a message's first values, or a group entry)."""
    symbol = fields.get(55).lower() if fields.get(55) else None
    market_type, security_id, source = fields.get(21009), fields.get(48), fields.get(22)
    if security_id is None:
        if symbol in MARKET_IDS and market_type in (None, MARKET_TYPE):
            return symbol, None
        if market_type is None and symbol not in MARKET_IDS:
            return None, None
        return None, f"no market {symbol} with MarketType {market_type or MARKET_TYPE}"
    if source is not None and source != EXCHANGE_SYMBOL:
        return None, f"SecurityIDSource (22) must be {EXCHANGE_SYMBOL}"
    found = BY_MARKET_ID.get(security_id.lower())
    if found is None:
        return None, f"no market with SecurityID {security_id}"
    if (symbol is not None and symbol != found) or (market_type is not None and market_type != MARKET_TYPE):
        return None, (f"SecurityID {security_id} is not {symbol or found} with MarketType "
                      f"{market_type or MARKET_TYPE}")
    return found, None


def echoed(fields: dict) -> list:
    """What names the market on the answer to a request: the market's fields when it names one;
    else its Symbol and MarketType (0 when absent) and, when sent, its SecurityID with SecurityIDSource."""
    symbol, _ = resolve(fields)
    if symbol:
        return instrument(symbol)
    out = []
    if fields.get(55):
        out += [(55, fields[55].lower()), (21009, fields.get(21009) or MARKET_TYPE)]
    if fields.get(48):
        out += [(48, fields[48]), (22, fields.get(22) or EXCHANGE_SYMBOL)]
    return out


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def self_signed(directory: Path, name: str = "fake-gateway"):
    """A self-signed ECDSA certificate for 127.0.0.1, localhost and NAMES; returns (cert path, key path)."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), *map(x509.DNSName, NAMES),
                                                        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                           critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = directory / f"{name}-cert.pem", directory / f"{name}-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_path, key_path


class _App(fix.Application):
    def __init__(self, gw: "FakeGateway"):
        super().__init__()
        self.gw = gw

    def onCreate(self, sid):
        pass

    def onLogon(self, sid):
        pass

    def onLogout(self, sid):
        self.gw.end_subscriptions(sid)

    def toAdmin(self, message, sid):
        pass

    def toApp(self, message, sid):
        pass

    def fromAdmin(self, message, sid):
        if message.getHeader().getField(35) != "A":
            return
        h = message.getHeader()
        fields = {t: message.getField(t) for t in (553, 95, 96) if message.isSetField(t)}
        cod = message.getField(21000) if message.isSetField(21000) else None
        sub_id = h.getField(57) if h.isSetField(57) else None
        self.gw.record_logon({"553": fields.get(553), "95": fields.get(95), "34": h.getField(34), "21000": cod,
                              "57": sub_id})
        # The relay refused a Logon without a valid 57 and chose the session by it; check it again
        # here, as QuickFIX parsed it, so a client that stops sending 57 cannot log on.
        if sub_id != SHORT[sid.getSenderCompID().getValue()]:
            raise fix.RejectLogon("TargetSubID (57) must be OE, MD or DC")
        try:
            public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(fields[553]))
            # Signed as the client sent it: TargetCompID CURATED (the relay swapped it for MD / DC); 57 is not signed.
            payload = logon_payload(h.getField(49), ORDER_ENTRY, h.getField(34), h.getField(52))
            public.verify(base64.b64decode(fields[96]), payload)
            assert fields[95] == "88" and fields[553] == self.gw.api_keys[h.getField(49)]
        except Exception:  # noqa: BLE001
            raise fix.RejectLogon("the signature does not verify")

    def fromApp(self, message, sid):
        self.gw.handle(Message(message.toString()), sid)


class FakeGateway:
    """TLS on ``self.port`` -> QuickFIX acceptor for one CompID with one API key."""

    def __init__(self, workdir: Path, api_keys: dict):
        self.workdir, self.api_keys = workdir, api_keys
        self.cert, self.key = self_signed(workdir)
        self.engine_port, self.port = free_port(), free_port()
        self.logons: list = []
        self.orders: dict = {}
        self.lists: dict = {}
        self._seq = self._exec = 0
        self.dd = fix.DataDictionary(str(dictionary.DEFAULT_PATH))
        cfg = workdir / "acceptor.cfg"
        cfg.write_text("\n".join([
            "[DEFAULT]", "ConnectionType=acceptor", f"SocketAcceptPort={self.engine_port}",
            "SocketAcceptAddress=127.0.0.1", "SocketNodelay=Y", f"FileStorePath={workdir / 'acceptor-store'}",
            "NonStopSession=Y", "UseDataDictionary=Y",
            f"DataDictionary={dictionary.DEFAULT_PATH}", "ValidateUserDefinedFields=Y",
        ] + [line for comp_id in api_keys for kind in KINDS for line in
             ("[SESSION]", "BeginString=FIX.4.4", f"SenderCompID={kind}", f"TargetCompID={comp_id}")] + [""]))
        self.subscriptions: dict = {}   # (CompID, MDReqID) -> threading.Event, set when it ends
        self._md_lock = threading.Lock()
        settings = fix.SessionSettings(str(cfg))
        self.app = _App(self)
        self.acceptor = fix.SocketAcceptor(self.app, fix.FileStoreFactory(settings), settings)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(str(self.cert), str(self.key))
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", self.port))
        self.listener.listen(4)
        self._stop = threading.Event()

    def record_logon(self, entry):
        self.logons.append(entry)
        with open(self.workdir / "logons.jsonl", "a") as f:
            f.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------ a toy order book
    def _new_id(self) -> str:
        self._seq += 1
        return "0x" + f"{self._seq:064x}"

    def _match(self, taker):
        """Fill a limit order against the other CompIDs' resting limits; IOC / FOK remainder cancelled."""
        buy = taker["54"] == "1"
        price = Decimal(taker["44"])
        book = [o for o in {id(x): x for x in self.orders.values()}.values()
                if o is not taker and o.get("sid") is not None and o["40"] == "2" and o["54"] != taker["54"]
                and o["sid"].getTargetCompID().getValue() != taker["sid"].getTargetCompID().getValue()
                and o["leaves"] > 0 and (Decimal(o["44"]) <= price if buy else Decimal(o["44"]) >= price)]
        book.sort(key=lambda o: Decimal(o["44"]) * (1 if buy else -1))
        if taker["59"] == "4" and sum(o["leaves"] for o in book) < taker["leaves"]:
            book = []
        for maker in book:
            if taker["leaves"] <= 0:
                break
            qty, px = min(maker["leaves"], taker["leaves"]), maker["44"]
            for o, liquidity in ((maker, "1"), (taker, "2")):
                o["leaves"] -= qty
                o["cum"] += qty
                o["notional"] = o.get("notional", Decimal(0)) + qty * Decimal(px)
                self._er(o["sid"], o, "F", "2" if o["leaves"] == 0 else "1",
                         extra=[(32, str(qty)), (31, px), (851, liquidity), (12, "0.00001"), (13, "3"),
                                (479, "USDT")])
        if taker["leaves"] > 0 and taker["59"] in ("3", "4"):
            self._er(taker["sid"], taker, "4", "4", extra=[(58, "ioc_reject"), (21017, "ioc_reject")])
            taker["leaves"] = Decimal(0)

    def _er(self, sid, o, exec_type, status, cl=None, extra=()):
        self._exec += 1
        if "leaves" not in o:
            o["leaves"], o["cum"] = Decimal(o["38"]), Decimal(0)
        leaves = "0" if status in "248" else str(o["leaves"])
        avg = str(o["notional"] / o["cum"]) if o.get("cum") else "0"
        body = ([(37, o["37"]), (11, cl or o["11"]), (17, str(self._exec)), (150, exec_type), (39, status)]
                + instrument(o["55"])
                + [(54, o["54"]), (38, o["38"]), (40, o["40"]), (44, o.get("44")), (99, o.get("99")),
                   (1109, o.get("1109")), (59, o["59"]), (151, leaves), (14, str(o["cum"])), (6, avg)])
        if o["40"] != "2":
            body.append((636, "N"))
        self.reply(sid, body + list(extra), "8")

    def _order(self, f, symbol, cl=None):
        ord_type = f.get(40)
        direction = f.get(1109) or ({"3": "U", "4": "U", "J": "D"}[ord_type] if ord_type != "2" else None)
        if direction and ord_type != "2" and not f.get(1109) and f.get(54) == "2":
            direction = "D" if direction == "U" else "U"
        o = {"11": cl or f.get(11), "37": self._new_id(), "55": symbol, "54": f.get(54), "38": f.get(38),
             "40": ord_type, "44": f.get(44), "99": f.get(99), "1109": direction,
             "59": f.get(59) or ("1" if ord_type in "24" else "3")}
        self.orders[o["11"]] = o
        self.orders[o["37"]] = o
        return o

    @staticmethod
    def _not_the_orders_market(msg, o):
        """An F's or G's refusal Text when it names no market or another than the order's; else None."""
        symbol, text = resolve(msg.first)
        if text:
            return text
        if symbol != o["55"]:
            return "invalid_terms: Symbol and Side must be the order's"
        return None

    def handle(self, msg, sid):
        t = msg.msg_type
        kind = sid.getSenderCompID().getValue()
        if (t == "V") != (kind == MARKET_DATA) or (kind == DROP_COPY and t in ORDER_MESSAGES):
            use = "MD" if t == "V" else "OE"
            return self.reply(sid, [(45, msg[34]), (372, t), (380, "3"),
                                    (58, f"{t} is not taken on {SHORT[kind]} sessions; use {use}")], "j")
        if t == "V":
            return self.market_data_request(msg, sid)
        if t == "D":
            symbol, text = resolve(msg.first)
            if symbol is None:   # as the gateway refuses an unknown market: 150 = 8, 103 = 1
                self._exec += 1
                return self.reply(sid, [(37, "NONE"), (11, msg[11]), (17, f"S{self._exec}"), (150, "8"), (39, "8"),
                                        (103, "1")] + echoed(msg.first) +
                                  [(54, msg[54]), (38, msg[38]), (40, msg[40]), (151, "0"), (14, "0"), (6, "0"),
                                   (58, text or "unknown_market")], "8")
            o = self._order(msg.first, symbol)
            o["sid"], o["cum"] = sid, Decimal(0)
            self._er(sid, o, "A", "A")
            self._er(sid, o, "0", "0")
            if o["40"] == "2":
                self._match(o)
        elif t == "G":
            o = self.orders.get(msg[41])
            if not o:
                return self.reply(sid, [(37, "NONE"), (11, msg[11]), (41, msg[41]), (39, "8"), (434, "2"),
                                        (102, "1")], "9")
            text = self._not_the_orders_market(msg, o)
            if text:
                return self.reply(sid, [(37, o["37"]), (11, msg[11]), (41, msg[41]), (39, "0"), (434, "2"),
                                        (102, "99"), (58, text)], "9")
            for tag in ("38", "44", "99"):
                if msg[int(tag)]:
                    o[tag] = msg[int(tag)]
            o["leaves"] = Decimal(o["38"]) - o.get("cum", Decimal(0))
            self.orders[msg[11]] = o
            self._er(sid, o, "5", "0", cl=msg[11], extra=[(41, msg[41])])
            o["11"] = msg[11]
        elif t == "F":
            if msg[41] in self.lists:
                legs = self.lists.pop(msg[41])
                for o in legs:
                    self._er(sid, o, "4", "4", extra=[(66, msg[41]), (1385, "1"), (21017, "cancel_intent")])
                self.reply(sid, [(66, msg[41]), (1385, "1"), (429, "5"), (82, "1"), (431, "6"), (83, "1"),
                                 (68, "2"), (73, "2")] + [(x, v) for o in legs for x, v in
                                                          ((11, o["11"]), (14, "0"), (39, "4"), (151, "0"),
                                                           (84, o["38"]), (6, "0"))], "N")
                return
            o = self.orders.get(msg[41])
            if not o:
                return self.reply(sid, [(37, "NONE"), (11, msg[11]), (41, msg[41]), (39, "8"), (434, "1"),
                                        (102, "1")], "9")
            text = self._not_the_orders_market(msg, o)
            if text:
                return self.reply(sid, [(37, o["37"]), (11, msg[11]), (41, msg[41]), (39, "0"), (434, "1"),
                                        (102, "99"), (58, text)], "9")
            self._er(sid, o, "4", "4", cl=msg[11], extra=[(41, msg[41]), (21017, "cancel_intent")])
            self.orders = {k: v for k, v in self.orders.items() if v is not o}
        elif t == "H":
            o = self.orders.get(msg[11])
            self._er(sid, o, "I", "0", cl=msg[11], extra=[(790, msg[790])])
        elif t == "AF":
            live = list({id(o): o for o in self.orders.values()}.values())
            if msg[585] == "1":
                symbol, text = resolve(msg.first)
                if symbol is None:   # BusinessMessageReject 380 = 0, as the gateway
                    return self.reply(sid, [(45, msg[34]), (372, "AF"), (379, msg[584]), (380, "0"),
                                            (58, text or "unknown_market")], "j")
                live = [o for o in live if o["55"] == symbol]
            if not live:   # the placeholder names the request's market, else Symbol NONE
                self._exec += 1
                named = echoed(msg.first) if msg[585] == "1" else [(55, "none"), (21009, MARKET_TYPE)]
                return self.reply(sid, [(37, "NONE"), (11, "NONE"), (17, f"S{self._exec}"), (150, "I"), (39, "8")]
                                  + named + [(54, "1"), (151, "0"), (14, "0"), (6, "0"), (584, msg[584]),
                                             (911, "0"), (912, "Y"), (58, "no live orders")], "8")
            for i, o in enumerate(live, 1):
                self._er(sid, o, "I", "0", extra=[(584, msg[584]), (911, str(len(live))),
                                                   (912, "Y" if i == len(live) else "N")])
        elif t == "x":
            symbols = list(MARKET_IDS)          # 559 = 4: every market
            if msg[559] == "0":                 # one market; none found is 560 = 2 (no Text)
                symbol, _ = resolve(msg.first)
                symbols = [symbol] if symbol else []
            head = [(320, msg[320]), (322, "al-1"), (560, "0" if symbols else "2")]
            if not symbols:
                return self.reply(sid, head, "y")
            entries = []
            for s in symbols:
                terms = TERMS[s]
                entries += instrument(s) + [(107, terms["name"]), (15, "USDT"), (561, terms["lot"]),
                                            (562, terms["lot"]), (21002, terms["tick"]),
                                            (21003, terms["min_notional"]), (21004, "0"), (21005, "10"),
                                            (21006, "N")]
            self.reply(sid, head + [(393, str(len(symbols))), (893, "Y"), (146, str(len(symbols)))] + entries, "y")
        elif t == "q":
            comp_id = sid.getTargetCompID().getValue()
            live = list({id(o): o for o in self.orders.values()
                         if o.get("sid") is not None and o["sid"].getTargetCompID().getValue() == comp_id}.values())
            named = []
            if msg[530] == "1":
                symbol, text = resolve(msg.first)
                named = echoed(msg.first)
                if symbol is None:   # 531 = 0, 532 = 1, as the gateway
                    return self.reply(sid, [(11, msg[11]), (37, "NONE"), (530, "1"), (531, "0"), (532, "1")]
                                      + named + [(58, text or "unknown_market")], "r")
                live = [o for o in live if o["55"] == symbol]
            self._seq += 1
            self.reply(sid, [(11, msg[11]), (37, f"mc-{self._seq}"), (530, msg[530]), (531, msg[530]),
                             (533, str(len(live)))] + named, "r")
            for o in live:
                self._er(sid, o, "4", "4", cl=msg[11], extra=[(21017, "cancel_intent")])
            self.orders = {k: v for k, v in self.orders.items() if all(v is not o for o in live)}
        elif t == "E":
            list_id = msg[66]
            entries = msg.groups(73, 11)
            named = [resolve(e) for e in entries]
            refused = next((text or "unknown_market" for symbol, text in named if symbol is None), None)
            if refused:   # an OCO is refused whole: ListStatus 431 = 7, 1386 = 99
                return self.reply(sid, [(66, list_id), (1385, "1"), (429, "2"), (82, "1"), (431, "7"), (1386, "99"),
                                        (83, "1"), (444, refused), (68, "2"), (73, "0")], "N")
            legs = [self._order(dict(e), symbol, cl=e[11]) for e, (symbol, _) in zip(entries, named)]
            self.lists[list_id] = legs
            self.reply(sid, [(66, list_id), (1385, "1"), (21016, legs[0]["37"]), (429, "4"), (82, "1"), (431, "3"),
                             (83, "1"), (68, "2"), (73, "2")] +
                       [(x, v) for o in legs for x, v in ((11, o["11"]), (14, "0"), (39, "A"), (151, o["38"]),
                                                          (84, "0"), (6, "0"))], "N")
            for o, other in ((legs[0], legs[1]), (legs[1], legs[0])):
                self._er(sid, o, "0", "0", extra=[(66, list_id), (1385, "1"), (21015, other["37"]),
                                                   (21016, legs[0]["37"])])

    # ------------------------------------------------------------ market data
    def market_data_request(self, msg, sid):
        """V: the gateway's checks (spec 4.9, A.7), then a W per symbol; for 263 = 1 the script."""
        comp_id = sid.getTargetCompID().getValue()
        req_id, sub = msg[262], msg[263]
        types = msg.all(269)
        related = msg.groups(146, 55, {55, 21009, 48, 22})

        def refuse(reason, text):
            self.reply(sid, [(262, req_id), (281, reason), (58, text)], "Y")

        with self._md_lock:
            live = [k for k in self.subscriptions if k[0] == comp_id]
            if sub == "2":
                done = self.subscriptions.pop((comp_id, req_id), None)
                if done is None:
                    return refuse("4", f"no live subscription {req_id}")
                done.set()
                return None  # no answer
            if sub not in ("0", "1"):
                return refuse("4", f"SubscriptionRequestType {sub} not supported")
            if (comp_id, req_id) in self.subscriptions:
                return refuse("1", f"MDReqID {req_id} is in use")
            if sub == "1" and len(live) >= 20:
                return refuse("2", "20 live subscriptions")
        depth = int(msg[264])
        if depth > 500:
            return refuse("5", "MarketDepth over 500")
        if sub == "1" and msg[265] not in (None, "1"):
            return refuse("6", "only MDUpdateType 1")
        if msg[266] == "N":
            return refuse("7", "only AggregatedBook Y")
        bad = [x for x in types if x not in ("0", "1", "2")]
        if bad:
            return refuse("8", f"MDEntryType {bad[0]} not supported")
        symbols = []
        for entry in related:   # Symbol starts each entry; MarketType (absent = 0) and SecurityID must agree
            symbol, text = resolve(entry)
            if symbol is None:
                return refuse("0", text or f"unknown symbol {entry.get(55)}")
            symbols.append(symbol)
        books = {s: {"seq": MD_BOOKS[s]["seq"], "bids": dict(MD_BOOKS[s]["bids"]),
                     "offers": dict(MD_BOOKS[s]["offers"]), "trade": MD_BOOKS[s]["trade"]} for s in symbols}
        for s in symbols:
            self._md_snapshot(sid, req_id, s, books[s], depth or 500, types)
        if sub == "1":
            done = threading.Event()
            with self._md_lock:
                self.subscriptions[(comp_id, req_id)] = done
            threading.Thread(target=self._md_play, args=(sid, req_id, books, depth or 500, types, done),
                             daemon=True).start()
        return None

    def end_subscriptions(self, sid):
        """Subscriptions end with their session (spec 4.9)."""
        if sid.getSenderCompID().getValue() != MARKET_DATA:
            return
        comp_id = sid.getTargetCompID().getValue()
        with self._md_lock:
            for key in [k for k in self.subscriptions if k[0] == comp_id]:
                self.subscriptions.pop(key).set()

    @staticmethod
    def _top(levels: dict, bids: bool, depth: int) -> dict:
        ordered = sorted(levels.items(), key=lambda kv: Decimal(kv[0]), reverse=bids)
        return dict(ordered[:depth])

    def _md_snapshot(self, sid, req_id, symbol, book, depth, types, available=True):
        entries = []
        if available:
            for kind, side, bids in (("0", book["bids"], True), ("1", book["offers"], False)):
                if kind in types:
                    for pos, (px, size) in enumerate(self._top(side, bids, depth).items(), 1):
                        entries += [(269, kind), (270, px), (271, size), (290, str(pos))]
        if "2" in types and book["trade"]:
            px, size, aggressor, trade_id = book["trade"]
            entries += [(269, "2"), (270, px), (271, size), (272, "20261201"), (273, "08:00:00.123"),
                        (21001, aggressor), (21031, trade_id)]
        seq = [(21032, str(book["seq"]))] if available else []
        count = sum(1 for t, _ in entries if t == 269)
        self.reply(sid, [(262, req_id)] + instrument(symbol) + seq + [(268, str(count))] + entries, "W")

    def _md_play(self, sid, req_id, books, depth, types, done):
        for step in MD_SCRIPT:
            if done.wait(MD_STEP):
                return
            for symbol, book in books.items():
                if symbol != "btc_usdt":  # the script's prices are btc_usdt's; the others only get their W
                    continue
                action = step[0]
                if action == "trade":
                    if "2" in types:
                        _, px, size, aggressor, trade_id = step
                        tick = "0" if not book["trade"] or Decimal(px) > Decimal(book["trade"][0]) else "2"
                        self.reply(sid, [(262, req_id), (268, "1"), (279, "0"), (269, "2"), *instrument(symbol),
                                         (270, px), (271, size), (272, "20261201"), (273, "08:00:01.000"),
                                         (274, tick), (21001, aggressor), (21031, trade_id)], "X")
                    book["trade"] = step[1:]
                elif action in ("book", "gap"):
                    before = {k: self._top(book[k], k == "bids", depth) for k in ("bids", "offers")}
                    for key, changes in (("bids", step[1]), ("offers", step[2])):
                        for px, size in changes.items():
                            if size is None:
                                book[key].pop(px, None)
                            else:
                                book[key][px] = size
                    book["seq"] += 1 if action == "book" else 5
                    if action == "gap":
                        self._md_snapshot(sid, req_id, symbol, book, depth, types)
                        continue
                    self._md_changes(sid, req_id, symbol, book, before, depth, types)
                elif action == "unavailable":
                    self._md_snapshot(sid, req_id, symbol, book, depth, types, available=False)
                elif action == "back":
                    book["seq"] += 1
                    self._md_snapshot(sid, req_id, symbol, book, depth, types)

    def _md_changes(self, sid, req_id, symbol, book, before, depth, types):
        """One X for a book record: the changes in the subscribed depth, Deletes first."""
        deletes, others = [], []
        seq = str(book["seq"])
        for kind, key in (("0", "bids"), ("1", "offers")):
            if kind not in types:
                continue
            after = self._top(book[key], key == "bids", depth)
            for px in before[key]:
                if px not in after:
                    deletes += [(279, "2"), (269, kind), *instrument(symbol), (270, px), (21032, seq)]
            for px, size in after.items():
                if px not in before[key]:
                    others += [(279, "0"), (269, kind), *instrument(symbol), (270, px), (271, size),
                               (21032, seq)]
                elif before[key][px] != size:
                    others += [(279, "1"), (269, kind), *instrument(symbol), (270, px), (271, size),
                               (21032, seq)]
        entries = deletes + others
        if entries:
            count = sum(1 for t, _ in entries if t == 279)
            self.reply(sid, [(262, req_id), (268, str(count))] + entries, "X")

    def reply(self, sid, body, msg_type="8"):
        header = (f"8=FIX.4.4{SOH}9=0{SOH}35={msg_type}{SOH}49={sid.getSenderCompID().getValue()}{SOH}"
                  f"56={sid.getTargetCompID().getValue()}{SOH}34=1{SOH}52=20260101-00:00:00{SOH}")
        text = header + "".join(f"{t}={v}{SOH}" for t, v in body if v is not None) + f"10=000{SOH}"
        fix.Session.sendToTarget(fix.Message(text, self.dd, False), sid)

    def start(self):
        self.acceptor.start()
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def _serve(self):
        self.listener.settimeout(0.5)
        while not self._stop.is_set():
            try:
                raw, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            raw.settimeout(None)
            threading.Thread(target=self._relay, args=(raw,), daemon=True).start()

    def _relay(self, raw):
        try:
            tls = self.ctx.wrap_socket(raw, server_side=True)
        except (OSError, ssl.SSLError):
            raw.close()
            return
        kind = None   # chosen by the Logon's TargetSubID (57)
        inbound, outbound = Framer(), Framer()
        try:
            engine = socket.create_connection(("127.0.0.1", self.engine_port))
        except OSError:
            tls.close()
            return
        for s in (tls, engine):
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        socks = [tls, engine]
        try:
            while not self._stop.is_set():
                readable = [tls] if tls.pending() else select.select(socks, [], [], 0.5)[0]
                for s in readable:
                    data = s.recv(65536)
                    if not data:
                        return
                    if s is tls:
                        for message in inbound.feed(data):
                            if kind is None:   # the Logon: the gateway's checks of 56 and 57
                                if field_of(message, 56) != ORDER_ENTRY:
                                    tls.sendall(refuse_logon(message, "TargetCompID must be CURATED"))
                                    return
                                kind = BY_SUB_ID.get(field_of(message, 57))
                                if kind is None:
                                    tls.sendall(refuse_logon(message, "TargetSubID (57) must be OE, MD or DC"))
                                    return
                            engine.sendall(swap(message, 56, kind) if kind != ORDER_ENTRY else message)
                    else:
                        for message in outbound.feed(data):
                            tls.sendall(swap(message, 49, ORDER_ENTRY) if kind != ORDER_ENTRY else message)
        except (OSError, ssl.SSLError):
            pass
        finally:
            for s in socks:
                try:
                    s.close()
                except OSError:
                    pass

    def stop(self):
        self._stop.set()
        try:
            self.listener.close()
        except OSError:
            pass
        self.acceptor.stop()


class Framer:
    """Whole FIX messages out of a byte stream, framed by BodyLength (9)."""

    def __init__(self):
        self.buf = b""

    def feed(self, data: bytes) -> list:
        self.buf += data
        out = []
        while True:
            start = self.buf.find(b"9=")
            end = self.buf.find(b"\x01", start) if start >= 0 else -1
            if end < 0:
                return out
            total = end + 1 + int(self.buf[start + 2:end]) + 7  # the body, then 10=nnn<SOH>
            if len(self.buf) < total:
                return out
            out.append(self.buf[:total])
            self.buf = self.buf[total:]


def field_of(message: bytes, tag: int):
    prefix = f"{tag}=".encode()
    for item in message.split(b"\x01"):
        if item.startswith(prefix):
            return item[len(prefix):].decode()
    return None


def build(fields: list) -> bytes:
    """A message of (tag, value) pairs after 8 and 9, with BodyLength and CheckSum computed."""
    body = "".join(f"{t}={v}{SOH}" for t, v in fields).encode()
    head = f"8=FIX.4.4{SOH}9={len(body)}{SOH}".encode()
    return head + body + f"10={sum(head + body) % 256:03d}{SOH}".encode()


def swap(message: bytes, tag: int, value: str) -> bytes:
    """The message with header field ``tag`` (49 or 56) set to ``value``; BodyLength and CheckSum follow."""
    fields = [item.decode().split("=", 1) for item in message.split(b"\x01") if item]
    return build([(t, value if t == str(tag) else v) for t, v in fields if t not in ("8", "9", "10")])


def refuse_logon(message: bytes, text: str) -> bytes:
    """The gateway's Logout for a refused Logon (a wrong TargetCompID or TargetSubID), numbered 1."""
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H:%M:%S.%f")[:-3]
    return build([("35", "5"), ("49", ORDER_ENTRY), ("56", field_of(message, 49) or ""), ("34", "1"),
                  ("52", now), ("58", text)])


def main() -> None:
    workdir = Path(sys.argv[1])
    gw = FakeGateway(workdir, dict(arg.split("=", 1) for arg in sys.argv[2:])).start()
    print(json.dumps({"port": gw.port, "cert": str(gw.cert)}), flush=True)
    sys.stdin.read()  # until the test closes our stdin
    os._exit(0)


if __name__ == "__main__":
    main()
