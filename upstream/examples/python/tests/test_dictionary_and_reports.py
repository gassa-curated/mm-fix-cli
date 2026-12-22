"""The gateway's dictionary loads (in QuickFIX too), builders become valid QuickFIX messages,
and received reports print readably."""

import pytest

from curated_fix import dictionary
from curated_fix import messages as m
from curated_fix.report import Message, format_message, redact

NAMES = dictionary.load()
SOH = "\x01"
MID = "0x" + "1234" + "00" * 28 + "abcd"


def raw(pairs):
    return SOH.join(f"{t}={v}" for t, v in pairs) + SOH


def test_custom_tags_are_in_the_dictionary():
    for tag, name in {21000: "CancelOnDisconnect", 21010: "TriggeredPrice", 21013: "StopOrderID",
                      21017: "CloseReason", 21020: "TpOrdType", 21027: "SlPx", 21030: "OrderTypeFilter",
                      1109: "TriggerPriceDirection", 1385: "ContingencyType", 1386: "ListRejectReason"}.items():
        assert NAMES.name(tag) == name
    assert NAMES.value(150, "F") == "F (TRADE)"
    assert NAMES.message("AF") == "OrderMassStatusRequest"
    assert 21000 in NAMES.message_fields["A"]
    assert {1109, 21020, 21027} <= NAMES.message_fields["D"]
    assert {21010, 21017, 636, 1385} <= NAMES.message_fields["8"]


quickfix = pytest.importorskip("quickfix")


@pytest.fixture(scope="module")
def dd():
    return quickfix.DataDictionary(str(dictionary.DEFAULT_PATH))


@pytest.mark.parametrize("req", [
    m.limit("btc_usdt", "buy", "0.01", "65000", post_only=True,
            tp=m.Template("67000", "66990"), sl=m.Template("63000")),
    m.stop_market("btc_usdt", "sell", "0.01", "60000", direction="D"),
    m.cancel("q-1", "btc_usdt", "buy"),
    m.replace("q-1", "btc_usdt", "buy", "0.02", price="1"),
    m.order_status("q-1", "btc_usdt", "buy"),
    m.mass_status(order_type_filter="1"),
    m.mass_cancel(order_type_filter="2"),
    m.asset_list(),
    m.oco("btc_usdt", "sell", "0.01", m.Leg("72000", "71990"), m.Leg("60000")),
    m.market_data_request(["btc_usdt", "eth_usdt"], 10),
    m.market_data_request("btc_usdt", 0, ["trade"], m.SNAPSHOT),
    m.market_data_unsubscribe(m.market_data_request("btc_usdt", 1)),
    # spec rev 0.17: SecurityID (48) and SecurityIDSource (22) = 8 with, or instead of, Symbol
    m.limit("btc_usdt", "buy", "0.01", "65000", market_id=MID),
    m.limit(None, "buy", "0.01", "65000", market_id=MID),
    m.cancel("q-1", None, "buy", market_id=MID),
    m.replace("q-1", "btc_usdt", "buy", "0.02", price="1", market_id=MID),
    m.mass_status(market_id=MID),
    m.mass_cancel("btc_usdt", market_id=MID),
    m.asset_list(market_id=MID),
    m.oco("btc_usdt", "sell", "0.01", m.Leg("72000", "71990"), m.Leg("60000"), market_id=MID),
    m.market_data_request(["btc_usdt", "eth_usdt"], 10, market_ids={"btc_usdt": MID}),
], ids=lambda r: r.msg_type + (f"-263={r.get(263)}" if r.msg_type == "V" else ""))
def test_builders_make_messages_the_dictionary_validates(dd, req):
    from curated_fix.session import to_quickfix
    message = to_quickfix(req, dd, "MM01", "CURATED")
    text = message.toString()
    # What the gateway's QuickFIX checks on receipt: tags defined for the message,
    # required tags present, enum values in range.
    dd.validate(quickfix.Message(text, dd, True))
    for tag, value in req.fields:
        assert f"{SOH}{tag}={value}{SOH}" in text


@pytest.mark.parametrize("extra, error", [
    ((21030, "1"), "TagNotDefinedForMessage"),
    ((1109, "X"), "IncorrectTagValue"),
])
def test_the_dictionary_check_catches_mistakes(dd, extra, error):
    from curated_fix.session import to_quickfix
    req = m.Request("D", m.limit("btc_usdt", "buy", "1", "1").fields + (extra,))
    with pytest.raises(Exception) as caught:
        dd.validate(to_quickfix(req, dd, "MM01", "CURATED"))
    assert type(caught.value).__name__ == error


def test_oco_group_survives_quickfix(dd):
    from curated_fix.session import to_quickfix
    req = m.oco("btc_usdt", "buy", "0.01", m.Leg("60000"), m.Leg("72000", "72010"))
    message = to_quickfix(req, dd, "MM01", "CURATED")
    assert message.groupCount(73) == 2
    leg = quickfix.Group(73, 11)
    message.getGroup(2, leg)
    assert leg.getField(1109) == "U" and leg.getField(40) == "4" and leg.getField(44) == "72010"


def test_execution_report_line():
    text = raw([(8, "FIX.4.4"), (9, "1"), (35, "8"), (34, "14"), (49, "CURATED"), (52, "20261207-07:23:00.915"),
                (56, "MM1"), (6, "100"), (11, "84f9"), (12, "0.002"), (13, "3"), (14, "0.01"), (17, "383"),
                (31, "100"), (32, "0.01"), (37, "0x6d34"), (38, "0.03"), (39, "1"), (40, "2"), (44, "101"),
                (54, "1"), (55, "btc_usdt"), (59, "1"), (60, "20261207-07:23:00.900"), (150, "F"),
                (151, "0.02"), (479, "USDT"), (851, "2"), (21017, "x"), (10, "000")])
    line = format_message(Message(text), NAMES)
    assert line.startswith("ExecutionReport (8)  ExecType=F (TRADE) OrdStatus=1 (PARTIALLY_FILLED) ClOrdID=84f9")
    for part in ["OrderID=0x6d34", "LastQty=0.01", "LastPx=100", "CumQty=0.01", "LeavesQty=0.02", "AvgPx=100",
                 "Commission=0.002", "CommCurrency=USDT", "LastLiquidityInd=2 (", "CloseReason=x", "ExecID=383"]:
        assert part in line
    assert "SenderCompID" not in line and "CheckSum" not in line


def test_stop_trigger_report_names_custom_tags():
    text = raw([(35, "8"), (150, "D"), (39, "0"), (11, "q"), (37, "0x1"), (636, "Y"), (21010, "104"),
                (21011, "20261207-07:23:00.000"), (21012, "0x2"), (378, "99")])
    line = format_message(Message(text), NAMES)
    assert "ExecType=D (RESTATED)" in line and "WorkingIndicator=Y" in line
    assert "TriggeredPrice=104" in line and "TriggeredOrderID=0x2" in line


def test_list_status_and_asset_list_lines():
    n = raw([(35, "N"), (66, "L1"), (1385, "1"), (21016, "0x9"), (429, "4"), (82, "1"), (431, "3"), (83, "1"),
             (68, "2"), (73, "2"), (11, "a"), (14, "0"), (39, "A"), (11, "b"), (14, "0"), (39, "A")])
    line = format_message(Message(n), NAMES)
    assert "ListStatus (N)" in line and "ListOrderStatus=3 (EXECUTING)" in line and "[ClOrdID=b" in line
    y = raw([(35, "y"), (320, "r"), (322, "s"), (560, "0"), (393, "1"), (146, "1"), (55, "btc_usdt"),
             (15, "USDT"), (561, "0.0001"), (21002, "0.01")])
    msg = Message(y)
    assert msg.groups(146, 55) == [{55: "btc_usdt", 15: "USDT", 561: "0.0001", 21002: "0.01"}]
    assert "TickSize=0.01" in format_message(msg, NAMES)


def test_lines_show_the_market_id_next_to_the_symbol():
    # ExecutionReport: Symbol with the market id (SecurityID 48), shortened; 22 = 8 left out
    er = raw([(35, "8"), (150, "0"), (39, "0"), (11, "q"), (37, "0x1"), (55, "btc_usdt"), (21009, "0"), (48, MID),
              (22, "8"), (54, "1")])
    line = format_message(Message(er), NAMES)
    assert "Symbol=btc_usdt (market 0x1234…abcd)" in line and "MarketType=0" in line
    assert "SecurityID" not in line
    # a refused order's report echoing another SecurityIDSource shows it
    refused = raw([(35, "8"), (150, "8"), (39, "8"), (55, "btc_usdt"), (48, MID), (22, "4"), (58, "x")])
    assert "SecurityIDSource=4" in format_message(Message(refused), NAMES)
    # SecurityList entries
    y = raw([(35, "y"), (320, "r"), (322, "s"), (560, "0"), (146, "2"), (55, "btc_usdt"), (21009, "0"), (48, MID),
             (22, "8"), (21002, "0.01"), (55, "eth_usdt"), (21009, "0"), (48, "0x" + "ee" * 32), (22, "8")])
    line = format_message(Message(y), NAMES)
    assert "[Symbol=btc_usdt (market 0x1234…abcd) MarketType=0 TickSize=0.01]" in line
    assert "[Symbol=eth_usdt (market 0xeeee…eeee) MarketType=0]" in line
    # OrderMassCancelReport
    r = raw([(35, "r"), (11, "q"), (37, "mc-1"), (530, "1"), (531, "1"), (55, "btc_usdt"), (21009, "0"), (48, MID),
             (22, "8")])
    assert "Symbol=btc_usdt (market 0x1234…abcd)" in format_message(Message(r), NAMES)
    # a request we send: as sent
    d = raw([(35, "D"), (11, "q"), (55, "btc_usdt"), (48, MID), (22, "8")])
    assert f"Symbol=btc_usdt SecurityID={MID} SecurityIDSource=8" in format_message(Message(d), NAMES)


def test_logs_hide_the_signature():
    text = raw([(35, "A"), (95, "88"), (96, "c2lnbmF0dXJl"), (553, "ab" * 32)])
    assert "c2lnbmF0dXJl" not in redact(text) and "96=<signature>" in redact(text)
