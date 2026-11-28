from decimal import Decimal

import pytest

from engine.occ import OccError, option_tick, parse_occ, tick_round


def test_parse_occ():
    got = parse_occ("US.AAPL261120C200000")
    assert got == {"market": "US", "root": "AAPL", "date": "261120",
                   "right": "C", "strike": Decimal("200")}


def test_parse_occ_without_market_prefix():
    assert parse_occ("SPY261218P500000")["root"] == "SPY"


@pytest.mark.parametrize("bad", ["", "AAPL", "US.AAPL2611C200000",
                                 "US.AAPL261120X200000", "US.AAPL261120C000000"])
def test_parse_occ_rejects_malformed(bad):
    with pytest.raises(OccError):
        parse_occ(bad)


def test_tick_below_three_is_five_cents():
    assert option_tick("2.98", "US.AAPL261120C200000") == Decimal("0.05")


def test_tick_penny_class_above_three():
    assert option_tick("5.64", "US.SPY261204C720000") == Decimal("0.01")


def test_tick_non_penny_above_three_is_five_cents():
    assert option_tick("5.64", "US.IBM261120C265000") == Decimal("0.05")


def test_tick_round_never_overshoots_when_rounding_down():
    assert tick_round("5.64", up=False, occ="US.IBM261120C265000") == Decimal("5.60")
    assert tick_round("5.64", up=True, occ="US.IBM261120C265000") == Decimal("5.65")


def test_tick_round_penny():
    assert tick_round("5.643", up=False, occ="US.SPY261204C720000") == Decimal("5.64")
