"""A local copy of one market's order book, kept from market data (spec 4.9, 5.14, 5.15).

:class:`Book` applies what the gateway sends for one market. A market is identified by its market
id, SecurityID (48) on every W and every X entry (spec 4.1); its Symbol (55) is a readable label.
A book made with a ``market_id`` takes only that market's W and X entries; one made with a symbol
alone takes its first W's market id and from then on matches by it (by Symbol while it has none).

- a MarketDataSnapshotFullRefresh (W) replaces the book. The gateway sends one per symbol when
  the subscription starts, and again whenever it reloads the market's book (a gap in its own
  feed): the client throws its copy away and takes the W's. A W with no bid or offer entries
  means the book is empty or not available at the moment; a full W follows when it is back.
- a MarketDataIncrementalRefresh (X) changes it, entry by entry: New (279 = 0) and Change (1)
  set a price level's size, Delete (2) removes the level. Levels are keyed by side and price.
  The book is kept to the subscription's depth (the gateway sends a Delete when a level leaves
  the top N; trimming here keeps the copy right if it did not).

``book_seq`` is the BookSeq (21032) of the last snapshot or change applied: the match engine's
book sequence number, per market. Changes come in BookSeq order; a change whose BookSeq is not
after the book's raises :class:`BookError`.

Trade entries (269 = 2) come back from :meth:`Book.apply` as :class:`Trade`\\ s.

Plain Python; prices and sizes are ``Decimal``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from .report import Message
from .report import md_entries as entries  # noqa: F401  (the entries of a W or X; re-exported)

BID, OFFER, TRADE = "0", "1", "2"
NEW, CHANGE, DELETE = "0", "1", "2"
MAX_DEPTH = 500


@dataclass(frozen=True)
class Trade:
    """One trade from a W (the last trade before the snapshot) or an X (a new trade)."""

    symbol: str
    price: Decimal
    size: Decimal
    aggressor_side: Optional[str]     # AggressorSide (21001): "1" buyer, "2" seller
    trade_id: Optional[str]           # TradeID (21031), unique within the market
    time: Optional[str] = None        # MDEntryDate (272) and MDEntryTime (273), UTC
    tick_direction: Optional[str] = None
    in_snapshot: bool = False         # from a W: the last trade, not a new one
    market_id: Optional[str] = None   # SecurityID (48): the market id

    @property
    def aggressor(self) -> str:
        return {"1": "buyer", "2": "seller"}.get(self.aggressor_side or "", "?")


class BookError(ValueError):
    """Market data that does not fit the local book (e.g. a change older than the book)."""


class Book:
    """One market's aggregated order book, to ``depth`` levels a side (0: 500)."""

    def __init__(self, symbol: str, depth: int = 0, market_id: Optional[str] = None):
        self.symbol = symbol
        self.market_id = market_id.lower() if market_id else None   # SecurityID (48)
        self.depth = depth or MAX_DEPTH
        self.bids: dict = {}      # price -> size
        self.offers: dict = {}
        self.book_seq: Optional[int] = None
        self.snapshots = 0        # W applied
        self.changes = 0          # X applied (those with an entry for this symbol)
        self.last_trade: Optional[Trade] = None

    # ------------------------------------------------------------ applying
    def mine(self, fields) -> bool:
        """Whether a W or an X entry (``fields``: tag -> value) is this book's market: by SecurityID
        (48) when both have one, else by Symbol (55)."""
        security_id = fields.get(48)
        if self.market_id and security_id:
            return security_id.lower() == self.market_id
        return fields.get(55) == self.symbol

    def apply(self, msg: Message) -> list:
        """Apply a W or X; the trades in it for this market. Other messages and markets: ignored."""
        if msg.msg_type == "W":
            return self.apply_snapshot(msg) if self.mine(msg) else []
        if msg.msg_type == "X":
            return self.apply_incremental(entries(msg))
        return []

    def apply_snapshot(self, msg: Message) -> list:
        """Replace the book with the W's levels; take its market id when the book has none."""
        if not self.market_id and msg[48]:
            self.market_id = msg[48].lower()
        bids, offers, trades = {}, {}, []
        for e in entries(msg):
            kind = e.get(269)
            if kind in (BID, OFFER):
                (bids if kind == BID else offers)[Decimal(e[270])] = Decimal(e[271])
            elif kind == TRADE:
                trades.append(self._trade(e, in_snapshot=True))
        self.bids, self.offers = bids, offers
        self._trim()
        seq = msg[21032]
        self.book_seq = int(seq) if seq else None
        self.snapshots += 1
        if trades:
            self.last_trade = trades[-1]
        return trades

    def apply_incremental(self, items: list) -> list:
        """Apply an X's entries for this market (``entries(msg)``); Deletes come first in an X."""
        mine = [e for e in items if self.mine(e)]
        if not mine:
            return []
        levels = [e for e in mine if e.get(269) in (BID, OFFER)]
        seqs = {int(e[21032]) for e in levels if e.get(21032)}
        seq = max(seqs) if seqs else None
        if levels and not self.snapshots:
            raise BookError(f"{self.symbol}: a book change before the first snapshot (W)")
        if seq is not None and self.book_seq is not None and seq <= self.book_seq:
            raise BookError(f"{self.symbol}: a change with BookSeq {seq}, not after the book's {self.book_seq}")
        trades = []
        for e in mine:
            kind, action = e.get(269), e.get(279)
            if kind == TRADE:
                trades.append(self._trade(e))
                continue
            if kind not in (BID, OFFER):
                continue
            side = self.bids if kind == BID else self.offers
            price = Decimal(e[270])
            if action == DELETE:
                side.pop(price, None)
            elif action in (NEW, CHANGE):
                if not e.get(271):
                    raise BookError(f"{self.symbol}: a New / Change at {price} without MDEntrySize (271)")
                side[price] = Decimal(e[271])
            else:
                raise BookError(f"{self.symbol}: MDUpdateAction (279) {action!r}")
        self._trim()
        if seq is not None:
            self.book_seq = seq
        self.changes += 1
        if trades:
            self.last_trade = trades[-1]
        return trades

    def _trade(self, e: dict, in_snapshot: bool = False) -> Trade:
        when = " ".join(x for x in (e.get(272), e.get(273)) if x) or None
        return Trade(self.symbol, Decimal(e[270]), Decimal(e[271]), e.get(21001), e.get(21031), when,
                     e.get(274), in_snapshot, self.market_id)

    def _trim(self) -> None:
        if len(self.bids) > self.depth:
            self.bids = dict(self.levels(BID, self.depth))
        if len(self.offers) > self.depth:
            self.offers = dict(self.levels(OFFER, self.depth))

    # ------------------------------------------------------------ reading
    def levels(self, side: str, n: Optional[int] = None) -> list:
        """``[(price, size), ...]`` best first: bids from the highest price, offers from the lowest."""
        book = self.bids if side == BID else self.offers
        ordered = sorted(book.items(), reverse=(side == BID))
        return ordered[:n] if n is not None else ordered

    @property
    def best_bid(self) -> Optional[tuple]:
        top = self.levels(BID, 1)
        return top[0] if top else None

    @property
    def best_offer(self) -> Optional[tuple]:
        top = self.levels(OFFER, 1)
        return top[0] if top else None

    @property
    def empty(self) -> bool:
        return not self.bids and not self.offers

    def lines(self, n: int = 5) -> list:
        """The top ``n`` levels as text, bids left and offers right, best first."""
        bids, offers = self.levels(BID, n), self.levels(OFFER, n)
        out = [f"{'bid size':>14} {'bid':>14} | {'offer':<14} {'offer size':<14}".rstrip()]
        for i in range(max(len(bids), len(offers))):
            b = bids[i] if i < len(bids) else None
            o = offers[i] if i < len(offers) else None
            left = f"{format(b[1], 'f'):>14} {format(b[0], 'f'):>14}" if b else " " * 29
            right = f"{format(o[0], 'f'):<14} {format(o[1], 'f')}" if o else ""
            out.append(f"{left} | {right}".rstrip())
        return out
