"""The builders produce the fields spec chapter 5 asks for, and refuse what it rejects."""

import re
import uuid
from decimal import Decimal

import pytest

from curated_fix import dictionary
from curated_fix import messages as m

SYM = "btc_usdt"
NAMES = dictionary.load()


def fields(req):
    return dict(req.fields)


def test_limit_order_fields():
    req = m.limit(SYM, "buy", "0.01", "65000.25")
    f = fields(req)
    assert req.msg_type == "D"
    assert req.tags()[0] == 11
    assert f[55] == SYM and f[54] == "1" and f[38] == "0.01" and f[40] == "2" and f[44] == "65000.25"
    assert f[59] == "1"  # GTC
    assert re.fullmatch(r"\d{8}-\d\d:\d\d:\d\d\.\d{3}", f[60])
    assert 99 not in f and 1109 not in f and 18 not in f


def test_time_in_force_and_post_only():
    assert fields(m.ioc(SYM, "sell", "1", "10"))[59] == "3"
    assert fields(m.fok(SYM, "sell", "1", "10"))[59] == "4"
    f = fields(m.post_only(SYM, "sell", "1", "10"))
    assert f[18] == "6" and f[59] == "1"


def test_stop_limit():
    f = fields(m.stop_limit(SYM, "sell", "0.01", stop_px="63000", price="62990"))
    assert f[40] == "4" and f[99] == "63000" and f[44] == "62990"
    assert 1109 not in f  # inferred by the exchange
    assert fields(m.stop_limit(SYM, "sell", "0.01", "63000", "62990", direction="up"))[1109] == "U"


def test_stop_market_and_market_if_touched_have_no_price():
    f = fields(m.stop_market(SYM, "buy", "0.01", stop_px="70000"))
    assert f[40] == "3" and f[99] == "70000" and 44 not in f and 59 not in f
    f = fields(m.market_if_touched(SYM, "sell", "0.01", stop_px="72000", direction="U", tif=m.FOK))
    assert f[40] == "J" and f[1109] == "U" and f[59] == "4" and 44 not in f


@pytest.mark.parametrize("bad", [
    dict(ord_type=m.STOP, stop_px="1", price="1"),            # 3 / J take no price
    dict(ord_type=m.STOP, stop_px="1", tif=m.GTC),            # 3 / J are IOC or FOK
    dict(ord_type=m.MARKET_IF_TOUCHED, stop_px="1", post_only=True),
    dict(ord_type=m.STOP_LIMIT, stop_px="1"),                 # 4 needs a price
    dict(ord_type=m.STOP_LIMIT, price="1"),                   # stops need StopPx
    dict(ord_type=m.LIMIT, price="1", stop_px="1"),           # limit has no StopPx
    dict(ord_type=m.LIMIT),                                   # limit needs a price
    dict(ord_type="1", price="1"),                            # market orders: not supported
    dict(ord_type=m.LIMIT, price="1", tif="0"),               # DAY: not supported
    dict(ord_type=m.STOP_LIMIT, stop_px="1", price="1", tp=m.Template("2")),  # TP/SL on limits only
    dict(ord_type=m.STOP, stop_px="1", trigger_direction="X"),
])
def test_refused_combinations(bad):
    with pytest.raises(ValueError):
        m.new_order(SYM, "buy", "1", **bad)


def test_tp_sl_templates():
    req = m.limit(SYM, "buy", "0.01", "65000",
                  tp=m.Template(trigger_px="67000", price="66990"),
                  sl=m.Template(trigger_px="63000", direction="D"))
    f = fields(req)
    assert (f[21020], f[21021], f[21023]) == ("4", "67000", "66990")
    assert 21022 not in f  # inferred
    assert (f[21024], f[21025], f[21026]) == ("3", "63000", "D")
    assert 21027 not in f  # stop-market child has no price


def test_cancel_and_replace():
    f = fields(m.cancel("q-1", SYM, "buy"))
    assert m.cancel("q-1", SYM, "buy").msg_type == "F"
    assert f[41] == "q-1" and f[55] == SYM and f[54] == "1" and 60 in f and f[11] != "q-1"
    assert 37 not in f
    f = fields(m.cancel(None, SYM, "sell", order_id="0x" + "ab" * 32))
    assert f[37] == "0x" + "ab" * 32 and f[41] == f[37]
    with pytest.raises(ValueError):
        m.cancel(None, SYM, "buy")

    req = m.replace("q-1", SYM, "buy", "0.02", price="64999.5")
    f = fields(req)
    assert req.msg_type == "G"
    assert f[41] == "q-1" and f[38] == "0.02" and f[40] == "2" and f[44] == "64999.5" and 99 not in f
    f = fields(m.replace("q-2", SYM, "sell", "0.01", m.STOP_LIMIT, stop_px="62000"))
    assert f[40] == "4" and f[99] == "62000" and 44 not in f
    with pytest.raises(ValueError):
        m.replace("q-3", SYM, "sell", "0.01", m.STOP, price="1")


def test_status_requests():
    req = m.order_status("q-1", SYM, "buy", req_id="s-7")
    assert req.msg_type == "H" and fields(req) == {11: "q-1", 55: SYM, 54: "1", 790: "s-7"}
    req = m.mass_status(req_id="s-1")
    assert req.msg_type == "AF" and fields(req) == {584: "s-1", 585: "7"}
    f = fields(m.mass_status(symbol=SYM, order_type_filter=m.FILTER_STOP))
    assert f[585] == "1" and f[55] == SYM and f[21030] == "2"


def test_mass_cancel_and_asset_list():
    req = m.mass_cancel()
    f = fields(req)
    assert req.msg_type == "q" and f[530] == "7" and 55 not in f and 60 in f
    f = fields(m.mass_cancel(SYM, m.FILTER_LIMIT))
    assert f[530] == "1" and f[55] == SYM and f[21030] == "1"
    assert fields(m.asset_list())[559] == "4"
    f = fields(m.asset_list(SYM, req_id="r-1"))
    assert f == {320: "r-1", 559: "0", 55: SYM}


MID = "0x" + "ab" * 32


def test_market_id_is_sent_as_security_id_with_source_8():
    # Symbol, then SecurityID (48) and SecurityIDSource (22) = 8 (spec 4.1); an upper-case id goes out lowercase
    req = m.limit(SYM, "buy", "1", "1", market_id=MID.upper().replace("0X", "0x"))
    assert req.fields[1:4] == ((55, SYM), (48, MID), (22, "8"))
    assert req.fields[4][0] == 54
    # the market id alone names the market
    assert [t for t in m.limit(None, "buy", "1", "1", market_id=MID).tags() if t in (55, 48, 22)] == [48, 22]
    for req in [m.cancel("a", SYM, "buy", market_id=MID), m.replace("a", None, "buy", "1", price="1", market_id=MID),
                m.mass_status(market_id=MID), m.mass_cancel(market_id=MID), m.asset_list(market_id=MID),
                m.stop_market(SYM, "sell", "1", "1", market_id=MID)]:
        assert fields(req)[48] == MID and fields(req)[22] == "8", req.msg_type
    assert fields(m.mass_status(market_id=MID))[585] == "1" and fields(m.mass_cancel(market_id=MID))[530] == "1"
    assert fields(m.asset_list(market_id=MID))[559] == "0"
    # each OCO leg carries it
    pair = m.oco(SYM, "sell", "1", m.Leg("2"), m.Leg("1"), market_id=MID)
    assert pair.all(48) == [MID, MID] and pair.all(22) == ["8", "8"]
    # without it, nothing changes from rev 0.16
    assert 48 not in m.limit(SYM, "buy", "1", "1").tags() and 22 not in m.cancel("a", SYM, "buy").tags()


def test_market_ids_in_a_market_data_request():
    req = m.market_data_request([SYM, "eth_usdt"], 1, market_ids={SYM: MID})
    group = list(req.fields[req.tags().index(146):])
    assert group == [(146, "2"), (55, SYM), (48, MID), (22, "8"), (55, "eth_usdt")]
    with pytest.raises(ValueError, match="market_ids: keyed by symbols of the request"):
        m.market_data_request(SYM, 1, market_ids={"eth_usdt": MID})


@pytest.mark.parametrize("bad", ["0x12", MID[2:], "0x" + "zz" * 32, MID + "0", "btc_usdt"])
def test_a_malformed_market_id_is_refused(bad):
    with pytest.raises(ValueError, match="market_id: 0x and 64 hex digits"):
        m.limit(SYM, "buy", "1", "1", market_id=bad)


def test_a_market_must_be_named():
    with pytest.raises(ValueError, match="name the market"):
        m.limit(None, "buy", "1", "1")
    with pytest.raises(ValueError, match="name the market"):
        m.cancel("a", None, "buy")


def test_oco_sell_tp_up_sl_down():
    req = m.oco(SYM, "sell", "0.01", take_profit=m.Leg(stop_px="72000", price="71990"),
                stop_loss=m.Leg(stop_px="60000"))
    assert req.msg_type == "E"
    tags = req.tags()
    assert tags[:5] == [66, 394, 1385, 68, 73]
    assert req.get(394) == "3" and req.get(1385) == "1" and req.get(68) == "2" and req.get(73) == "2"
    assert req.all(67) == ["1", "2"]
    assert req.all(40) == ["4", "3"]
    assert req.all(1109) == ["U", "D"]
    assert req.all(99) == ["72000", "60000"]
    assert req.all(44) == ["71990"]
    assert req.all(38) == ["0.01", "0.01"] and req.all(54) == ["2", "2"] and req.all(55) == [SYM, SYM]
    ids = [req.get(66)] + req.all(11)
    assert len(set(ids)) == 3


def test_oco_buy_tp_down_sl_up():
    req = m.oco(SYM, "buy", "0.01", take_profit=m.Leg(stop_px="60000"), stop_loss=m.Leg(stop_px="72000"))
    assert req.all(1109) == ["D", "U"]
    with pytest.raises(ValueError):
        m.oco(SYM, "buy", "0.01", m.Leg("1", cl_ord_id="x"), m.Leg("2", cl_ord_id="x"))


def test_cl_ord_id_is_uuid_v7_and_fits():
    ids = [m.new_cl_ord_id() for _ in range(200)]
    assert len(set(ids)) == 200
    for value in ids:
        u = uuid.UUID(value)
        assert len(value) == 36 and u.version == 7 and u.variant == uuid.RFC_4122
    with pytest.raises(ValueError):
        m.limit(SYM, "buy", "1", "1", cl_ord_id="x" * 37)


def test_decimals():
    assert m.decimal_text("0.0100") == "0.0100"
    assert m.decimal_text(Decimal("1E+2")) == "100"
    assert m.decimal_text(5) == "5"
    with pytest.raises(TypeError):
        m.decimal_text(0.1)
    for bad in ("abc", "-1", "0", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            m.decimal_text(bad)


def test_market_data_request_subscribe():
    req = m.market_data_request([SYM, "eth_usdt"], depth=10, md_req_id="md-1")
    assert req.msg_type == "V"
    assert list(req.fields) == [(262, "md-1"), (263, "1"), (264, "10"), (265, "1"), (266, "Y"), (267, "3"),
                                (269, "0"), (269, "1"), (269, "2"), (146, "2"), (55, SYM), (55, "eth_usdt")]
    # the spec's example (5.13)
    assert m.describe(m.market_data_request(SYM, 10, md_req_id="md-1")).replace(" ", "|") == \
        "35=V|262=md-1|263=1|264=10|265=1|266=Y|267=3|269=0|269=1|269=2|146=1|55=btc_usdt"


def test_market_data_request_snapshot_depth_and_types():
    req = m.market_data_request(SYM, depth=0, entry_types=["bid", "offer"], subscription="snapshot")
    f = fields(req)
    assert f[263] == "0" and f[264] == "0" and 265 not in f and f[266] == "Y"   # 0: 500 levels; no 265 on 263 = 0
    assert req.all(269) == ["0", "1"] and f[267] == "2"
    assert m.market_data_request(SYM, 1, m.TRADE).all(269) == ["2"]
    assert m.market_data_request(SYM, 500).get(264) == "500"
    assert uuid.UUID(req.get(262)).version == 7


@pytest.mark.parametrize("bad", [
    dict(depth=501), dict(depth=-1), dict(depth="10"), dict(depth=True),
    dict(entry_types=["4"]), dict(entry_types=["7"]), dict(entry_types=["8"]), dict(entry_types=["B"]),  # statistics
    dict(entry_types=["bid", "0"]), dict(entry_types=[]),
    dict(subscription=m.UNSUBSCRIBE), dict(subscription="5"),
    dict(symbols=[]), dict(symbols=[SYM, SYM]), dict(symbols=[" btc_usdt"]),
    dict(md_req_id="x" * 37), dict(md_req_id="has space"),
    dict(md_req_id="md-1", live={"md-1"}),                                    # MDReqID in use: Y 281 = 1
    dict(live={f"md-{i}" for i in range(m.MAX_SUBSCRIPTIONS)}),                # a 21st: Y 281 = 2
])
def test_market_data_request_refusals(bad):
    kw = dict(symbols=SYM)
    kw.update(bad)
    with pytest.raises(ValueError):
        m.market_data_request(**kw)


def test_market_data_request_limits_count_live_subscriptions_only():
    live = {f"md-{i}" for i in range(m.MAX_SUBSCRIPTIONS - 1)}
    assert m.market_data_request(SYM, live=live).get(263) == "1"              # the 20th
    full = live | {"md-x"}
    assert m.market_data_request(SYM, subscription=m.SNAPSHOT, live=full).get(263) == "0"  # a snapshot is not one


def test_market_data_unsubscribe():
    sub = m.market_data_request([SYM, "eth_usdt"], depth=5, entry_types=["bid", "trade"], md_req_id="md-7")
    req = m.market_data_unsubscribe(sub)
    assert req.msg_type == "V"
    assert list(req.fields) == [(262, "md-7"), (263, "2"), (264, "5"), (266, "Y"), (267, "2"), (269, "0"),
                                (269, "2"), (146, "2"), (55, SYM), (55, "eth_usdt")]
    with pytest.raises(ValueError):
        m.market_data_unsubscribe(m.market_data_request(SYM, subscription=m.SNAPSHOT))
    with pytest.raises(ValueError):
        m.market_data_unsubscribe(m.asset_list(SYM))


@pytest.mark.parametrize("req", [
    m.limit(SYM, "buy", "1", "1", post_only=True, tp=m.Template("2", "2", "U"), sl=m.Template("1", "1", "D")),
    m.stop_limit(SYM, "sell", "1", "1", "1", direction="D"),
    m.cancel("a", SYM, "buy", order_id="0x00"),
    m.replace("a", SYM, "buy", "1", m.STOP_LIMIT, price="1", stop_px="1", order_id="0x00"),
    m.order_status("a", SYM, "buy", order_id="0x00"),
    m.mass_status(symbol=SYM, side="buy", order_type_filter="0"),
    m.mass_cancel(SYM, "2"),
    m.asset_list(SYM),
    m.oco(SYM, "sell", "1", m.Leg("2", "2", tif=m.GTC, post_only=True), m.Leg("1", tif=m.IOC)),
    m.market_data_request([SYM, "eth_usdt"], 10),
    m.limit(None, "buy", "1", "1", market_id=MID),
    m.cancel("a", SYM, "buy", market_id=MID),
    m.replace("a", SYM, "buy", "1", price="1", market_id=MID),
    m.mass_status(symbol=SYM, market_id=MID),
    m.mass_cancel(market_id=MID),
    m.asset_list(SYM, market_id=MID),
    m.oco(SYM, "sell", "1", m.Leg("2"), m.Leg("1"), market_id=MID),
    m.market_data_request([SYM, "eth_usdt"], 10, market_ids={SYM: MID}),
], ids=lambda r: r.msg_type)
def test_every_tag_is_defined_for_its_message_in_the_gateway_dictionary(req):
    allowed = NAMES.message_fields[req.msg_type]
    assert set(req.tags()) <= allowed, set(req.tags()) - allowed
