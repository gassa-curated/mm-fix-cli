"""Local-only extension of the repository's TLS/QuickFIX stand-in gateway."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SDK = ROOT / "upstream" / "examples" / "python"
sys.path[:0] = [str(ROOT), str(SDK), str(SDK / "tests")]
import fake_gateway as upstream
import quickfix as fix
from all_markets import synthetic_fixture
from catalog import load_catalog
from fix_runtime import fmt

markets, _, _, _ = synthetic_fixture(load_catalog())
by_symbol = {m.symbol: m for m in markets}
upstream.MARKET_IDS = {m.symbol: m.market_id for m in markets}
upstream.BY_MARKET_ID = {m.market_id: m.symbol for m in markets}
upstream.TERMS = {m.symbol: dict(name=m.symbol, lot=fmt(m.lot), tick=fmt(m.tick), min_notional="1") for m in markets}
upstream.MD_BOOKS = {m.symbol: dict(seq=1, bids={"99": "100"}, offers={"101": "100"}, trade=None) for m in markets}
upstream.MD_SCRIPT = []


class Gateway(upstream.FakeGateway):
    def __init__(self, *args):
        super().__init__(*args)
        self.counts = {"new": 0, "cancel": 0, "fills": 0}

    def reply(self, sid, body, msg_type="8"):
        super().reply(sid, body, msg_type)
        if msg_type == "8" and sid.getSenderCompID().getValue() == upstream.ORDER_ENTRY:
            dc = fix.SessionID("FIX.4.4", upstream.DROP_COPY, sid.getTargetCompID().getValue())
            super().reply(dc, body, msg_type)

    def handle(self, msg, sid):
        if msg.msg_type == "x":
            for i, part in enumerate((markets[:20], markets[20:])):
                rows = []
                for m in part:
                    rows += m.instrument() + [(15, m.currency), (561, fmt(m.lot)), (562, fmt(m.lot)),
                        (21002, fmt(m.tick)), (21003, fmt(m.min_notional)), (21004, fmt(m.maker_fee_bps)),
                        (21005, fmt(m.taker_fee_bps)), (21006, "N"), (21007, m.base_token), (21008, m.quote_token)]
                self.reply(sid, [(320, msg[320]), (322, "fragment-" + str(i)), (560, "0"), (393, "42"),
                                (893, "Y" if i else "N"), (146, str(len(part)))] + rows, "y")
            return
        # The upstream stand-in reports OCO cancellation but leaves its terminal
        # legs in the live-order map. Keep AF accurate for CLI lifecycle tests.
        cancelled_legs = list(self.lists.get(msg[41], [])) if msg.msg_type == "F" else []
        super().handle(msg, sid)
        if cancelled_legs:
            self.orders = {key: order for key, order in self.orders.items()
                           if all(order is not leg for leg in cancelled_legs)}
        if msg.msg_type == "D":
            self.counts["new"] += 1
            if self.counts["new"] == 84:
                o = next(o for o in self.orders.values() if o["54"] == "1")
                m = by_symbol[o["55"]]
                o["cum"] += m.lot
                o["leaves"] -= m.lot
                o["notional"] = m.lot * upstream.Decimal(o["44"])
                self._er(o["sid"], o, "F", "1", extra=[(32, fmt(m.lot)), (31, o["44"]),
                    (851, "1"), (12, "0.0001"), (13, "3"), (479, m.currency)])
                self.counts["fills"] += 1
        elif msg.msg_type == "F":
            self.counts["cancel"] += 1
        tmp = self.workdir / "activity.next"
        tmp.write_text(json.dumps(self.counts))
        tmp.replace(self.workdir / "activity.json")


if __name__ == "__main__":
    gw = Gateway(Path(sys.argv[1]), dict(arg.split("=", 1) for arg in sys.argv[2:])).start()
    print(json.dumps({"port": gw.port, "cert": str(gw.cert)}), flush=True)
    sys.stdin.read()
    os._exit(0)
