"""Builders for the application messages a market maker sends (spec chapters 4 and 5): orders,
cancels, replaces, status requests, OCO, TP/SL and market data requests.

Every builder returns a :class:`Request`: the MsgType and the body fields in
order, as ``(tag, value)`` pairs. :class:`curated_fix.session.FixSession` turns
it into a QuickFIX message (the header and trailer are QuickFIX's).

The builders check what the spec rejects outright (for example a Price on a
stop-market order) so that mistakes show up before the order is sent; the
exchange still checks everything else (tick, lot, minimum notional, balance).

Prices and quantities are decimal strings, ``Decimal``s or ints. Floats are
refused: ``0.1 + 0.2`` is not a price.

Markets (spec 4.1): a request names its market by Symbol (55), as in rev 0.16. Builders that
take ``market_id`` also send, right after it, SecurityID (48) = the market id (``0x`` and 64 hex
digits, the chain's pair id) and SecurityIDSource (22) = 8. The market id then picks the market,
and a Symbol sent with it must be that market's (the gateway refuses the request otherwise). With
``market_id`` the symbol may be left out (``None``), except in a MarketDataRequest, whose entries
start with Symbol.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional, Union

Number = Union[str, int, Decimal]

# Side (54)
BUY = "1"
SELL = "2"
# OrdType (40)
LIMIT = "2"
STOP = "3"            # stop-market: becomes a market order when triggered
STOP_LIMIT = "4"
MARKET_IF_TOUCHED = "J"
STOP_TYPES = (STOP, STOP_LIMIT, MARKET_IF_TOUCHED)
# TimeInForce (59)
GTC = "1"
IOC = "3"
FOK = "4"
# ExecInst (18)
POST_ONLY = "6"
# TriggerPriceDirection (1109), Tp/SlTriggerDirection (21022 / 21026)
UP = "U"
DOWN = "D"
# OrderTypeFilter (21030)
FILTER_ALL = "0"
FILTER_LIMIT = "1"
FILTER_STOP = "2"
# SecurityID (48) = the market id, with SecurityIDSource (22) = 8 (Exchange Symbol) (spec 4.1)
SECURITY_ID = 48
SECURITY_ID_SOURCE = 22
EXCHANGE_SYMBOL = "8"
_MARKET_ID = re.compile(r"0x[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class Request:
    """An application message to send: MsgType and ordered body fields."""

    msg_type: str
    fields: tuple

    def get(self, tag: int) -> Optional[str]:
        for t, v in self.fields:
            if t == tag:
                return v
        return None

    def all(self, tag: int) -> list:
        return [v for t, v in self.fields if t == tag]

    def tags(self) -> list:
        return [t for t, _ in self.fields]

    @property
    def cl_ord_id(self) -> Optional[str]:
        return self.get(11)


# ---------------------------------------------------------------- values

def new_cl_ord_id() -> str:
    """A fresh ClOrdID: a UUID v7 (time-ordered, 36 characters), as spec 4.3 recommends.

    ClOrdIDs must never repeat for the account, across days and restarts.
    """
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76                       # version 7
    value |= ((rand >> 62) & 0xFFF) << 64    # rand_a, 12 bits
    value |= 0b10 << 62                      # RFC 4122 variant
    value |= rand & ((1 << 62) - 1)          # rand_b, 62 bits
    return str(uuid.UUID(int=value))


def fix_time(when: Optional[datetime] = None) -> str:
    """UTCTimestamp with milliseconds: ``YYYYMMDD-HH:MM:SS.sss``."""
    when = when or datetime.now(timezone.utc)
    when = when.astimezone(timezone.utc)
    return when.strftime("%Y%m%d-%H:%M:%S.") + f"{when.microsecond // 1000:03d}"


def decimal_text(value: Number, name: str = "value") -> str:
    """A price or quantity as FIX wants it: plain decimal, no exponent."""
    if isinstance(value, float):
        raise TypeError(f"{name}: pass a str or Decimal, not a float ({value!r})")
    if isinstance(value, bool):
        raise TypeError(f"{name}: not a number: {value!r}")
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{name}: not a decimal number: {value!r}") from None
    if not d.is_finite():
        raise ValueError(f"{name}: not a finite number: {value!r}")
    if d <= 0:
        raise ValueError(f"{name}: must be positive: {value!r}")
    return format(d, "f")


def _check_id(value: str, name: str) -> str:
    if not value or len(value) > 36 or not all(33 <= ord(c) <= 126 for c in value):
        raise ValueError(f"{name}: 1 to 36 printable ASCII characters without spaces: {value!r}")
    return value


def market_id_text(value: str) -> str:
    """A market id as the gateway sends it: ``0x`` and 64 lowercase hex digits (any case taken)."""
    text = str(value).strip() if value is not None else ""
    if not _MARKET_ID.fullmatch(text):
        raise ValueError(f"market_id: 0x and 64 hex digits (the market's SecurityID 48), not {value!r}")
    return text.lower()


def instrument(symbol: Optional[str], market_id: Optional[str] = None) -> list:
    """The fields that name a market: Symbol (55), then, with ``market_id``, SecurityID (48) and
    SecurityIDSource (22) = 8. One of the two is needed; with ``market_id`` the symbol may be None."""
    if not symbol and not market_id:
        raise ValueError("name the market: a symbol and/or a market_id")
    out = [(55, symbol)] if symbol else []
    if market_id:
        out += [(SECURITY_ID, market_id_text(market_id)), (SECURITY_ID_SOURCE, EXCHANGE_SYMBOL)]
    return out


def _side(side: str) -> str:
    s = {"buy": BUY, "sell": SELL, "b": BUY, "s": SELL}.get(str(side).lower(), str(side))
    if s not in (BUY, SELL):
        raise ValueError(f"side: '1' / 'buy' or '2' / 'sell', not {side!r}")
    return s


def _direction(direction: Optional[str], name: str) -> Optional[str]:
    if direction is None:
        return None
    d = {"up": UP, "above": UP, "down": DOWN, "below": DOWN}.get(str(direction).lower(), str(direction))
    if d not in (UP, DOWN):
        raise ValueError(f"{name}: 'U' (up) or 'D' (down), not {direction!r}")
    return d


# ---------------------------------------------------------------- TP/SL templates (spec 4.13)

@dataclass(frozen=True)
class Template:
    """A TP or SL child-order template on a limit order.

    ``price`` given: a stop-limit child (type 4) with that limit price;
    otherwise a stop-market child (type 3). ``direction`` is inferred by the
    exchange when not given (TP up / SL down for a buy parent; the other way
    round for a sell parent).
    """

    trigger_px: Number
    price: Optional[Number] = None
    direction: Optional[str] = None

    def tags(self, base: int) -> list:
        """Fields for TP (base 21020) or SL (base 21024)."""
        out = [(base, STOP_LIMIT if self.price is not None else STOP),
               (base + 1, decimal_text(self.trigger_px, "trigger_px"))]
        d = _direction(self.direction, "direction")
        if d:
            out.append((base + 2, d))
        if self.price is not None:
            out.append((base + 3, decimal_text(self.price, "price")))
        return out


TP_BASE = 21020
SL_BASE = 21024


# ---------------------------------------------------------------- orders (spec 5.1)

def _order_fields(symbol: Optional[str], side: str, qty: Number, ord_type: str, price: Optional[Number],
                  stop_px: Optional[Number], tif: Optional[str], post_only: bool,
                  trigger_direction: Optional[str], tp: Optional[Template], sl: Optional[Template],
                  transact_time: Optional[str], market_id: Optional[str] = None) -> list:
    if ord_type not in (LIMIT,) + STOP_TYPES:
        raise ValueError(f"ord_type: 2 (limit), 3 (stop), 4 (stop-limit) or J (MIT), not {ord_type!r}")
    if tif is not None and tif not in (GTC, IOC, FOK):
        raise ValueError(f"tif: 1 (GTC), 3 (IOC) or 4 (FOK), not {tif!r}")
    market_on_trigger = ord_type in (STOP, MARKET_IF_TOUCHED)
    if ord_type in (LIMIT, STOP_LIMIT) and price is None:
        raise ValueError(f"OrdType {ord_type} needs a price")
    if market_on_trigger and price is not None:
        raise ValueError(f"OrdType {ord_type} triggers a market order: no price")
    if ord_type in STOP_TYPES and stop_px is None:
        raise ValueError(f"OrdType {ord_type} needs stop_px (the trigger price)")
    if ord_type == LIMIT and stop_px is not None:
        raise ValueError("a limit order has no stop_px")
    if ord_type == LIMIT and trigger_direction is not None:
        raise ValueError("a limit order has no trigger direction")
    if market_on_trigger and tif == GTC:
        raise ValueError(f"OrdType {ord_type} is IOC (default) or FOK, not GTC")
    if market_on_trigger and post_only:
        raise ValueError(f"OrdType {ord_type} cannot be post-only")
    if (tp or sl) and ord_type != LIMIT:
        raise ValueError("TP/SL templates go on limit orders only")

    body = instrument(symbol, market_id) + [(54, _side(side)), (60, transact_time or fix_time()),
                                            (38, decimal_text(qty, "qty")), (40, ord_type)]
    if price is not None:
        body.append((44, decimal_text(price, "price")))
    if stop_px is not None:
        body.append((99, decimal_text(stop_px, "stop_px")))
    d = _direction(trigger_direction, "trigger_direction")
    if d:
        body.append((1109, d))
    if tif is not None:
        body.append((59, tif))
    if post_only:
        body.append((18, POST_ONLY))
    if tp:
        body += tp.tags(TP_BASE)
    if sl:
        body += sl.tags(SL_BASE)
    return body


def new_order(symbol: Optional[str], side: str, qty: Number, ord_type: str = LIMIT,
              price: Optional[Number] = None, stop_px: Optional[Number] = None, tif: Optional[str] = None,
              post_only: bool = False, trigger_direction: Optional[str] = None, tp: Optional[Template] = None,
              sl: Optional[Template] = None, cl_ord_id: Optional[str] = None,
              account: Optional[str] = None, transact_time: Optional[str] = None,
              market_id: Optional[str] = None) -> Request:
    """NewOrderSingle (35=D), any order type the exchange takes.

    ``market_id``: also send SecurityID (48) = it and SecurityIDSource (22) = 8; ``symbol`` may then
    be None (the market id alone names the market).
    """
    body = [(11, _check_id(cl_ord_id or new_cl_ord_id(), "cl_ord_id"))]
    if account:
        body.append((1, account))
    body += _order_fields(symbol, side, qty, ord_type, price, stop_px, tif, post_only,
                          trigger_direction, tp, sl, transact_time, market_id)
    return Request("D", tuple(body))


def limit(symbol: str, side: str, qty: Number, price: Number, tif: str = GTC, post_only: bool = False,
          tp: Optional[Template] = None, sl: Optional[Template] = None, **kw) -> Request:
    """A limit order (GTC unless told otherwise), optionally post-only and with TP/SL templates."""
    return new_order(symbol, side, qty, LIMIT, price=price, tif=tif, post_only=post_only, tp=tp, sl=sl, **kw)


def ioc(symbol: str, side: str, qty: Number, price: Number, **kw) -> Request:
    """Immediate-or-cancel limit: fills what it can now, the rest is cancelled."""
    return limit(symbol, side, qty, price, tif=IOC, **kw)


def fok(symbol: str, side: str, qty: Number, price: Number, **kw) -> Request:
    """Fill-or-kill limit: fills completely now or not at all."""
    return limit(symbol, side, qty, price, tif=FOK, **kw)


def post_only(symbol: str, side: str, qty: Number, price: Number, **kw) -> Request:
    """Maker-only limit (ExecInst 6): rejected instead of taking liquidity."""
    return limit(symbol, side, qty, price, post_only=True, **kw)


def stop_limit(symbol: str, side: str, qty: Number, stop_px: Number, price: Number,
               direction: Optional[str] = None, tif: Optional[str] = None, post_only: bool = False,
               **kw) -> Request:
    """Stop-limit (40=4): a limit order at ``price`` once a trade reaches ``stop_px``."""
    return new_order(symbol, side, qty, STOP_LIMIT, price=price, stop_px=stop_px, tif=tif,
                     post_only=post_only, trigger_direction=direction, **kw)


def stop_market(symbol: str, side: str, qty: Number, stop_px: Number, direction: Optional[str] = None,
                tif: Optional[str] = None, **kw) -> Request:
    """Stop (40=3): a market order once a trade reaches ``stop_px``.

    Without ``direction`` the exchange infers the classic stop: up for a buy,
    down for a sell.
    """
    return new_order(symbol, side, qty, STOP, stop_px=stop_px, tif=tif, trigger_direction=direction, **kw)


def market_if_touched(symbol: str, side: str, qty: Number, stop_px: Number, direction: Optional[str] = None,
                      tif: Optional[str] = None, **kw) -> Request:
    """Market-if-touched (40=J): a market order once a trade reaches ``stop_px``.

    Without ``direction`` the exchange infers the take-profit style: down for
    a buy, up for a sell.
    """
    return new_order(symbol, side, qty, MARKET_IF_TOUCHED, stop_px=stop_px, tif=tif,
                     trigger_direction=direction, **kw)


# ---------------------------------------------------------------- cancel / replace / status

def _target(orig_cl_ord_id: Optional[str], order_id: Optional[str]) -> list:
    if not orig_cl_ord_id and not order_id:
        raise ValueError("name the order: orig_cl_ord_id and/or order_id")
    out = []
    if order_id:
        out.append((37, order_id))
    # OrigClOrdID is required by the spec; with only an OrderID we repeat it there
    # (the gateway takes an OrderID-shaped 41 as that order).
    out.append((41, orig_cl_ord_id or order_id))
    return out


def cancel(orig_cl_ord_id: Optional[str], symbol: Optional[str], side: str, order_id: Optional[str] = None,
           cl_ord_id: Optional[str] = None, market_id: Optional[str] = None) -> Request:
    """OrderCancelRequest (35=F). ``orig_cl_ord_id``: any earlier ClOrdID of the order (or an OCO's ListID).
    ``market_id``: also send SecurityID (48) and SecurityIDSource (22) = 8, the order's market."""
    body = _target(orig_cl_ord_id, order_id)
    body += [(11, _check_id(cl_ord_id or new_cl_ord_id(), "cl_ord_id"))] + instrument(symbol, market_id)
    body += [(54, _side(side)), (60, fix_time())]
    return Request("F", tuple(body))


def replace(orig_cl_ord_id: Optional[str], symbol: Optional[str], side: str, qty: Number,
            ord_type: str = LIMIT, price: Optional[Number] = None, stop_px: Optional[Number] = None,
            order_id: Optional[str] = None, cl_ord_id: Optional[str] = None,
            market_id: Optional[str] = None) -> Request:
    """OrderCancelReplaceRequest (35=G).

    ``qty`` is the new total quantity (filled included). Fields not given keep
    their value: no ``price`` means the price stays. ``stop_px`` only on an
    untriggered stop order.
    """
    if ord_type in (STOP, MARKET_IF_TOUCHED) and price is not None:
        raise ValueError(f"OrdType {ord_type} has no price")
    if ord_type == LIMIT and stop_px is not None:
        raise ValueError("a limit order has no stop_px")
    body = _target(orig_cl_ord_id, order_id)
    body += [(11, _check_id(cl_ord_id or new_cl_ord_id(), "cl_ord_id"))] + instrument(symbol, market_id)
    body += [(54, _side(side)), (60, fix_time()), (38, decimal_text(qty, "qty")), (40, ord_type)]
    if price is not None:
        body.append((44, decimal_text(price, "price")))
    if stop_px is not None:
        body.append((99, decimal_text(stop_px, "stop_px")))
    return Request("G", tuple(body))


def order_status(cl_ord_id: Optional[str], symbol: str, side: str, order_id: Optional[str] = None,
                 req_id: Optional[str] = None) -> Request:
    """OrderStatusRequest (35=H): answered by one ExecutionReport with ExecType I."""
    if not cl_ord_id and not order_id:
        raise ValueError("name the order: cl_ord_id and/or order_id")
    body = [(11, cl_ord_id or order_id)]
    if order_id:
        body.append((37, order_id))
    body += [(55, symbol), (54, _side(side)), (790, req_id or new_cl_ord_id())]
    return Request("H", tuple(body))


def mass_status(req_id: Optional[str] = None, symbol: Optional[str] = None, side: Optional[str] = None,
                order_type_filter: Optional[str] = None, market_id: Optional[str] = None) -> Request:
    """OrderMassStatusRequest (35=AF): one ExecType I report per live order, the last with 912=Y.
    One market's (585 = 1) with ``symbol`` and / or ``market_id``; else every market's (7)."""
    one = bool(symbol or market_id)
    body = [(584, req_id or new_cl_ord_id()), (585, "1" if one else "7")]
    if one:
        body += instrument(symbol, market_id)
    if side:
        body.append((54, _side(side)))
    if order_type_filter is not None:
        body.append((21030, order_type_filter))
    return Request("AF", tuple(body))


def mass_cancel(symbol: Optional[str] = None, order_type_filter: Optional[str] = None,
                cl_ord_id: Optional[str] = None, market_id: Optional[str] = None) -> Request:
    """OrderMassCancelRequest (35=q): every order, or one market's (``symbol`` and / or ``market_id``);
    optionally only limits or only stops."""
    one = bool(symbol or market_id)
    body = [(11, _check_id(cl_ord_id or new_cl_ord_id(), "cl_ord_id")), (530, "1" if one else "7")]
    if one:
        body += instrument(symbol, market_id)
    if order_type_filter is not None:
        body.append((21030, order_type_filter))
    body.append((60, fix_time()))
    return Request("q", tuple(body))


def asset_list(symbol: Optional[str] = None, req_id: Optional[str] = None,
               market_id: Optional[str] = None) -> Request:
    """AssetListRequest (35=x, FIX's SecurityListRequest): markets with their market id (SecurityID 48),
    tick, lot, minimum notional and fees. Every market (559 = 4), or one (559 = 0) by ``symbol`` and / or
    ``market_id``."""
    one = bool(symbol or market_id)
    body = [(320, req_id or new_cl_ord_id()), (559, "0" if one else "4")]
    if one:
        body += instrument(symbol, market_id)
    return Request("x", tuple(body))


# ---------------------------------------------------------------- OCO (spec 4.12)

@dataclass(frozen=True)
class Leg:
    """One OCO leg: a stop at ``stop_px``; with ``price`` a stop-limit, otherwise a stop-market."""

    stop_px: Number
    price: Optional[Number] = None
    tif: Optional[str] = None
    post_only: bool = False
    cl_ord_id: Optional[str] = field(default=None, compare=False)


def oco(symbol: Optional[str], side: str, qty: Number, take_profit: Leg, stop_loss: Leg,
        list_id: Optional[str] = None, market_id: Optional[str] = None) -> Request:
    """NewOrderList (35=E) with ContingencyType 1: a take-profit and a stop-loss, one cancels the other.

    The trigger directions follow from the side (spec 4.12): selling, the TP
    leg triggers up and the SL leg down; buying, the TP leg triggers down and
    the SL leg up. ListID and both legs' ClOrdIDs are fresh and all different.
    """
    s = _side(side)
    tp_dir, sl_dir = (UP, DOWN) if s == SELL else (DOWN, UP)
    list_id = _check_id(list_id or new_cl_ord_id(), "list_id")
    body = [(66, list_id), (394, "3"), (1385, "1"), (68, "2"), (73, "2")]
    ids = {list_id}
    now = fix_time()
    for seq, (leg, direction) in enumerate([(take_profit, tp_dir), (stop_loss, sl_dir)], start=1):
        ord_type = STOP_LIMIT if leg.price is not None else STOP
        cl = _check_id(leg.cl_ord_id or new_cl_ord_id(), "cl_ord_id")
        if cl in ids:
            raise ValueError("ListID and the legs' ClOrdIDs must all be different")
        ids.add(cl)
        fields = _order_fields(symbol, s, qty, ord_type, leg.price, leg.stop_px, leg.tif, leg.post_only,
                               direction, None, None, now, market_id)
        body += [(11, cl), (67, str(seq))] + fields
    return Request("E", tuple(body))


# ---------------------------------------------------------------- market data (spec 4.9, 5.13)

# SubscriptionRequestType (263)
SNAPSHOT = "0"            # one W per symbol, nothing after it
SUBSCRIBE = "1"           # one W per symbol, then X for every change
UNSUBSCRIBE = "2"         # no answer
# MDEntryType (269)
BID = "0"
OFFER = "1"
TRADE = "2"
MD_ENTRY_TYPES = {"bid": BID, "offer": OFFER, "trade": TRADE}
MAX_DEPTH = 500           # MarketDepth (264) 0 means this many levels
MAX_SUBSCRIPTIONS = 20    # live subscriptions (263 = 1) per session


def _entry_type(value: str) -> str:
    t = MD_ENTRY_TYPES.get(str(value).lower(), str(value))
    if t not in (BID, OFFER, TRADE):
        raise ValueError(f"entry type: 0 / bid, 1 / offer or 2 / trade, not {value!r} (the session statistics "
                         "4 / 7 / 8 / B are not provided: the gateway answers Y 281 = 8)")
    return t


def market_data_request(symbols, depth: int = 10, entry_types=(BID, OFFER, TRADE),
                        subscription: str = SUBSCRIBE, md_req_id: Optional[str] = None,
                        live=(), market_ids: Optional[dict] = None) -> Request:
    """MarketDataRequest (35=V), taken only on a market data (MD) session (spec 3.1).

    ``symbols``: one symbol or several (one subscription covers them all). ``depth``: MarketDepth,
    0 for 500 levels, 1 for the best bid and offer, N for the top N (N <= 500). ``entry_types``:
    any of bid / offer / trade (``"0"``, ``"1"``, ``"2"`` or the names). ``subscription``:
    :data:`SUBSCRIBE` (snapshot, then updates) or :data:`SNAPSHOT` (snapshot only); unsubscribe
    with :func:`market_data_unsubscribe`. ``live``: the MDReqIDs of the session's live
    subscriptions, to refuse a reused MDReqID or a 21st subscription before the gateway does
    (Y 281 = 1 / 2). ``market_ids``: symbol -> market id; those entries also carry SecurityID (48)
    and SecurityIDSource (22) = 8 after their Symbol, which the gateway checks against each other
    (each entry still needs its Symbol: it starts the group). MDUpdateType 265 = 1 and
    AggregatedBook 266 = Y are the only values taken, so they are not parameters.
    """
    sub = {"snapshot": SNAPSHOT, "subscribe": SUBSCRIBE}.get(str(subscription).lower(), str(subscription))
    if sub not in (SNAPSHOT, SUBSCRIBE):
        raise ValueError(f"subscription: 0 / snapshot or 1 / subscribe, not {subscription!r} "
                         "(unsubscribe with market_data_unsubscribe)")
    if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= MAX_DEPTH:
        raise ValueError(f"depth: an int from 0 (= {MAX_DEPTH}) to {MAX_DEPTH}, not {depth!r}")
    symbols = [symbols] if isinstance(symbols, str) else list(symbols)
    if not symbols or not all(isinstance(s, str) and s.strip() and s == s.strip() for s in symbols):
        raise ValueError(f"symbols: one or more market symbols, not {symbols!r}")
    if len(set(symbols)) != len(symbols):
        raise ValueError(f"symbols: each once, not {symbols!r}")
    market_ids = dict(market_ids or {})
    strangers = sorted(set(market_ids) - set(symbols))
    if strangers:
        raise ValueError(f"market_ids: keyed by symbols of the request, not {strangers!r}")
    entry_types = [entry_types] if isinstance(entry_types, str) else list(entry_types)
    types = [_entry_type(t) for t in entry_types]
    if not types or len(set(types)) != len(types):
        raise ValueError(f"entry_types: one or more of bid / offer / trade, each once, not {entry_types!r}")
    md_req_id = _check_id(md_req_id or new_cl_ord_id(), "md_req_id")
    live = set(live)
    if md_req_id in live:
        raise ValueError(f"md_req_id {md_req_id!r} is a live subscription's: MDReqID must be unique among "
                         "the session's live subscriptions")
    if sub == SUBSCRIBE and len(live) >= MAX_SUBSCRIPTIONS:
        raise ValueError(f"{len(live)} live subscriptions: at most {MAX_SUBSCRIPTIONS} per session")
    body = [(262, md_req_id), (263, sub), (264, str(depth))]
    if sub == SUBSCRIBE:
        body.append((265, "1"))
    body += [(266, "Y"), (267, str(len(types)))] + [(269, t) for t in types]
    body.append((146, str(len(symbols))))
    for s in symbols:
        body += instrument(s, market_ids.get(s))
    return Request("V", tuple(body))


def market_data_unsubscribe(subscription: Request) -> Request:
    """MarketDataRequest with 263 = 2 for ``subscription`` (the V, 263 = 1, that made it).

    The gateway stops the subscription's X and answers nothing. The other fields repeat the
    subscription's: FIX 4.4 requires MarketDepth and both groups on every V.
    """
    if subscription.msg_type != "V" or subscription.get(263) != SUBSCRIBE:
        raise ValueError("market_data_unsubscribe takes the MarketDataRequest (263 = 1) of the subscription")
    return Request("V", tuple((t, UNSUBSCRIBE if t == 263 else v) for t, v in subscription.fields if t != 265))


def describe(request: Request, names: Optional[dict] = None) -> str:
    """``35=D 11=... 55=...`` with tag names when ``names`` (tag -> name) is given."""
    def one(tag, value):
        return f"{names.get(tag, tag)}={value}" if names else f"{tag}={value}"
    return " ".join([f"35={request.msg_type}"] + [one(t, v) for t, v in request.fields])


