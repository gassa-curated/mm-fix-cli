"""Received messages: parsing the raw FIX text and printing it readably."""

from __future__ import annotations

from typing import Optional

from .dictionary import Names

SOH = "\x01"

# Fields shown first in an ExecutionReport line, in this order; then the rest
# of the fields below when present.
ER_MAIN = [150, 39, 11, 41, 37, 55, 54, 40, 38, 44, 99, 1109, 59, 18, 636,
           32, 31, 14, 151, 6]
ER_EXTRA = [851, 12, 479, 103, 58, 378, 66, 1385,
            21010, 21011, 21012, 21013, 21014, 21015, 21016, 21017,
            790, 584, 911, 912, 43, 17]
ENUM_TAGS = {150, 39, 54, 40, 59, 18, 1109, 636, 851, 103, 102, 434, 1385, 380, 429, 431, 1386,
             530, 531, 532, 560, 373, 43, 141, 263, 265, 266, 269, 274, 279, 281, 21001}
# Market data: the tags a W / X entry holds (spec 5.14, 5.15); the group ends at any other tag
# (a W's BookSeq may follow its entries). An X entry names its market by Symbol (55), MarketType
# (21009, the desk's market type number; 0 = spot), SecurityID (48, the market id) and
# SecurityIDSource (22, always 8). How many bid / offer levels a W line shows per side.
# The Instrument fields that may name an entry's market never end an entry: Symbol (55), MarketType
# (21009), SecurityID (48), SecurityIDSource (22), and SecurityType (167, sent by spec rev 0.15). A
# client that cut an entry at one of them lost its price and size (0.16's parser did, at 48).
INSTRUMENT_TAGS = {55, 21009, 48, 22, 167}
MD_ENTRY_TAGS = {
    "W": {269, 270, 271, 272, 273, 274, 290, 21001, 21031} | INSTRUMENT_TAGS,
    "X": {279, 269, 270, 271, 272, 273, 274, 21001, 21031, 21032} | INSTRUMENT_TAGS,
}
# The market type every market has today, spot (spec 4.1): not repeated in each X entry of a line.
SPOT = "0"
MD_LEVELS_SHOWN = 5
# SecurityID (48): the market id; SecurityIDSource (22) = 8 says so (spec 4.1). A line of a message
# from the gateway (8, W, X, y, r) shows the market id next to the Symbol, shortened, and leaves out 22
# while it is 8; a request's line shows both as sent.
SECURITY_ID, SECURITY_ID_SOURCE, EXCHANGE_SYMBOL = 48, 22, "8"
FOLDED_MARKET_ID = {"r"}   # besides 8, W, X and y, which have their own layout


def short_id(market_id: str) -> str:
    """``0x1234…abcd``: a market id shortened for a line (the full one is in the raw log)."""
    return f"{market_id[:6]}…{market_id[-4:]}" if len(market_id) > 14 else market_id


def market_label(symbol: Optional[str], market_id: Optional[str]) -> str:
    """``btc_usdt (market 0x1234…abcd)``; the symbol alone without a market id. The market id
    identifies the market; the symbol is its readable label."""
    if not market_id:
        return symbol or "?"
    return f"{symbol} (market {short_id(market_id)})" if symbol else f"market {short_id(market_id)}"


def _named_by_id(fields) -> set:
    """The tags a line folds into the Symbol: 48, and 22 when it is 8 (``fields``: tag -> value)."""
    out = {SECURITY_ID} if SECURITY_ID in fields and 55 in fields else set()
    if out and fields.get(SECURITY_ID_SOURCE) == EXCHANGE_SYMBOL:
        out.add(SECURITY_ID_SOURCE)
    return out


def md_entries(m: "Message") -> list:
    """The NoMDEntries (268) entries of a W or X, each a dict tag -> value."""
    return m.groups(268, 279 if m.msg_type == "X" else 269, MD_ENTRY_TAGS[m.msg_type])

# Shown in the order given; anything else follows.
OTHER_MAIN = {
    "9": [11, 41, 37, 39, 434, 102, 58],
    "r": [11, 37, 530, 531, 532, 533, 58],
    "N": [66, 1385, 21016, 429, 431, 1386, 444, 68],
    "j": [45, 372, 379, 380, 58],
    "3": [45, 371, 372, 373, 58],
    "5": [58],
    "A": [98, 108, 141],
    "y": [320, 322, 560, 393],
    "Y": [262, 281, 58],
    "V": [262, 263, 264, 265, 266],
}
# Header and session plumbing not worth a column in a transcript.
HIDDEN = {8, 9, 10, 34, 35, 49, 52, 56, 95, 96, 122, 553}


class Message:
    """A received FIX message: ``m[tag]`` is the first value, ``m.all(tag)`` every value."""

    def __init__(self, raw: str):
        self.raw = raw
        self.pairs = []
        for item in raw.strip(SOH).split(SOH):
            tag, sep, value = item.partition("=")
            if sep and tag.isdigit():
                self.pairs.append((int(tag), value))
        self.first = {}
        for t, v in self.pairs:
            self.first.setdefault(t, v)

    def __getitem__(self, tag: int) -> Optional[str]:
        return self.first.get(tag)

    def get(self, tag: int, default=None):
        return self.first.get(tag, default)

    def __contains__(self, tag: int) -> bool:
        return tag in self.first

    def all(self, tag: int) -> list:
        return [v for t, v in self.pairs if t == tag]

    @property
    def msg_type(self) -> Optional[str]:
        return self.first.get(35)

    def groups(self, count_tag: int, delimiter: int, members=None) -> list:
        """Entries of a repeating group, each a dict tag -> value (flat; nested groups are flattened).

        ``members``: the tags an entry may hold (``Names.group_fields[count_tag]``); the group
        ends at the first other tag. Without it, it ends at the first tag repeated in an entry.
        """
        out, current, inside = [], None, False
        for t, v in self.pairs:
            if t == count_tag:
                inside = True
                continue
            if not inside:
                continue
            if t == delimiter:
                current = {}
                out.append(current)
                current[t] = v
                continue
            if current is None or t in current or (members is not None and t not in members):
                break
            current[t] = v
        return out


def redact(raw: str) -> str:
    """Raw text for a log file: SOH as ``|``, the Logon signature (96) hidden."""
    out = []
    for item in raw.strip(SOH).split(SOH):
        tag, _, value = item.partition("=")
        if tag == "96":
            value = "<signature>"
        out.append(f"{tag}={value}")
    return "|".join(out)


def _pair(names: Names, tag: int, value: str) -> str:
    shown = names.value(tag, value) if tag in ENUM_TAGS else value
    return f"{names.name(tag)}={shown}"


def _shown(names: Names, fields: dict, tag: int, value: str) -> str:
    """``_pair``, but Symbol (55) with its market id when ``fields`` (tag -> value) has SecurityID (48)."""
    if tag == 55 and SECURITY_ID in fields:
        return f"{names.name(55)}={market_label(value, fields[SECURITY_ID])}"
    return _pair(names, tag, value)


def _pairs(names: Names, fields: dict, tags) -> list:
    """``Name=value`` for each of ``tags`` in ``fields``; Symbol with its market id (SecurityID 48)."""
    return [_shown(names, fields, t, fields[t]) for t in tags if t in fields]


def _md_entry(e: dict, names: Names, incremental: bool) -> str:
    """``[CHANGE BID btc_usdt (market 0x1234…abcd) 64999.5 x 0.38 BookSeq=842]``,
    ``[TRADE 65000 x 0.004 AggressorSide=1 (BUY) ...]``."""
    parts = []
    if incremental and 279 in e:
        parts.append(names.enums.get(279, {}).get(e[279], f"MDUpdateAction={e[279]}"))
    parts.append(names.enums.get(269, {}).get(e.get(269), f"MDEntryType={e.get(269)}"))
    folded = _named_by_id(e)
    if incremental and 55 in e:
        parts.append(market_label(e[55], e.get(SECURITY_ID)))
    if 270 in e:
        parts.append(f"{e[270]} x {e[271]}" if 271 in e else e[270])
    for tag in (21001, 21031, 274):
        if tag in e:
            parts.append(_pair(names, tag, e[tag]))
    when = " ".join(e[t] for t in (272, 273) if t in e)
    if when:
        parts.append(f"at {when}")
    if 21032 in e:
        parts.append(_pair(names, 21032, e[21032]))
    parts += [_pair(names, t, v) for t, v in e.items()
              if t not in (279, 269, 55, 270, 271, 272, 273, 274, 290, 21001, 21031, 21032)
              and t not in folded and not (t == 21009 and v == SPOT)]
    return "[" + " ".join(parts) + "]"


def format_market_data(m: Message, names: Names) -> str:
    """A W or X as one line. A W shows the first few levels of each side and how many more it has."""
    msg_type = m.msg_type
    incremental = msg_type == "X"
    items = md_entries(m)
    main = [262] if incremental else [262, 55, 21009, 21032]
    parts = _pairs(names, m.first, main)
    seen = set(main) | (set() if incremental else _named_by_id(m.first))
    for e in items:
        seen |= set(e)
    parts += [_pair(names, t, v) for t, v in m.pairs if t not in seen and t not in HIDDEN and t != 268]
    parts.append(f"NoMDEntries={m[268] or 0}")
    shown = []
    if incremental:
        shown = [_md_entry(e, names, True) for e in items]
    else:
        for kind, label in (("0", "bids"), ("1", "offers")):
            side = [e for e in items if e.get(269) == kind]
            shown += [_md_entry(e, names, False) for e in side[:MD_LEVELS_SHOWN]]
            if len(side) > MD_LEVELS_SHOWN:
                shown.append(f"(+{len(side) - MD_LEVELS_SHOWN} {label})")
        shown += [_md_entry(e, names, False) for e in items if e.get(269) not in ("0", "1")]
        if not any(e.get(269) in ("0", "1") for e in items):
            shown.insert(0, "(no bids or offers)")
    return f"{names.message(msg_type)} ({msg_type})  " + " ".join(parts + shown)


def format_message(m: Message, names: Names) -> str:
    """One readable line: the message name, then its fields by name."""
    msg_type = m.msg_type or "?"
    head = f"{names.message(msg_type)} ({msg_type})"
    if msg_type in ("W", "X"):
        return format_market_data(m, names)
    if msg_type == "8":
        order = ER_MAIN + ER_EXTRA
        parts = _pairs(names, m.first, order)
        folded = _named_by_id(m.first)
        rest = [(t, v) for t, v in m.pairs if t not in order and t not in HIDDEN and t != 60 and t not in folded]
        parts += [_pair(names, t, v) for t, v in rest]
        return head + "  " + " ".join(parts)
    if msg_type in ("y", "N"):
        count, delimiter = (146, 55) if msg_type == "y" else (73, 11)
        members = names.group_fields.get(count, set())
        main = OTHER_MAIN[msg_type]
        parts = [_pair(names, t, m[t]) for t in main if t in m]
        parts += [_pair(names, t, v) for t, v in m.pairs
                  if t not in main and t not in HIDDEN and t not in members and t != count]
        for entry in m.groups(count, delimiter, members):
            folded = _named_by_id(entry)
            parts.append("[" + " ".join(_pairs(names, entry, [t for t in entry if t not in folded])) + "]")
        return head + "  " + " ".join(parts)
    main = OTHER_MAIN.get(msg_type, [])
    if msg_type not in FOLDED_MARKET_ID:   # a request we send: every field as sent
        parts = [_pair(names, t, m[t]) for t in main if t in m]
        parts += [_pair(names, t, v) for t, v in m.pairs if t not in main and t not in HIDDEN]
        return head + ("  " + " ".join(parts) if parts else "")
    folded = _named_by_id(m.first)
    parts = _pairs(names, m.first, main)
    parts += [_shown(names, m.first, t, v) for t, v in m.pairs
              if t not in main and t not in HIDDEN and t not in folded]
    return head + ("  " + " ".join(parts) if parts else "")


def format_request(msg_type: str, fields, names: Names) -> str:
    """The same kind of line for a message we send."""
    parts = [_pair(names, t, v) for t, v in fields if t != 60]
    return f"{names.message(msg_type)} ({msg_type})  " + " ".join(parts)
