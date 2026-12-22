"""Shared bits of the example scripts: command line, the package path, step headers, exit codes."""

from __future__ import annotations

import argparse
import sys
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from curated_fix import config as config_mod  # noqa: E402
from curated_fix import messages as m  # noqa: E402
from curated_fix.report import market_label  # noqa: E402
from curated_fix.session import FixSession, LogonError, NotLoggedOn  # noqa: E402

__all__ = ["ROOT", "FixSession", "LogonError", "Market", "m", "load_config", "parser", "run", "step",
           "fetch_market", "fetch_markets", "market_label", "ended"]

TERMINAL = {"2", "4", "8", "C"}  # OrdStatus: filled, cancelled, rejected, expired


def parser(description: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--config", default=str(ROOT / "config.ini"), help="INI file (default: config.ini)")
    p.add_argument("--verbose", action="store_true", help="also print Heartbeats")
    return p


def load_config(path: str):
    return config_mod.load(path)


def step(title: str) -> None:
    print(f"\n=== {title}", flush=True)


def ended(report) -> bool:
    """Whether an ExecutionReport says the order is over (filled, cancelled, rejected, expired)."""
    return report.msg_type == "8" and report[39] in TERMINAL


class Market:
    """A market from the AssetList (spec 5.11): its market id (SecurityID 48, what identifies it), its
    Symbol (a readable label) and MarketType, and its terms: tick, lot, minimum notional, fees."""

    def __init__(self, entry: dict):
        self.symbol = entry.get(55)
        self.market_type = entry.get(21009) or "0"
        self.market_id = entry.get(48)
        self.tick = Decimal(entry.get(21002) or "0")
        self.lot = Decimal(entry.get(561) or "0")
        self.min_notional = Decimal(entry.get(21003) or "0")
        self.paused = entry.get(21006) == "Y"
        self.quote = entry.get(15)
        self.maker_fee_bps = entry.get(21004)
        self.taker_fee_bps = entry.get(21005)

    def price(self, value: Decimal, up: bool = False) -> str:
        """``value`` on the tick (rounded down, or up)."""
        if not self.tick:
            return format(value, "f")
        steps = (value / self.tick).to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN)
        return format((steps * self.tick).quantize(self.tick), "f")

    def __str__(self) -> str:
        return (f"{market_label(self.symbol, self.market_id)}: tick {self.tick}, lot {self.lot}, "
                f"min notional {self.min_notional} {self.quote}{', PAUSED' if self.paused else ''}")


def fetch_markets(session: FixSession, symbol: Optional[str] = None, market_id: Optional[str] = None) -> list:
    """AssetListRequest for every market, or one (by ``symbol`` and / or ``market_id``); the markets.
    Empty when the gateway finds none (SecurityRequestResult 560 = 2)."""
    req = m.asset_list(symbol, market_id=market_id)
    answer = session.request(req, lambda x: x.msg_type == "y" and x[320] == req.get(320), what="AssetList")
    if answer[560] not in ("0", "2"):
        raise SystemExit(f"AssetList refused: SecurityRequestResult {session.names.value(560, answer[560] or '')}")
    return [Market(e) for e in answer.groups(146, 55, session.names.group_fields.get(146))]


def fetch_market(session: FixSession, symbol: str, market_id: Optional[str] = None) -> Market:
    """AssetListRequest for one market (by symbol; with ``market_id`` also by SecurityID 48): its terms."""
    found = fetch_markets(session, symbol, market_id)
    if not found:
        why = f" with market id {market_id}" if market_id else ""
        raise SystemExit(f"market {symbol!r}{why} not found (SecurityRequestResult 2)")
    market = found[0]
    print(f"    market {market}", flush=True)
    return market


def run(main) -> None:
    """Run ``main()`` with readable errors and exit codes: 0 ok, 1 failed check / timeout, 2 Logon refused."""
    try:
        code = main()
    except LogonError as e:
        print(f"\nLOGON REFUSED: {e}", file=sys.stderr, flush=True)
        sys.exit(2)
    except (TimeoutError, NotLoggedOn) as e:
        print(f"\nFAILED: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr, flush=True)
        sys.exit(130)
    sys.exit(code or 0)
