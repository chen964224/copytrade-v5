"""Reference strategy - deliberately dumb, deliberately conservative.

Rules:
  * entry: 1 contract, limit at the upstream signal price (rounded down to a
    legal tick, so the order never pays more than the signal);
  * no repricing / no chasing;
  * exit: sell the tracked quantity of the exact OCC the signal named,
    bound to that cycle.  Partial-exit ratios are NOT implemented - a signal
    that carries a ratio is refused rather than guessed.

Replace this file (or add a class next to it) to implement your own strategy.
"""
from __future__ import annotations

from decimal import Decimal

from ..models import Quote, Signal
from ..occ import tick_round
from . import ExitLeg, StrategyContext


class ExampleFixedOne:
    name = "example_fixed_one"

    def __init__(self, qty: int = 1):
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError("qty must be a positive integer")
        self.qty = qty

    def entry_qty(self, signal: Signal, ctx: StrategyContext) -> int:
        return self.qty

    def entry_limit(self, signal: Signal, quote: Quote, ctx: StrategyContext) -> Decimal:
        # Down to the tick: never cross the upstream price.
        return tick_round(signal.price, up=False, occ=signal.occ)

    def reprice(self, signal: Signal, quote: Quote, *, filled: int,
                last_price: Decimal, attempt: int,
                ctx: StrategyContext) -> Decimal | None:
        return None

    def exit_legs(self, signal: Signal, ctx: StrategyContext) -> list[ExitLeg]:
        if signal.ratio is not None and signal.ratio < 1:
            # No ratio support in the reference strategy: refuse, do not guess.
            return []
        legs: list[ExitLeg] = []
        for cycle in ctx.cycles():
            if cycle.occ != signal.occ or cycle.status != "OPEN":
                continue
            # ``filled_qty`` is the live tracked holding (sells decrement it).
            held = ctx.position(cycle.occ)
            qty = min(cycle.filled_qty, held)
            if qty > 0:
                legs.append(ExitLeg(occ=cycle.occ, qty=qty, cycle_id=cycle.cycle_id))
        return legs
