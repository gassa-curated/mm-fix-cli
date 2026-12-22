#!/usr/bin/env python3
"""List the markets: Symbol, MarketType, market id (SecurityID 48) and terms, from the AssetList.

    python examples/list_markets.py --config config.ini [btc_usdt] [--market-id 0x...]

Logs on to the drop copy (DC) session of config.ini's SenderCompID (read only, any key; it can run
next to an order entry session), sends an AssetListRequest (35=x; FIX's SecurityListRequest) for
every market (559 = 4), or for one by Symbol and / or --market-id (559 = 0), prints one line per
market and logs out.

A market is identified by its market id, the chain's pair id (0x and 64 hex digits): SecurityID
(48) with SecurityIDSource (22) = 8 on every message that names a market (spec 4.1). Symbol (55) is
a readable label, unique within the exchange's market list per MarketType (21009). Copy a market's
id to [market] market_id to have the examples send it with their requests.
"""

import sys

from _common import fetch_markets, load_config, m, parser, run, step

from curated_fix.config import DROP_COPY
from curated_fix.session import FixSession


def main() -> int:
    p = parser(__doc__.splitlines()[0])
    p.add_argument("symbol", nargs="?", help="one market by Symbol, e.g. btc_usdt (default: every market)")
    p.add_argument("--market-id", help="one market by its market id (SecurityID 48)")
    args = p.parse_args()
    cfg = load_config(args.config).with_kind(DROP_COPY)
    symbol = args.symbol.lower() if args.symbol else None
    try:  # before logging on
        m.asset_list(symbol, market_id=args.market_id)
    except ValueError as e:
        print(f"bad request: {e}", file=sys.stderr)
        return 1

    with FixSession(cfg, cancel_on_disconnect=False, verbose=args.verbose) as s:
        which = " ".join(x for x in (symbol, args.market_id) if x) or "every market"
        step(f"AssetList: {which}")
        markets = fetch_markets(s, symbol, args.market_id)
        if not markets:
            print(f"    no market found (SecurityRequestResult 2): {which}", flush=True)
        print(f"    {'symbol':<12} {'type':>4}  {'market id (SecurityID 48)':<66}  tick, lot, min notional, fees")
        for mk in markets:
            fees = f"maker {mk.maker_fee_bps} / taker {mk.taker_fee_bps} bps"
            print(f"    {mk.symbol or '?':<12} {mk.market_type:>4}  {mk.market_id or '(none)':<66}  "
                  f"tick {mk.tick}, lot {mk.lot}, min notional {mk.min_notional} {mk.quote}, {fees}"
                  f"{', PAUSED' if mk.paused else ''}", flush=True)
        step("Logout")
    return 0 if markets else 1


if __name__ == "__main__":
    run(main)
