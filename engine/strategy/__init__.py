"""Strategy interfaces.

The engine never decides *what* to trade: it only guarantees that decisions
are executed exactly once, with valid prices, and that exits never spill
outside the contract the upstream signal named.

Implement these four hooks to build your own copy-trading strategy.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, Sequence

from ..models import Cycle, Quote, Signal


@dataclass(frozen=True)
class ExitLeg:
    """One sell request.  ``cycle_id`` binds it to the entry it closes."""

    occ: str
    qty: int
    cycle_id: str


class StrategyContext(Protocol):
    """Read-only view the engine hands to a strategy."""

    def cycles(self) -> Sequence[Cycle]: ...
    def position(self, occ: str) -> int: ...
    def now(self) -> float: ...


class Strategy(Protocol):
    """All four hooks are required; the engine fails closed on exceptions."""

    name: str

    def entry_qty(self, signal: Signal, ctx: StrategyContext) -> int:
        """Contracts to buy.  Returning <= 0 skips the signal (no order)."""
        ...

    def entry_limit(self, signal: Signal, quote: Quote, ctx: StrategyContext) -> Decimal:
        """First limit price.  Raising aborts the entry (nothing is sent)."""
        ...

    def reprice(self, signal: Signal, quote: Quote, *, filled: int,
                last_price: Decimal, attempt: int,
                ctx: StrategyContext) -> Decimal | None:
        """New limit price for the unfilled remainder, or None to hold.

        Only called after the previous order is confirmed dead.  The engine
        always sends the replacement under a fresh idempotency generation.
        """
        ...

    def exit_legs(self, signal: Signal, ctx: StrategyContext) -> list[ExitLeg]:
        """Exact contracts to sell.  Returning [] means "refuse", never "all"."""
        ...


def load(name: str, **kwargs) -> Strategy:
    """Load a strategy by short name.  Extend this registry for your own."""
    from .example import ExampleFixedOne

    registry = {"example_fixed_one": ExampleFixedOne}
    try:
        cls = registry[name]
    except KeyError as exc:
        raise ValueError(f"unknown strategy: {name!r}") from exc
    return cls(**kwargs)
