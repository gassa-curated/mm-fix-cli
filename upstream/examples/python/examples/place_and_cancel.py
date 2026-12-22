#!/usr/bin/env python3
"""Log on, rest a limit order, query it, replace it, cancel it, log out.

    python examples/place_and_cancel.py --config config.ini --side buy --qty 0.02 --price 90

Pick a price that does not cross the book (below the best ask for a buy),
so the order rests. The replace moves it by one tick away from the market and
adds one lot, unless --new-price / --new-qty are given.

With [market] market_id set (and --symbol left as [market] symbol), every request also names the
market by its market id: SecurityID (48) and SecurityIDSource (22) = 8 (spec 4.1).
"""

from decimal import Decimal

from _common import FixSession, ended, fetch_market, load_config, m, parser, run, step


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("--symbol", help="market, e.g. btc_usdt (default: [market] symbol)")
    p.add_argument("--side", default="buy", choices=["buy", "sell"])
    p.add_argument("--qty", required=True, help="base quantity, a multiple of the lot")
    p.add_argument("--price", required=True, help="limit price, on the tick")
    p.add_argument("--new-price", help="price for the replace (default: one tick further from the market)")
    p.add_argument("--new-qty", help="quantity for the replace (default: qty + one lot)")
    p.add_argument("--post-only", action="store_true", help="send the order post-only (ExecInst 6)")
    args = p.parse_args()
    cfg = load_config(args.config)
    symbol = (args.symbol or cfg.symbol).lower()
    mid = cfg.market_id_for(symbol)  # [market] market_id: also sent as SecurityID (48), 22 = 8

    with FixSession(cfg, verbose=args.verbose) as s:
        step(f"AssetList for {symbol}")
        market = fetch_market(s, symbol, mid)

        step(f"NewOrderSingle: limit {args.side} {args.qty} {symbol} @ {args.price}")
        since = s.mark()
        order = s.send(m.limit(symbol, args.side, args.qty, args.price, post_only=args.post_only,
                                       market_id=mid))
        report = s.wait_report(order.cl_ord_id, ("0", "8", "F", "4"), since=since)
        if report[150] == "8":
            print(f"    rejected: OrdRejReason {report[103]}, Text {report[58]!r}")
            return 1
        order_id = report[37]
        print(f"    accepted: OrderID {order_id}, OrdStatus {report[39]}")
        if ended(report):
            print("    the order is already over (it crossed?); nothing to replace or cancel")
            return 0

        step("OrderStatusRequest")
        since = s.mark()
        s.send(m.order_status(order.cl_ord_id, symbol, args.side))
        status = s.wait_report(order.cl_ord_id, "I", since=since)
        print(f"    OrdStatus {status[39]}, LeavesQty {status[151]}, CumQty {status[14]}, Price {status[44]}")

        step("OrderCancelReplaceRequest")
        tick = market.tick or Decimal("0")
        away = -tick if args.side == "buy" else tick
        new_price = args.new_price or format(Decimal(args.price) + away, "f")
        new_qty = args.new_qty or format(Decimal(args.qty) + market.lot, "f")
        since = s.mark()
        repl = s.send(m.replace(order.cl_ord_id, symbol, args.side, new_qty, price=new_price, market_id=mid))
        answer = s.wait_report(repl.cl_ord_id, ("5", "8", "4"), since=since)
        current = order.cl_ord_id
        if answer.msg_type == "9":
            print(f"    replace refused: CxlRejReason {answer[102]}, Text {answer[58]!r}; the order keeps its terms")
        else:
            current = repl.cl_ord_id
            print(f"    replaced: Price {answer[44]}, OrderQty {answer[38]}, same OrderID: {answer[37] == order_id}")

        step("OrderCancelRequest")
        since = s.mark()
        cxl = s.send(m.cancel(current, symbol, args.side, market_id=mid))
        answer = s.wait_report(cxl.cl_ord_id, ("4",), since=since)
        if answer.msg_type == "9":
            print(f"    cancel refused: CxlRejReason {answer[102]}, Text {answer[58]!r}")
            return 1
        print(f"    cancelled: OrdStatus {answer[39]}, CloseReason {answer[21017]}")

        step("OrderMassStatusRequest: live orders now")
        req = m.mass_status(symbol=symbol, market_id=mid)
        since = s.mark()
        s.send(req)
        s.wait(lambda x: x.msg_type == "8" and x[584] == req.get(584) and x[912] == "Y", since=since,
               what="last mass-status report")
        live = [x for x in s.collect(lambda x: x.msg_type == "8" and x[584] == req.get(584), since)
                if x[37] != "NONE"]
        print(f"    {len(live)} live order(s) on {symbol}")

        step("Logout")
    return 0


if __name__ == "__main__":
    run(main)
