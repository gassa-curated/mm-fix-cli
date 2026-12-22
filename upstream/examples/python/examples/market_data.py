#!/usr/bin/env python3
"""Subscribe to market data; print each book's top levels after every change, and every trade.

    python examples/market_data.py --config config.ini [btc_usdt ...] [--depth 10] [--top 5]
                                   [--types bid,offer,trade] [--seconds 60] [--snapshot]

Logs on to the market data (MD) session: the same SenderCompID, key, host and port as config.ini,
TargetCompID CURATED, the Logon's TargetSubID (57) = MD (spec 3.1), with its own sequence numbers
and store subdirectory, so it can run next to an order entry session. Sends a MarketDataRequest (263 = 1) for the symbols (default: [market]
symbol); the gateway answers with a snapshot (W) per symbol, then an incremental refresh (X) for
every change of the subscribed levels and every trade. The script keeps a local book per market,
keyed by its market id (SecurityID 48, on every W and X entry; spec 4.1) (curated_fix.book.Book),
and prints its top --top levels after each W and X, and each trade (price, size, aggressor,
TradeID). With [market] market_id set, the entry of [market] symbol also sends SecurityID (48) =
it and SecurityIDSource (22) = 8; the gateway refuses the request if it is not that symbol's market.

A W that comes later for the same subscription replaces the book: the gateway reloaded the
market's book (a gap in its own feed). A W with no bids or offers: the book is empty or not
available; a full W follows when it is back.

Subscriptions end with the session (spec 4.9): after a reconnect the script subscribes again.
On Ctrl-C or after --seconds it unsubscribes (263 = 2, no answer) and logs out.
--snapshot sends 263 = 0 instead: one W per symbol, printed, then Logout.
"""

import sys
import time

from _common import FixSession, load_config, m, market_label, parser, run, step

from curated_fix.book import BID, OFFER, Book, BookError, entries
from curated_fix.config import MARKET_DATA

HINTS_380 = {
    "3": "V is taken only on an MD session: its Logon has TargetSubID (57) = MD; this session is another kind",
    "4": "the gateway's market data is not ready yet; try again in a moment",
}


def market_key(fields) -> str:
    """What identifies a W's or an X entry's market: its market id, SecurityID (48); the Symbol (55)
    only if a gateway before spec rev 0.17 sent no 48."""
    return (fields.get(48) or "").lower() or fields.get(55)


def trade_line(t) -> str:
    what = "last trade" if t.in_snapshot else "trade"
    return (f"    {market_label(t.symbol, t.market_id)} {what}: {format(t.size, 'f')} @ {format(t.price, 'f')}, "
            f"aggressor {t.aggressor}, TradeID {t.trade_id}")


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("symbols", nargs="*", help="markets, e.g. btc_usdt eth_usdt (default: [market] symbol)")
    p.add_argument("--depth", type=int, default=10, help="MarketDepth: 0 = 500 levels, 1 = best bid / offer, "
                                                         "N = top N (default 10)")
    p.add_argument("--top", type=int, default=5, help="levels to print per side (default 5)")
    p.add_argument("--types", default="bid,offer,trade", help="entry types, comma-separated (default: all three)")
    p.add_argument("--seconds", type=float, default=0, help="unsubscribe and log out after N seconds "
                                                            "(default: at Ctrl-C)")
    p.add_argument("--snapshot", action="store_true", help="one snapshot per symbol (263 = 0), then Logout")
    args = p.parse_args()
    cfg = load_config(args.config).with_kind(MARKET_DATA)
    symbols = [s.lower() for s in args.symbols] or [cfg.symbol]
    # [market] market_id, when set: sent as SecurityID (48), 22 = 8, in [market] symbol's entry
    market_ids = {s: cfg.market_id_for(s) for s in symbols if cfg.market_id_for(s)}
    types = [t.strip() for t in args.types.split(",") if t.strip()]
    subscription = m.SNAPSHOT if args.snapshot else m.SUBSCRIBE
    try:  # the builder's checks, before logging on
        m.market_data_request(symbols, args.depth, types, subscription, market_ids=market_ids)
    except ValueError as e:
        print(f"bad request: {e}", file=sys.stderr)
        return 1
    show_book = bool({m.MD_ENTRY_TYPES.get(t.lower(), t) for t in types} & {m.BID, m.OFFER})

    current = {"request": None}   # the live subscription's (or the snapshot's) MarketDataRequest
    books: dict = {}              # (MDReqID, market id) -> Book; the market id is on every W and X entry
    snapshotted: set = set()      # (MDReqID, symbol) of each W received

    def request(s: FixSession) -> None:
        req = m.market_data_request(symbols, args.depth, types, subscription, market_ids=market_ids)
        current["request"] = req
        s.send(req)

    session = FixSession(cfg, cancel_on_disconnect=False, verbose=args.verbose)
    if not args.snapshot:
        session.on_logon(request)  # after every Logon: a subscription ends with its session

    def show(book: Book, what: str) -> None:
        seq = f", BookSeq {book.book_seq}" if book.book_seq is not None else ""
        print(f"    {market_label(book.symbol, book.market_id)} {what}{seq}", flush=True)
        if not show_book:
            return
        if book.empty:
            print("      no bids or offers: the book is empty or not available (a full W follows when it is back)")
            return
        for line in book.lines(args.top):
            print("      " + line, flush=True)

    def handle(msg) -> int:
        """None to go on; an exit code to stop."""
        req = current["request"]
        req_id = req.get(262) if req else None
        if msg.msg_type == "W" and msg[262] == req_id:
            key = (req_id, market_key(msg))
            fresh = key not in books
            book = books.setdefault(key, Book(msg[55], args.depth, msg[48]))
            snapshotted.add((req_id, msg[55]))
            before = book.last_trade
            trades = book.apply(msg)
            show(book, "snapshot (W)" if fresh else "snapshot (W) again: the book is replaced")
            for t in trades:
                if before is None or t.trade_id != before.trade_id:  # a W repeats the last trade
                    print(trade_line(t), flush=True)
        elif msg.msg_type == "X" and msg[262] == req_id:
            items = entries(msg)
            for market in dict.fromkeys(market_key(e) for e in items):
                book = books.get((req_id, market))
                if book is None:
                    print(f"    !! {market}: a change (X) before its snapshot (W)", flush=True)
                    continue
                try:
                    trades = book.apply_incremental(items)
                except BookError as e:
                    print(f"    !! {e}", flush=True)
                    continue
                for t in trades:
                    print(trade_line(t), flush=True)
                if any(market_key(e) == market and e.get(269) in (BID, OFFER) for e in items):
                    show(book, "change (X)")
        elif msg.msg_type == "Y" and msg[262] == req_id:
            print(f"    request refused: MDReqRejReason {session.names.value(281, msg[281] or '')}, "
                  f"Text {msg[58]!r}", flush=True)
            current["request"] = None
            return 1
        elif msg.msg_type == "j" and msg[372] == "V":
            hint = HINTS_380.get(msg[380] or "", "")
            print(f"    request refused: BusinessRejectReason {session.names.value(380, msg[380] or '')}, "
                  f"Text {msg[58]!r}{'; ' + hint if hint else ''}", flush=True)
            current["request"] = None
            return 1
        return None

    with session as s:
        kind = "snapshot (263 = 0)" if args.snapshot else "subscribe (263 = 1)"
        step(f"MarketDataRequest: {kind} {', '.join(symbols)}, depth {args.depth}, types {','.join(types)}")
        if args.snapshot:
            request(s)
        started = time.monotonic()
        pos, code = 0, 0
        try:
            while True:
                batch, pos = s.receive(pos, 0.5)
                for msg in batch:
                    result = handle(msg)
                    if result is not None:
                        code = result
                        break
                else:
                    elapsed = time.monotonic() - started
                    if args.snapshot:
                        req_id = current["request"].get(262)
                        if all((req_id, sym) in snapshotted for sym in symbols):
                            break
                        if elapsed > 15:
                            missing = [sym for sym in symbols if (req_id, sym) not in snapshotted]
                            raise TimeoutError(f"no snapshot (W) for {', '.join(missing)} within 15s")
                    elif args.seconds and elapsed >= args.seconds:
                        break
                    continue
                break
        except KeyboardInterrupt:
            pass
        req = current["request"]
        if req is not None and req.get(263) == m.SUBSCRIBE and s.logged_on:
            step("MarketDataRequest: unsubscribe (263 = 2)")
            s.send(m.market_data_unsubscribe(req))
        step("Logout")
    return code


if __name__ == "__main__":
    run(main)
