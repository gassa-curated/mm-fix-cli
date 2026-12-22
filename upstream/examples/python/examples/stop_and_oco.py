#!/usr/bin/env python3
"""Stop orders, OCO and TP/SL, placed away from the market so nothing triggers, then cancelled.

    python examples/stop_and_oco.py --config config.ini --qty 0.02 --ref-price 100

--ref-price is a price near the market (e.g. the last trade); the orders are
placed --offset percent (default 10) away from it, on the market's tick:

1. stop-limit sell, trigger below the market (40=4, 99, 1109 inferred D):
   placed, its StopPx replaced, cancelled;
2. market-if-touched buy, trigger below the market (40=J, 1109 inferred D): placed, cancelled;
3. OCO sell (NewOrderList, 1385=1): take-profit stop-limit above, stop-loss
   stop-market below; then the pair cancelled through its ListID;
4. limit buy below the market with TP/SL templates (21020-21027): placed, cancelled.
   Children would be placed by the exchange only when it fills.

Stop orders lock funds from the moment they are accepted (spec 4.11): the sells
lock --qty of the base token, the buys quote.

With [market] market_id set (and --symbol left as [market] symbol), every request (each OCO leg
too) also sends SecurityID (48) and SecurityIDSource (22) = 8 (spec 4.1).
"""

from decimal import Decimal

from _common import FixSession, fetch_market, load_config, m, parser, run, step


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("--symbol", help="market (default: [market] symbol)")
    p.add_argument("--qty", required=True, help="base quantity for every order")
    p.add_argument("--ref-price", required=True, help="a price near the market, e.g. the last trade")
    p.add_argument("--offset", default="10", help="percent away from --ref-price (default 10)")
    args = p.parse_args()
    cfg = load_config(args.config)
    symbol = (args.symbol or cfg.symbol).lower()
    mid = cfg.market_id_for(symbol)  # [market] market_id: also sent as SecurityID (48), 22 = 8
    ref = Decimal(args.ref_price)
    off = Decimal(args.offset) / 100
    live = {}  # ClOrdID (or ListID) -> side, cancelled at the end if still live

    with FixSession(cfg, verbose=args.verbose) as s:
        step(f"AssetList for {symbol}")
        mk = fetch_market(s, symbol, mid)
        below = mk.price(ref * (1 - off))
        far_below = mk.price(ref * (1 - 2 * off))
        above = mk.price(ref * (1 + off), up=True)

        def place(req, what):
            since = s.mark()
            s.send(req)
            r = s.wait_report(req.cl_ord_id, ("0", "8"), since=since)
            if r[150] == "8":
                raise SystemExit(f"{what} rejected: OrdRejReason {r[103]}, Text {r[58]!r}")
            live[req.cl_ord_id] = req.get(54)
            stop = (f", WorkingIndicator {r[636]} (N = not triggered), TriggerPriceDirection {r[1109]}"
                    if r[99] else "")
            print(f"    {what} accepted: OrderID {r[37]}{stop}")
            return r

        def cancel(orig, side, what):
            since = s.mark()
            req = s.send(m.cancel(orig, symbol, side, market_id=mid))
            a = s.wait_report(req.cl_ord_id, "4", since=since)
            if a.msg_type == "9":
                print(f"    {what}: cancel refused: CxlRejReason {a[102]}, Text {a[58]!r}")
            else:
                live.pop(orig, None)
                print(f"    {what}: cancelled (CloseReason {a[21017]})")

        try:
            step(f"1. stop-limit sell {args.qty}: trigger {below}, limit {mk.price(ref * (1 - off) * Decimal('0.99'))}")
            stop = m.stop_limit(symbol, "sell", args.qty, stop_px=below,
                                price=mk.price(ref * (1 - off) * Decimal("0.99")), market_id=mid)
            place(stop, "stop-limit")
            step(f"   replace its StopPx {below} -> {far_below}")
            since = s.mark()
            repl = s.send(m.replace(stop.cl_ord_id, symbol, "sell", args.qty, m.STOP_LIMIT, stop_px=far_below,
                                    market_id=mid))
            a = s.wait_report(repl.cl_ord_id, ("5",), since=since)
            if a.msg_type == "9":
                print(f"    replace refused: CxlRejReason {a[102]}, Text {a[58]!r}")
            else:
                print(f"    replaced: StopPx {a[99]}")
                live[repl.cl_ord_id] = live.pop(stop.cl_ord_id)
            cancel(repl.cl_ord_id if repl.cl_ord_id in live else stop.cl_ord_id, "sell", "stop-limit")

            step(f"2. market-if-touched buy {args.qty}: trigger {below}")
            mit = m.market_if_touched(symbol, "buy", args.qty, stop_px=below, market_id=mid)
            place(mit, "MIT")
            cancel(mit.cl_ord_id, "buy", "MIT")

            step(f"3. OCO sell {args.qty}: take-profit stop-limit at {above}, stop-loss stop-market at {below}")
            pair = m.oco(symbol, "sell", args.qty, take_profit=m.Leg(stop_px=above, price=above),
                         stop_loss=m.Leg(stop_px=below), market_id=mid)
            list_id = pair.get(66)
            since = s.mark()
            s.send(pair)
            status = s.wait(lambda x: x.msg_type == "N" and x[66] == list_id, since=since, what="ListStatus")
            if status[431] == "7":
                print(f"    OCO rejected: ListStatusText {status[444]!r}")
            else:
                legs = pair.all(11)
                for leg in legs:
                    r = s.wait_report(leg, ("0", "8"), since=since)
                    print(f"    leg {leg}: OrderID {r[37]}, StopPx {r[99]}, 1109 {r[1109]}, "
                          f"SiblingOrderID {r[21015]}, GroupID {r[21016]}")
                live[list_id] = "sell"
                step("   cancel the pair through its ListID (OrderCancelRequest, OrigClOrdID = ListID)")
                since = s.mark()
                req = s.send(m.cancel(list_id, symbol, "sell", market_id=mid))
                done = s.wait(lambda x: x.msg_type == "N" and x[66] == list_id and x[429] == "5", since=since,
                              what="ListStatus all done")
                cancelled = s.collect(lambda x: x.msg_type == "8" and x[11] in legs + [req.cl_ord_id]
                                      and x[150] == "4", since)
                live.pop(list_id, None)
                print(f"    {len(cancelled)} leg(s) cancelled; ListOrderStatus {done[431]} (6 = all done)")

            step(f"4. limit buy {args.qty} @ {below} with TP (stop-market at {above}) "
                 f"and SL (stop-limit at {far_below})")
            parent = m.limit(symbol, "buy", args.qty, below,
                             tp=m.Template(trigger_px=above),
                             sl=m.Template(trigger_px=far_below, price=mk.price(ref * (1 - 2 * off) * Decimal("0.99"))),
                             market_id=mid)
            place(parent, "limit with TP/SL")
            cancel(parent.cl_ord_id, "buy", "limit with TP/SL")
        finally:
            for cl, side in list(live.items()):
                if s.logged_on:
                    print(f"    cleanup: cancelling {cl}")
                    try:
                        cancel(cl, side, "cleanup")
                    except TimeoutError as e:
                        print(f"    cleanup: {e}")

        step("Logout")
    return 0


if __name__ == "__main__":
    run(main)
