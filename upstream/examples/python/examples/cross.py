#!/usr/bin/env python3
"""Two market makers trade with each other: one rests a post-only order, the other crosses it.

    python examples/cross.py --maker-config mm1.ini --taker-config mm2.ini \\
        --maker-side sell --qty 0.02 --price 101

Each config is one API key / SenderCompID (the exchange rejects trading with
yourself, spec 4.8). The maker's post-only order rests at --price; the taker
sends an IOC order for the same quantity at the same price, which fills
against it (and against anything better already on the book). The script
prints both sides' fills (LastQty, LastPx, Commission, maker/taker) and
cancels whatever is left.

Choose a price that crosses nothing else on the book for the maker (a sell
above the best bid), or the post-only order is rejected.
"""

from decimal import Decimal

from _common import FixSession, ended, fetch_market, load_config, m, parser, run, step


def fills_line(r) -> str:
    liquidity = {"1": "maker", "2": "taker"}.get(r[851], r[851] or "?")
    return (f"LastQty {r[32]} @ LastPx {r[31]} ({liquidity}), Commission {r[12]} {r[479]}; "
            f"CumQty {r[14]}, LeavesQty {r[151]}, AvgPx {r[6]}, OrdStatus {r[39]}")


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("--maker-config", required=True, help="INI of the resting side")
    p.add_argument("--taker-config", required=True, help="INI of the crossing side (another API key)")
    p.add_argument("--symbol", help="market (default: the maker config's [market] symbol)")
    p.add_argument("--maker-side", default="sell", choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--fok", action="store_true", help="send the taker order FOK instead of IOC")
    args = p.parse_args()
    maker_cfg, taker_cfg = load_config(args.maker_config), load_config(args.taker_config)
    if maker_cfg.sender_comp_id == taker_cfg.sender_comp_id:
        raise SystemExit("maker and taker must be different SenderCompIDs (different API keys)")
    symbol = (args.symbol or maker_cfg.symbol).lower()
    taker_side = "buy" if args.maker_side == "sell" else "sell"
    # [market] market_id of each config, when set for this symbol: sent as SecurityID (48), 22 = 8
    maker_mid, taker_mid = maker_cfg.market_id_for(symbol), taker_cfg.market_id_for(symbol)

    with FixSession(maker_cfg, name="maker", verbose=args.verbose) as maker, \
            FixSession(taker_cfg, name="taker", verbose=args.verbose) as taker:
        step(f"AssetList for {symbol}")
        fetch_market(maker, symbol, maker_mid)

        step(f"maker: post-only {args.maker_side} {args.qty} @ {args.price}")
        since = maker.mark()
        rest = maker.send(m.post_only(symbol, args.maker_side, args.qty, args.price, market_id=maker_mid))
        r = maker.wait_report(rest.cl_ord_id, ("0", "8"), since=since)
        if r[150] == "8":
            print(f"    maker order rejected: OrdRejReason {r[103]}, Text {r[58]!r}")
            return 1
        print(f"    resting: OrderID {r[37]}")

        kind = "FOK" if args.fok else "IOC"
        step(f"taker: {kind} {taker_side} {args.qty} @ {args.price}")
        build = m.fok if args.fok else m.ioc
        t_since, m_since = taker.mark(), maker.mark()
        take = taker.send(build(symbol, taker_side, args.qty, args.price, market_id=taker_mid))
        final = taker.wait(lambda x: x.msg_type == "8" and x[11] == take.cl_ord_id and ended(x),
                           timeout=30, since=t_since, what="taker order to finish")
        for f in taker.collect(lambda x: x.msg_type == "8" and x[11] == take.cl_ord_id and x[150] == "F", t_since):
            print(f"    taker fill: {fills_line(f)}")
        why = f", Text {final[58]}" if final[58] else ""
        print(f"    taker order over: OrdStatus {final[39]}, CumQty {final[14]}{why}")

        step("maker: its side of the trade")
        if Decimal(final[14] or "0") > 0:
            maker.wait(lambda x: x.msg_type == "8" and x[37] == r[37] and x[150] == "F", timeout=30,
                       since=m_since, what="maker fill")
        for f in maker.collect(lambda x: x.msg_type == "8" and x[37] == r[37] and x[150] == "F", m_since):
            print(f"    maker fill: {fills_line(f)}")

        last = maker.collect(lambda x: x.msg_type == "8" and x[37] == r[37], m_since)
        if not last or not ended(last[-1]):
            step("maker: cancel what is left")
            since = maker.mark()
            cxl = maker.send(m.cancel(rest.cl_ord_id, symbol, args.maker_side, market_id=maker_mid))
            a = maker.wait_report(cxl.cl_ord_id, "4", since=since)
            print(f"    {'cancelled' if a.msg_type == '8' else 'cancel refused: ' + str(a[58])}")

        step("Logout")
    return 0


if __name__ == "__main__":
    run(main)
