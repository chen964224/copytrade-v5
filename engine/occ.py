"""OCC option symbol helpers and price-tick rules.

These are exchange rules, not trading strategy: any strategy needs them.
"""
from __future__ import annotations

import re
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

_OCC_RE = re.compile(
    r"^(?:(?P<market>[A-Z]{2})\.)?"
    r"(?P<root>[A-Z]{1,6})"
    r"(?P<date>\d{6})"
    r"(?P<right>[CP])"
    r"(?P<strike>\d{4,8})$"
)

# Underlyings whose options are quoted in pennies at/above $3.
PENNY_UNDERLYINGS = frozenset({
    "SPY", "QQQ", "IWM", "DIA", "SPX", "SPXW", "XSP", "NDX", "RUT", "VIX",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "TSLA",
})


class OccError(ValueError):
    pass


def parse_occ(code: str) -> dict:
    """Parse ``US.AAPL261120C200000`` into its parts.

    Returns dict(market, root, date, right, strike). Raises OccError on any
    malformed input - malformed symbols must never reach an order request.
    """
    if not isinstance(code, str):
        raise OccError("occ must be a string")
    m = _OCC_RE.match(code.strip().upper())
    if not m:
        raise OccError(f"malformed OCC symbol: {code!r}")
    # Futu-style symbols omit leading zeros: 200000 -> 200.000, 5500 -> 5.500.
    strike = Decimal(m.group("strike")) / Decimal(1000)
    if strike <= 0:
        raise OccError(f"non-positive strike: {code!r}")
    return {
        "market": m.group("market") or "US",
        "root": m.group("root"),
        "date": m.group("date"),
        "right": m.group("right"),
        "strike": strike,
    }


def option_tick(price, occ: str | None = None) -> Decimal:
    """Legal minimum price increment for a US equity option.

    Below $3.00 the tick is $0.05.  At/above $3.00 it is $0.01 for penny
    classes and $0.05 otherwise.  Unknown underlyings fall back to $0.05,
    which is conservative (never produces an illegal price).
    """
    value = Decimal(str(price))
    if not value.is_finite() or value < 0:
        raise ValueError(f"invalid price: {price!r}")
    if value < Decimal("3"):
        return Decimal("0.05")
    root = None
    if occ:
        try:
            root = parse_occ(occ)["root"]
        except OccError:
            root = None
    if root in PENNY_UNDERLYINGS:
        return Decimal("0.01")
    return Decimal("0.05")


def tick_round(price, *, up: bool = True, step=None, occ: str | None = None) -> Decimal:
    """Round *price* to the nearest legal tick (ceil when ``up``)."""
    value = Decimal(str(price))
    if not value.is_finite():
        raise ValueError(f"invalid price: {price!r}")
    inc = Decimal(str(step)) if step is not None else option_tick(value, occ)
    mode = ROUND_CEILING if up else ROUND_FLOOR
    return (value / inc).to_integral_value(rounding=mode) * inc
