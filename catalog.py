"""Observed app membership and authoritative FIX instrument resolution."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from fix_runtime import Halt, ZERO, dec

HERE = Path(__file__).resolve().parent
META_FIELDS = {561: "lot", 21002: "tick", 21003: "min_notional", 21004: "maker_fee_bps",
               21005: "taker_fee_bps", 21006: "paused", 21007: "base_token", 21008: "quote_token"}


def load_catalog(apps=None, path=None):
    data = json.loads(Path(path or HERE / "markets.catalog.json").read_text())
    selected = set(apps or [])
    unknown = selected - {a["name"] for a in data["apps"]}
    if unknown:
        raise Halt("unknown app names: " + ", ".join(sorted(unknown)))
    rows = [m for m in data["markets"] if not selected or selected.intersection(m["apps"])]
    if not rows or len({m["symbol"] for m in rows}) != len(rows):
        raise Halt("empty/duplicate catalog")
    return rows


@dataclass(frozen=True)
class Market:
    market_id: str
    symbol: str
    base_symbol: str
    quote_symbol: str
    base_token: str
    quote_token: str
    currency: str
    tick: object
    lot: object
    min_notional: object
    maker_fee_bps: object
    taker_fee_bps: object
    paused: bool
    apps: tuple

    @property
    def reserve_fee_bps(self):
        return max(ZERO, self.maker_fee_bps, self.taker_fee_bps)

    def instrument(self):
        return [(55, self.symbol), (21009, "0"), (48, self.market_id), (22, "8")]


class MetadataCollector:
    """Wait for all SecurityList fragments, not just the first response."""
    def __init__(self, request_id):
        self.request_id = request_id
        self.rows = []
        self.total = None
        self.done = False

    def accept(self, msg):
        if self.done or msg.require(35) != "y" or msg.require(320) != self.request_id:
            raise Halt("unexpected SecurityList response")
        if msg.require(560) != "0":
            raise Halt("SecurityList query failed: " + msg.require(560))
        count = msg.get(393)
        if count is not None:
            count = int(count)
            if count < 0 or (self.total is not None and count != self.total):
                raise Halt("inconsistent SecurityList total")
            self.total = count
        self.rows.extend(msg.groups(146, 55) if msg.get(146) is not None else [])
        if len(self.rows) > 10000 or (self.total is not None and len(self.rows) > self.total):
            raise Halt("SecurityList count overflow")
        fragment = msg.get(893)
        if fragment not in (None, "N", "Y"):
            raise Halt("invalid LastFragment")
        if fragment == "Y":
            if self.total is not None and len(self.rows) != self.total:
                raise Halt("incomplete SecurityList")
            self.done = True
        elif fragment is None:
            self.done = self.total is None or len(self.rows) == self.total
        return self.done


def resolve_markets(rows, selected, overrides=None):
    overrides = overrides or {}
    result, failures = [], []
    for entry in selected:
        symbol = entry["symbol"]
        matches = [dict(row) for row in rows if row.get(55, "").lower() == symbol and row.get(21009) == "0"]
        if entry.get("market_id"):
            matches = [row for row in matches if row.get(48) == entry["market_id"]]
        if len(matches) != 1:
            failures.append(symbol + (": missing" if not matches else ": ambiguous/duplicate SecurityID"))
            continue
        row = matches[0]
        if row.get(22) != "8" or not re.fullmatch(r"0x[0-9a-f]{64}", row.get(48, "")):
            failures.append(symbol + ": invalid SecurityID/Source")
            continue
        override = overrides.get(symbol, {})
        if override and override.get("market_id") != row[48]:
            failures.append(symbol + ": manual metadata must pin the actual market_id")
            continue
        for tag, key in META_FIELDS.items():
            if key not in override:
                continue
            value = str(override[key])
            if tag in row:
                equal = dec(row[tag]) == dec(value) if tag in (561, 21002, 21003, 21004, 21005) else row[tag] == value
                if not equal:
                    raise Halt(symbol + ": manual metadata conflicts with server: " + key)
            else:
                row[tag] = value
        missing = [str(t) for t in (15, 561, 21002, 21003, 21004, 21005, 21006, 21007, 21008) if t not in row]
        if missing:
            failures.append(symbol + ": missing metadata tags " + ",".join(missing))
            continue
        base, quote = entry["pair"].split("/")
        token_ids = [row[21007].lower(), row[21008].lower()]
        if any(not re.fullmatch(r"0x(?:[0-9a-f]{40}|[0-9a-f]{64})", t) for t in token_ids) or token_ids[0] == token_ids[1]:
            failures.append(symbol + ": invalid/distinct asset contract addresses required")
            continue
        tick, lot, minimum, maker, taker = [dec(row[t]) for t in (21002, 561, 21003, 21004, 21005)]
        if tick <= 0 or lot <= 0 or minimum < 0 or not -10000 < maker < 10000 or not 0 <= taker < 10000:
            failures.append(symbol + ": invalid numeric market parameters")
            continue
        if row[21006] not in ("Y", "N"):
            failures.append(symbol + ": invalid MarketPaused")
            continue
        result.append(Market(row[48], symbol, base, quote, *token_ids, row[15], tick, lot,
                             minimum, maker, taker, row[21006] == "Y", tuple(entry["apps"])))
    if failures:
        raise Halt("market catalog could not be fully resolved:\n" + "\n".join(failures))
    if len({m.market_id for m in result}) != len(result):
        raise Halt("multiple selected symbols resolve to one market ID")
    return result


def asset_names(markets):
    names = {}
    for market in markets:
        for name, token in ((market.base_symbol, market.base_token), (market.quote_symbol, market.quote_token)):
            names.setdefault(name, set()).add(token)
    return names


def normalize_asset_config(values, markets):
    """Symbols are accepted only if x/y proves they identify a single token."""
    names = asset_names(markets)
    tokens = set().union(*names.values())
    result = {}
    for name, value in values.items():
        if name.lower() in tokens:
            token = name.lower()
        elif name.upper() in names and len(names[name.upper()]) == 1:
            token = next(iter(names[name.upper()]))
        elif name.upper() in names:
            raise Halt("ambiguous asset key; use contract address: " + name)
        else:
            # A full-account config may include assets outside --apps selection.
            # A misspelling of a required asset still fails the missing check below.
            continue
        if token in result:
            raise Halt("duplicate asset config alias: " + name)
        result[token] = value
    if tokens - result.keys():
        raise Halt("missing asset balances/limits: " + ", ".join(sorted(tokens - result.keys())))
    return result
