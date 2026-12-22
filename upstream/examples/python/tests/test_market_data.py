"""The local order book (curated_fix.book) applies W and X as spec 4.9, 5.14 and 5.15 say, and
market data prints readably."""

from decimal import Decimal as D

import pytest

from curated_fix import dictionary
from curated_fix.book import BID, OFFER, Book, BookError, entries
from curated_fix.report import Message, format_message

NAMES = dictionary.load()
SOH = "\x01"
SYM = "btc_usdt"


def msg(text):
    """A message from the spec's ``|``-separated notation."""
    return Message(text.replace("|", SOH) + SOH)


# The spec's examples (5.14, 5.15).
W = ("35=W|262=md-1|55=btc_usdt|21032=841|268=3|269=0|270=64999.5|271=0.42|290=1|269=1|270=65000.25|271=0.13|"
     "290=1|269=2|270=65000|271=0.004|272=20261201|273=08:00:00.123|274=0|21001=1|21031=7351-1-0")
X = ("35=X|262=md-1|268=2|279=2|269=1|55=btc_usdt|270=65000.25|21032=842|279=1|269=0|55=btc_usdt|270=64999.5|"
     "271=0.38|21032=842")


def snapshot(seq, bids=(), offers=(), symbol=SYM, trade=None):
    parts = [f"35=W|262=md-1|55={symbol}"] + ([f"21032={seq}"] if seq is not None else [])
    items = [f"269=0|270={p}|271={s}|290={i}" for i, (p, s) in enumerate(bids, 1)]
    items += [f"269=1|270={p}|271={s}|290={i}" for i, (p, s) in enumerate(offers, 1)]
    if trade:
        items.append(f"269=2|270={trade[0]}|271={trade[1]}|21001={trade[2]}|21031={trade[3]}")
    return msg("|".join(parts + [f"268={len(items)}"] + items))


def change(seq, *items, symbol=SYM):
    """items: (action, type, price, size or None)."""
    body = []
    for action, kind, px, size in items:
        body.append(f"279={action}|269={kind}|55={symbol}|270={px}" + (f"|271={size}" if size else "")
                    + (f"|21032={seq}" if kind in "01" else ""))
    return msg("|".join([f"35=X|262=md-1|268={len(items)}"] + body))


def test_the_specs_snapshot_and_change():
    book = Book(SYM, depth=10)
    trades = book.apply(msg(W))
    assert book.book_seq == 841 and book.snapshots == 1
    assert book.levels(BID) == [(D("64999.5"), D("0.42"))] and book.levels(OFFER) == [(D("65000.25"), D("0.13"))]
    (t,) = trades
    assert (t.price, t.size, t.aggressor_side, t.trade_id, t.in_snapshot) == (D("65000"), D("0.004"), "1",
                                                                              "7351-1-0", True)
    assert t.aggressor == "buyer" and t.time == "20261201 08:00:00.123" and book.last_trade == t
    assert book.apply(msg(X)) == []
    assert book.book_seq == 842 and book.changes == 1
    assert book.levels(BID) == [(D("64999.5"), D("0.38"))]
    assert book.levels(OFFER) == [] and book.best_offer is None and book.best_bid == (D("64999.5"), D("0.38"))


def test_new_change_delete_and_order():
    book = Book(SYM)
    book.apply(snapshot(10, bids=[("100", "1"), ("99", "2")], offers=[("101", "1"), ("102", "2")]))
    book.apply(change(11, ("0", "0", "100.5", "3"), ("1", "1", "102", "5")))
    book.apply(change(12, ("2", "0", "99", None), ("2", "1", "101", None)))
    assert book.levels(BID) == [(D("100.5"), D("3")), (D("100"), D("1"))]
    assert book.levels(OFFER) == [(D("102"), D("5"))]
    assert book.book_seq == 12
    # the same price written differently is the same level
    book.apply(change(13, ("1", "0", "100.50", "4")))
    assert book.levels(BID, 1) == [(D("100.5"), D("4"))]


def test_a_new_level_past_the_depth_is_trimmed():
    book = Book(SYM, depth=2)
    book.apply(snapshot(1, bids=[("100", "1"), ("99", "1"), ("98", "1")], offers=[("101", "1")]))
    assert [p for p, _ in book.levels(BID)] == [D("100"), D("99")]    # a W deeper than the depth
    book.apply(change(2, ("0", "0", "100.5", "1")))                    # no Delete for 99 came with it
    assert [p for p, _ in book.levels(BID)] == [D("100.5"), D("100")]
    book.apply(change(3, ("2", "0", "100", None), ("0", "0", "99.5", "2")))  # Deletes first, as the gateway sends
    assert [p for p, _ in book.levels(BID)] == [D("100.5"), D("99.5")]
    assert Book(SYM, depth=0).depth == 500


def test_a_fresh_snapshot_replaces_the_book():
    book = Book(SYM)
    book.apply(snapshot(10, bids=[("100", "1"), ("99", "2")], offers=[("101", "1")]))
    book.apply(change(11, ("0", "0", "98", "1")))
    # a gap in the gateway's feed: it reloads the book and sends a W; nothing of the old book stays
    book.apply(snapshot(20, bids=[("97", "5")], offers=[("103", "1"), ("104", "2")]))
    assert book.levels(BID) == [(D("97"), D("5"))]
    assert book.levels(OFFER) == [(D("103"), D("1")), (D("104"), D("2"))]
    assert book.book_seq == 20 and book.snapshots == 2
    book.apply(change(21, ("2", "1", "103", None)))
    assert book.best_offer == (D("104"), D("2"))


def test_a_snapshot_without_levels_empties_the_book_until_the_full_one():
    book = Book(SYM)
    book.apply(snapshot(10, bids=[("100", "1")], offers=[("101", "1")]))
    book.apply(snapshot(None, trade=("100.5", "1", "2", "9-0-0")))     # the book is not available
    assert book.empty and book.book_seq is None
    assert book.last_trade.trade_id == "9-0-0" and book.last_trade.aggressor == "seller"
    book.apply(snapshot(30, bids=[("100", "2")], offers=[("101", "3")]))
    assert not book.empty and book.book_seq == 30
    book.apply(change(31, ("1", "0", "100", "1")))
    assert book.best_bid == (D("100"), D("1"))


def test_trades_and_other_symbols():
    book = Book(SYM)
    book.apply(snapshot(10, bids=[("100", "1")], offers=[("101", "1")]))
    x = msg("35=X|262=md-1|268=2|279=0|269=2|55=btc_usdt|270=101|271=0.5|272=20261201|273=08:00:01.000|274=0|"
            "21001=1|21031=7351-2-0|279=1|269=1|55=eth_usdt|270=3200|271=1|21032=5")
    (t,) = book.apply(x)
    assert (t.price, t.size, t.aggressor, t.trade_id, t.tick_direction, t.in_snapshot) == \
        (D("101"), D("0.5"), "buyer", "7351-2-0", "0", False)
    assert book.book_seq == 10                                          # a trade has no BookSeq
    assert book.levels(OFFER) == [(D("101"), D("1"))]                   # eth_usdt's entry is not this book's
    assert book.apply(snapshot(7, bids=[("1", "1")], symbol="eth_usdt")) == [] and book.book_seq == 10


def test_changes_that_do_not_fit():
    book = Book(SYM)
    with pytest.raises(BookError, match="before the first snapshot"):
        book.apply(change(1, ("0", "0", "100", "1")))
    book.apply(snapshot(10, bids=[("100", "1")]))
    with pytest.raises(BookError, match="BookSeq 10, not after the book's 10"):
        book.apply(change(10, ("1", "0", "100", "2")))
    with pytest.raises(BookError, match="without MDEntrySize"):
        book.apply(change(11, ("1", "0", "100", None)))


def test_entries_end_at_a_snapshots_trailing_book_seq():
    # QuickFIX puts body fields in tag order: a W's BookSeq can come after its entries
    w = msg("35=W|55=btc_usdt|262=md-1|268=1|269=1|270=101|271=2|290=1|21032=77")
    assert entries(w) == [{269: "1", 270: "101", 271: "2", 290: "1"}]
    book = Book(SYM)
    book.apply(w)
    assert book.book_seq == 77


BTC_ID = "0x" + "b6" * 32
OTHER_ID = "0x" + "0e" * 32


def test_instrument_fields_inside_an_entry_do_not_cut_it():
    # Spec rev 0.17: each X entry names its market by 55, 21009, 48 and 22 = 8, between 269 and 270 (the
    # dictionary's order). 0.16's parser ended the entry at 48 and lost its price and size.
    x = msg(f"35=X|262=md-1|268=2|279=1|269=0|55=btc_usdt|21009=0|48={BTC_ID}|22=8|270=64999.5|271=0.38|21032=842|"
            f"279=0|269=2|55=btc_usdt|21009=0|48={BTC_ID}|22=8|270=65000|271=0.004|272=20261201|"
            "273=08:00:01.000|21001=2|21031=7351-3-0")
    first, second = entries(x)
    assert (first[270], first[271], first[48], first[22], first[21032]) == ("64999.5", "0.38", BTC_ID, "8", "842")
    assert (second[270], second[271], second[21031]) == ("65000", "0.004", "7351-3-0")
    w = msg(f"35=W|262=md-1|55=btc_usdt|21009=0|48={BTC_ID}|22=8|21032=841|268=1|269=0|270=64999.5|271=0.42|290=1")
    book = Book(SYM)
    book.apply(w)
    assert book.market_id == BTC_ID                                     # taken from the W
    (t,) = book.apply(x)
    assert book.levels(BID) == [(D("64999.5"), D("0.38"))] and book.book_seq == 842
    assert (t.price, t.size, t.aggressor, t.market_id) == (D("65000"), D("0.004"), "seller", BTC_ID)
    # SecurityType (167, spec rev 0.15) inside an entry does not cut it either
    old = msg("35=X|262=md-1|268=1|279=1|269=0|55=btc_usdt|167=SPOT|270=64999|271=1|21032=843")
    assert entries(old)[0][271] == "1"


def test_a_book_is_keyed_by_market_id():
    # Two markets with one symbol (another MarketType, or another exchange's list): the market id tells them apart.
    book = Book(SYM, market_id=BTC_ID.upper().replace("0X", "0x"))
    assert book.market_id == BTC_ID
    other = msg(f"35=W|262=md-1|55=btc_usdt|21009=1|48={OTHER_ID}|22=8|21032=5|268=1|269=0|270=1|271=1|290=1")
    assert book.apply(other) == [] and book.snapshots == 0
    book.apply(msg(f"35=W|262=md-1|55=btc_usdt|21009=0|48={BTC_ID}|22=8|21032=10|268=1|269=0|270=100|271=1|290=1"))
    x = msg(f"35=X|262=md-1|268=2|279=1|269=0|55=btc_usdt|21009=1|48={OTHER_ID}|22=8|270=1|271=9|21032=6|"
            f"279=1|269=0|55=btc_usdt|21009=0|48={BTC_ID}|22=8|270=100|271=2|21032=11")
    book.apply(x)
    assert book.levels(BID) == [(D("100"), D("2"))] and book.book_seq == 11


def test_market_data_lines_show_the_market_id():
    w = msg(f"35=W|262=md-1|55=btc_usdt|21009=0|48={BTC_ID}|22=8|21032=841|268=1|269=0|270=64999.5|271=0.42|290=1")
    assert format_message(w, NAMES) == ("MarketDataSnapshotFullRefresh (W)  MDReqID=md-1 Symbol=btc_usdt "
                                        "(market 0xb6b6…b6b6) MarketType=0 BookSeq=841 NoMDEntries=1 "
                                        "[BID 64999.5 x 0.42]")
    x = msg(f"35=X|262=md-1|268=1|279=2|269=1|55=btc_usdt|21009=0|48={BTC_ID}|22=8|270=65000.25|21032=842")
    assert format_message(x, NAMES) == ("MarketDataIncrementalRefresh (X)  MDReqID=md-1 NoMDEntries=1 "
                                        "[DELETE OFFER btc_usdt (market 0xb6b6…b6b6) 65000.25 BookSeq=842]")


def test_book_lines():
    book = Book(SYM)
    book.apply(snapshot(10, bids=[("64999.5", "0.42"), ("64999", "1.2")], offers=[("65000.25", "0.13")]))
    lines = book.lines(5)
    assert lines[0].split() == ["bid", "size", "bid", "|", "offer", "offer", "size"]
    assert lines[1].split() == ["0.42", "64999.5", "|", "65000.25", "0.13"]
    assert lines[2].split() == ["1.2", "64999", "|"]
    assert len(book.lines(1)) == 2


def test_market_data_lines():
    line = format_message(msg(W), NAMES)
    assert line == ("MarketDataSnapshotFullRefresh (W)  MDReqID=md-1 Symbol=btc_usdt BookSeq=841 NoMDEntries=3 "
                    "[BID 64999.5 x 0.42] [OFFER 65000.25 x 0.13] [TRADE 65000 x 0.004 AggressorSide=1 (BUY) "
                    "TradeID=7351-1-0 TickDirection=0 (PLUS_TICK) at 20261201 08:00:00.123]")
    line = format_message(msg(X), NAMES)
    assert line == ("MarketDataIncrementalRefresh (X)  MDReqID=md-1 NoMDEntries=2 "
                    "[DELETE OFFER btc_usdt 65000.25 BookSeq=842] [CHANGE BID btc_usdt 64999.5 x 0.38 BookSeq=842]")
    y = msg("35=Y|262=md-2|281=8|58=MDEntryType 9 not supported")
    assert format_message(y, NAMES) == ("MarketDataRequestReject (Y)  MDReqID=md-2 MDReqRejReason=8 "
                                        "(UNSUPPORTED_MD_ENTRY_TYPE) Text=MDEntryType 9 not supported")


def test_a_deep_snapshot_line_is_cut():
    w = snapshot(5, bids=[(str(100 - i), "1") for i in range(8)], offers=[(str(101 + i), "1") for i in range(6)])
    line = format_message(w, NAMES)
    assert "[BID 96 x 1] (+3 bids) [OFFER 101 x 1]" in line and line.endswith("[OFFER 105 x 1] (+1 offers)")
    assert "(no bids or offers)" in format_message(snapshot(None), NAMES)
