"""Names from the gateway's data dictionary (FIX44-desk.xml), for readable logs.

QuickFIX validates messages against the same file; this module only reads
tag names, enum descriptions and message names out of it with the standard
library, so it works (and is tested) without QuickFIX.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "FIX44-desk.xml"


@dataclass
class Names:
    fields: dict = field(default_factory=dict)      # tag -> name
    numbers: dict = field(default_factory=dict)     # name -> tag
    enums: dict = field(default_factory=dict)       # tag -> {value: description}
    messages: dict = field(default_factory=dict)    # msgtype -> name
    message_fields: dict = field(default_factory=dict)  # msgtype -> set of tags (components expanded)
    group_fields: dict = field(default_factory=dict)    # count tag -> tags its entries may hold

    def name(self, tag: int) -> str:
        return self.fields.get(tag, str(tag))

    def tag(self, name: str) -> int:
        return self.numbers[name]

    def value(self, tag: int, value: str) -> str:
        """``value`` with its enum description, e.g. ``F (TRADE)``; plain value otherwise."""
        desc = self.enums.get(tag, {}).get(value)
        return f"{value} ({desc})" if desc else value

    def message(self, msg_type: str) -> str:
        return self.messages.get(msg_type, msg_type)


def _collect(node, components, out, groups=None):
    for child in node:
        if child.tag == "field":
            out.add(child.get("name"))
        elif child.tag == "group":
            out.add(child.get("name"))
            members: set = set()
            _collect(child, components, members, groups)
            out |= members
            if groups is not None:
                groups.setdefault(child.get("name"), set()).update(members)
        elif child.tag == "component":
            comp = components.get(child.get("name"))
            if comp is not None:
                _collect(comp, components, out, groups)


@lru_cache(maxsize=4)
def load(path: str | Path = DEFAULT_PATH) -> Names:
    root = ET.parse(str(path)).getroot()
    names = Names()
    for f in root.find("fields"):
        tag = int(f.get("number"))
        names.fields[tag] = f.get("name")
        names.numbers[f.get("name")] = tag
        values = {v.get("enum"): v.get("description") for v in f.findall("value")}
        if values:
            names.enums[tag] = values
    comps = root.find("components")
    components = {c.get("name"): c for c in (comps if comps is not None else [])}
    for m in root.find("messages"):
        msg_type = m.get("msgtype")
        names.messages[msg_type] = m.get("name")
        used: set = set()
        groups: dict = {}
        _collect(m, components, used, groups)
        names.message_fields[msg_type] = {names.numbers[n] for n in used if n in names.numbers}
        for count, members in groups.items():
            names.group_fields.setdefault(names.numbers[count], set()).update(
                names.numbers[n] for n in members if n in names.numbers)
    return names
