"""One account ledger and one order owner for every selected spot market."""
from dataclasses import dataclass, field
from datetime import datetime, timezone

from catalog import normalize_asset_config
from fix_codec import Message
from fix_runtime import BPS, ZERO, Book, Halt, ceil, dec, floor, fmt, timestamp, uid

TERMINAL = {"2", "4", "8", "C"}


def utc_seconds(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise Halt("reference/baseline timestamp requires timezone")
    return dt.timestamp()


@dataclass
class AssetLimit:
    minimum: object
    target: object
    maximum: object

    @classmethod
    def parse(cls, row):
        low, target = dec(row["min"]), dec(row["target"])
        high = None if row["max"] is None else dec(row["max"])
        if low < 0 or target < low or high is not None and (high < target or high <= low):
            raise Halt("invalid asset limit")
        return cls(low, target, high)


@dataclass
class Policy:
    order_notional: object
    max_loss_quote: object
    half_spread_bps: object = dec("10")
    edge_bps: object = dec("3")
    skew_bps: object = dec("10")
    reprice_ticks: object = dec("2")
    max_mid_move_bps: object = dec("300")
    max_book_spread_bps: object = dec("1000")
    fair_source: str = "book"
    allow_empty_book: bool = False
    min_quote_life: float = 2.0

    @classmethod
    def parse(cls, row):
        row = dict(row)
        for key in ("order_notional", "max_loss_quote", "half_spread_bps", "edge_bps", "skew_bps",
                    "reprice_ticks", "max_mid_move_bps", "max_book_spread_bps"):
            if key in row:
                row[key] = dec(row[key])
        policy = cls(**row)
        for key in ("order_notional", "max_loss_quote", "reprice_ticks", "max_mid_move_bps", "max_book_spread_bps"):
            if getattr(policy, key) <= 0:
                raise Halt("positive policy parameter required: " + key)
        if any(getattr(policy, k) < 0 for k in ("half_spread_bps", "edge_bps", "skew_bps")):
            raise Halt("negative spread parameter")
        if policy.half_spread_bps + policy.skew_bps >= 10000:
            raise Halt("spread/skew out of range")
        if policy.fair_source not in ("book", "external") or type(policy.allow_empty_book) is not bool:
            raise Halt("invalid reference policy")
        if policy.allow_empty_book and policy.fair_source != "external":
            raise Halt("empty-book seeding requires external reference")
        if not 0 <= policy.min_quote_life <= 3600:
            raise Halt("invalid min_quote_life")
        return policy


@dataclass
class Order:
    clid: str
    market_id: str
    side: str
    price: object
    qty: object
    leaves: object
    created_at: float
    pending_since: float
    cum: object = ZERO
    oid: str = ""
    status: str = "A"
    pending: str = "new"
    request_id: str = ""
    retry_at: float = 0.0
    attempts: int = 0

    @property
    def active(self):
        return self.status not in TERMINAL


@dataclass
class Action:
    kind: str
    fields: list
    market_id: str


class Portfolio:
    def __init__(self, markets, balances, limits, policies, baseline=0, stale_seconds=15,
                 ack_timeout=8, reference_max_age=15, max_open_orders=84):
        self.markets = {m.market_id: m for m in markets}
        if len(self.markets) != len(markets) or not markets:
            raise Halt("empty/duplicate markets")
        self.balances = {t: dec(v) for t, v in normalize_asset_config(balances, markets).items()}
        self.limits = {t: AssetLimit.parse(v) for t, v in normalize_asset_config(limits, markets).items()}
        for token, value in self.balances.items():
            limit = self.limits[token]
            if value < limit.minimum or limit.maximum is not None and value > limit.maximum:
                raise Halt("initial balance outside configured limits: " + token)
        for m in markets:
            if self.limits[m.base_token].maximum is None:
                raise Halt("base asset requires finite max balance: " + m.base_symbol)
        self.policies = {m.market_id: Policy.parse(policies[m.symbol]) for m in markets}
        self.books = {m.market_id: Book(m) for m in markets}
        self.orders, self.requests, self.seen = {}, {}, set()
        self.baseline = int(baseline)
        self.stale_seconds, self.ack_timeout = float(stale_seconds), float(ack_timeout)
        self.reference_max_age = float(reference_max_age)
        self.max_open_orders = int(max_open_orders)
        if any(not 0 < x <= 3600 for x in (self.stale_seconds, self.ack_timeout, self.reference_max_age)):
            raise Halt("invalid freshness/timeout")
        if not 1 <= self.max_open_orders <= 2 * len(markets):
            raise Halt("max_open_orders must be 1..2*selected markets")
        self.references = {}
        self.last_fair = {}
        self.pnl_delta = {m.market_id: [ZERO, ZERO] for m in markets}
        self.pnl = {m.market_id: ZERO for m in markets}
        self.rejections = {}
        self.cooldown = {}
        self.round_robin = 0

    def active(self, market_id=None):
        return [o for o in self.orders.values() if o.active and (market_id is None or o.market_id == market_id)]

    def reserves(self, exclude=None):
        spend, incoming = {}, {}
        for o in self.active():
            if o.clid == exclude:
                continue
            m = self.markets[o.market_id]
            if o.side == "1":
                token, amount = m.quote_token, o.leaves * o.price * (1 + m.reserve_fee_bps / BPS)
                incoming[m.base_token] = incoming.get(m.base_token, ZERO) + o.leaves
            else:
                token, amount = m.base_token, o.leaves
                # Reserve quote receipts at the resting price, including a maker rebate.
                proceeds = o.leaves * o.price * (1 + max(ZERO, -m.maker_fee_bps) / BPS)
                incoming[m.quote_token] = incoming.get(m.quote_token, ZERO) + proceeds
            spend[token] = spend.get(token, ZERO) + amount
        return spend, incoming

    def external_bbo(self, market_id):
        book = self.books[market_id]
        bids, asks = dict(book.bids), dict(book.asks)
        for o in self.active(market_id):
            levels = bids if o.side == "1" else asks
            if o.price in levels:
                levels[o.price] -= o.leaves
                if levels[o.price] <= 0:
                    del levels[o.price]
        return (max(bids), min(asks)) if bids and asks else None

    def set_references(self, payload):
        rows = payload.get("prices", {})
        if not isinstance(rows, dict):
            raise Halt("invalid reference file")
        self.references = rows

    def fair(self, market_id, now, wall):
        m, p, book = self.markets[market_id], self.policies[market_id], self.books[market_id]
        if m.paused or book.seq is None or now - book.updated > self.stale_seconds:
            return None
        bbo = self.external_bbo(market_id)
        if p.fair_source == "book":
            if bbo is None:
                return None
            bid, ask = bbo
            fair = (bid + ask) / 2
            if (ask - bid) / fair * BPS > p.max_book_spread_bps:
                return None
        else:
            row = self.references.get(m.symbol)
            if not row or row.get("market_id") != market_id or not row.get("source"):
                return None
            age = wall - utc_seconds(row["asof_utc"])
            if not 0 <= age <= self.reference_max_age:
                return None
            fair = dec(row["price"])
            if fair <= 0:
                raise Halt("non-positive external reference")
            if bbo is None and not p.allow_empty_book:
                return None
        old = self.last_fair.get(market_id)
        if old is not None and abs(fair / old - 1) * BPS > p.max_mid_move_bps:
            raise Halt("reference jump circuit breaker: " + m.symbol)
        self.last_fair[market_id] = fair
        base_delta, quote_delta = self.pnl_delta[market_id]
        self.pnl[market_id] = quote_delta + base_delta * fair
        if self.pnl[market_id] <= -p.max_loss_quote:
            raise Halt("per-market loss limit in quote currency: " + m.symbol)
        return fair

    def desired(self, market_id, side, now, wall, exclude=None):
        m, p = self.markets[market_id], self.policies[market_id]
        fair = self.fair(market_id, now, wall)
        if fair is None:
            return None
        base_limit = self.limits[m.base_token]
        skew = ((self.balances[m.base_token] - base_limit.target) /
                (base_limit.maximum - base_limit.minimum)) * p.skew_bps
        half = max(p.half_spread_bps, m.maker_fee_bps + p.edge_bps)
        price = fair * (1 - (half + skew) / BPS) if side == "1" else fair * (1 + (half - skew) / BPS)
        # Use actual best opposing level for post-only, including own orders.
        book = self.books[market_id]
        if side == "1" and book.asks:
            price = min(price, min(book.asks) - m.tick)
        elif side == "2" and book.bids:
            price = max(price, max(book.bids) + m.tick)
        price = floor(price, m.tick) if side == "1" else ceil(price, m.tick)
        if price <= 0:
            return None
        spend, incoming = self.reserves(exclude)
        qty = p.order_notional / price
        if side == "1":
            cash = self.balances[m.quote_token] - self.limits[m.quote_token].minimum - spend.get(m.quote_token, ZERO)
            headroom = base_limit.maximum - self.balances[m.base_token] - incoming.get(m.base_token, ZERO)
            qty = min(qty, cash / (price * (1 + m.reserve_fee_bps / BPS)), headroom)
        else:
            qty = min(qty, self.balances[m.base_token] - base_limit.minimum - spend.get(m.base_token, ZERO))
            quote_limit = self.limits[m.quote_token]
            if quote_limit.maximum is not None:
                room = quote_limit.maximum - self.balances[m.quote_token] - incoming.get(m.quote_token, ZERO)
                proceeds = price * (1 + max(ZERO, -m.maker_fee_bps) / BPS)
                qty = min(qty, room / proceeds)
        qty = floor(max(ZERO, qty), m.lot)
        if qty < m.lot or price * qty < m.min_notional:
            return None
        return price, qty

    def plan(self, now, wall, stopping=False, allow_new=True):
        for o in self.active():
            if o.pending and now - o.pending_since > self.ack_timeout:
                raise Halt("order outcome unknown: " + o.clid)
        # Every cancellation has priority over every new quote, across all markets.
        for o in self.active():
            if o.pending or now < o.retry_at:
                continue
            target = None if stopping else self.desired(o.market_id, o.side, now, wall, exclude=o.clid)
            p, m = self.policies[o.market_id], self.markets[o.market_id]
            change = target is None or abs(target[0] - o.price) >= m.tick * p.reprice_ticks or o.leaves > target[1]
            if change and (target is None or now - o.created_at >= p.min_quote_life):
                request_id = uid()
                o.pending, o.pending_since, o.request_id = "cancel", now, request_id
                o.attempts += 1
                self.requests[request_id] = o.clid
                fields = [(11, request_id), (41, o.clid)]
                if o.oid:
                    fields.append((37, o.oid))
                return Action("F", fields + m.instrument() + [(54, o.side), (60, timestamp())], m.market_id)
        if stopping or not allow_new or len(self.active()) >= self.max_open_orders:
            return None
        candidates = [(mid, side) for mid in self.markets for side in ("1", "2")]
        for offset in range(len(candidates)):
            i = (self.round_robin + offset) % len(candidates)
            mid, side = candidates[i]
            if now < self.cooldown.get((mid, side), 0) or any(o.side == side for o in self.active(mid)):
                continue
            target = self.desired(mid, side, now, wall)
            if target is None:
                continue
            price, qty = target
            if any(o.side != side and ((side == "1" and price >= o.price) or
                                      (side == "2" and price <= o.price)) for o in self.active(mid)):
                continue
            clid = uid()
            o = Order(clid, mid, side, price, qty, qty, now, now, request_id=clid)
            self.orders[clid], self.requests[clid] = o, clid
            self.round_robin = (i + 1) % len(candidates)
            m = self.markets[mid]
            return Action("D", [(11, clid)] + m.instrument() + [(54, side), (60, timestamp()),
                (38, fmt(qty)), (40, "2"), (44, fmt(price)), (59, "1"), (18, "6")], mid)
        return None

    def report(self, msg, now):
        kind = msg.require(35)
        if kind in ("3", "j"):
            raise Halt("request rejection/unknown outcome: " + str(msg.get(58)))
        if kind not in ("8", "9"):
            raise Halt("unexpected order message " + kind)
        execid = msg.get(17)
        if kind == "8":
            if execid is None:
                raise Halt("missing ExecID")
            if execid in self.seen or execid.isdigit() and int(execid) <= self.baseline:
                return
        request = msg.require(11)
        key = self.requests.get(request)
        if key is None:
            raise Halt("unrecognized account order after baseline: " + request)
        o = self.orders[key]
        if kind == "9":
            if not o.active:
                return
            if o.pending != "cancel" or request != o.request_id or msg.require(434) != "1":
                raise Halt("uncorrelated cancel rejection")
            if msg.get(102) == "3" and o.attempts < 4:
                o.pending = ""
                o.retry_at = now + min(2, 0.25 * 2 ** o.attempts)
                return
            raise Halt("cancel unconfirmed; exposure retained: " + str(msg.get(58)))
        typ, status = msg.require(150), msg.require(39)
        states = {"A": {"A"}, "0": {"0"}, "F": {"1", "2"}, "4": {"4"},
                  "8": {"8"}, "C": {"C"}, "6": {"6"}, "I": {"A", "0", "1", "2", "4", "6", "8", "C"}}
        if typ not in states or status not in states[typ]:
            raise Halt("unsupported/corrected/suspended execution; reconcile: " + typ)
        m = self.markets[o.market_id]
        if (msg.require(54) != o.side or msg.require(55).lower() != m.symbol or
                msg.get(48) != m.market_id or msg.get(21009) != "0" or msg.get(22) != "8"):
            raise Halt("execution market/side mismatch")
        qty, cum, leaves = (dec(msg.require(t)) for t in (38, 14, 151))
        if qty != o.qty or cum < o.cum or cum > qty or leaves < 0 or not o.active:
            raise Halt("inconsistent order state")
        if (status in TERMINAL and leaves != 0) or (status not in TERMINAL and cum + leaves != qty):
            raise Halt("CumQty/LeavesQty mismatch")
        oid = msg.require(37)
        if o.oid and oid != o.oid:
            raise Halt("OrderID changed on plain limit order")
        if oid == "NONE" and typ != "8":
            raise Halt("missing live OrderID")
        if typ == "F":
            last, px, fee = (dec(msg.require(t)) for t in (32, 31, 12))
            if last <= 0 or px <= 0 or cum - o.cum != last or abs(fee) > last * px:
                raise Halt("missing/inconsistent fill economics")
            if msg.require(13) != "3" or msg.require(479).upper() != m.currency.upper() or msg.require(851) != "1":
                raise Halt("unexpected fee currency/type or post-only taker execution")
            if (o.side == "1" and px > o.price) or (o.side == "2" and px < o.price):
                raise Halt("limit price violated")
            base_delta = last if o.side == "1" else -last
            quote_delta = -last * px - fee if o.side == "1" else last * px - fee
            self.balances[m.base_token] += base_delta
            self.balances[m.quote_token] += quote_delta
            self.pnl_delta[m.market_id][0] += base_delta
            self.pnl_delta[m.market_id][1] += quote_delta
        elif cum != o.cum:
            raise Halt("status changed CumQty without complete fill prices/fees")
        o.oid = oid if oid != "NONE" else o.oid
        o.cum, o.leaves, o.status = cum, leaves, status
        if status in TERMINAL or o.pending == "new" and typ in ("0", "F"):
            o.pending = ""
        self.seen.add(execid)
        if typ == "8":
            count = self.rejections.get(m.market_id, 0) + 1
            self.rejections[m.market_id] = count
            self.cooldown[(m.market_id, o.side)] = now + min(10, 2 ** count)
            if count >= 3 or msg.get(58) in ("insufficient_balance", "mm_frozen", "mm_reduce_only"):
                raise Halt("repeated/funding order rejection: " + m.symbol)
        self.check_risk()

    def check_risk(self):
        spend, incoming = self.reserves()
        for token, balance in self.balances.items():
            limit = self.limits[token]
            if balance - spend.get(token, ZERO) < limit.minimum:
                raise Halt("shared-asset cash/inventory reserve exceeded: " + token)
            if limit.maximum is not None and balance + incoming.get(token, ZERO) > limit.maximum:
                raise Halt("shared-asset position limit exceeded: " + token)

    def on_market_data(self, msg, now):
        if msg.require(35) == "W":
            mid = msg.require(48)
            if mid not in self.books:
                raise Halt("unsubscribed snapshot market")
            self.books[mid].apply(msg, now)
            return {mid}
        if msg.require(35) != "X":
            raise Halt("unexpected market data message")
        groups = {}
        for row in msg.groups(268, 279):
            mid = row[48]
            if mid not in self.books:
                raise Halt("unsubscribed incremental market")
            groups.setdefault(mid, []).append(row)
        for mid, rows in groups.items():
            fields = [(35, "X"), (268, str(len(rows)))]
            for row in rows:
                fields.append((279, row[279]))
                fields.extend((t, v) for t, v in row.items() if t != 279)
            self.books[mid].apply(Message(fields), now)
        return set(groups)

    def apply_metadata(self, markets):
        if {m.market_id for m in markets} != set(self.markets):
            raise Halt("selected market catalog changed")
        for m in markets:
            old = self.markets[m.market_id]
            for key in ("symbol", "base_token", "quote_token", "currency", "tick", "lot", "min_notional", "maker_fee_bps", "taker_fee_bps"):
                if getattr(m, key) != getattr(old, key):
                    raise Halt("market parameters changed; restart after reconciliation: " + m.symbol)
            self.markets[m.market_id] = m

    def snapshot(self):
        spend, incoming = self.reserves()
        return {"balances": self.balances, "reserved_spend": spend, "pending_receipts": incoming,
                "pnl_by_market_quote": self.pnl, "orders": [vars(o) for o in self.orders.values()],
                "market_count": len(self.markets)}
