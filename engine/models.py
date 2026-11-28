"""Core data models.  Validation lives here so bad input never reaches a broker."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from decimal import Decimal
from typing import Any

from .occ import OccError, parse_occ


class SignalError(ValueError):
    pass


def _dec(value, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise SignalError(f"{name} missing")
    try:
        out = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise SignalError(f"{name} is not a number: {value!r}") from exc
    if not out.is_finite() or out <= 0:
        raise SignalError(f"{name} must be positive and finite: {value!r}")
    return out


def _int(value, name: str) -> int:
    if isinstance(value, bool) or value is None:
        raise SignalError(f"{name} missing")
    try:
        out = int(value)
    except Exception as exc:  # noqa: BLE001
        raise SignalError(f"{name} is not an integer: {value!r}") from exc
    if out <= 0:
        raise SignalError(f"{name} must be positive: {value!r}")
    return out


OPEN_ACTIONS = frozenset({"OPEN", "BTO", "BUY"})
EXIT_ACTIONS = frozenset({"STOP", "OUT", "STC", "SELL"})


@dataclass(frozen=True)
class Signal:
    """One upstream copy-trading signal.

    ``message_id`` must be stable across restarts: every order key is derived
    from it, which is what makes retries idempotent.
    """

    action: str
    occ: str
    message_id: str
    qty: int | None = None
    price: Decimal | None = None
    ts: float = field(default_factory=time.time)
    raw: str = ""
    ratio: Decimal | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Signal":
        if not isinstance(data, dict):
            raise SignalError("signal must be an object")
        action = str(data.get("action") or "").strip().upper()
        if action not in OPEN_ACTIONS | EXIT_ACTIONS:
            raise SignalError(f"unknown action: {data.get('action')!r}")
        occ = str(data.get("occ") or "").strip().upper()
        try:
            parse_occ(occ)  # raises on malformed
        except OccError as exc:
            raise SignalError(str(exc)) from exc
        message_id = str(data.get("message_id") or "").strip()
        if not message_id:
            raise SignalError("message_id missing")
        qty = _int(data["qty"], "qty") if action in OPEN_ACTIONS else data.get("qty")
        price = _dec(data["price"], "price") if action in OPEN_ACTIONS else data.get("price")
        ratio = data.get("ratio")
        ratio = _dec(ratio, "ratio") if ratio is not None else None
        return cls(action=action, occ=occ, message_id=message_id, qty=qty,
                   price=Decimal(str(price)) if price is not None else None,
                   ts=float(data.get("ts") or time.time()),
                   raw=str(data.get("raw") or ""), ratio=ratio)

    @property
    def is_open(self) -> bool:
        return self.action in OPEN_ACTIONS

    def to_dict(self) -> dict:
        out = asdict(self)
        out["price"] = str(self.price) if self.price is not None else None
        out["ratio"] = str(self.ratio) if self.ratio is not None else None
        return out


@dataclass(frozen=True)
class Quote:
    occ: str
    bid: Decimal
    ask: Decimal
    ask_size: int | None = None
    ts: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Quote":
        if not isinstance(data, dict):
            raise SignalError("quote must be an object")
        bid = _dec(data.get("bid"), "bid")
        ask = _dec(data.get("ask"), "ask")
        if ask < bid:
            raise SignalError(f"crossed quote: bid={bid} ask={ask}")
        size = data.get("ask_size")
        if size is not None:
            size = int(size)
            if size < 0:
                raise SignalError("ask_size must be >= 0")
        return cls(occ=str(data.get("occ") or ""), bid=bid, ask=ask, ask_size=size,
                   ts=float(data.get("ts") or time.time()))

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


@dataclass
class Cycle:
    """One upstream signal tracked to completion (entry -> exit)."""

    cycle_id: str
    occ: str
    message_id: str
    target_qty: int
    filled_qty: int = 0
    status: str = "PENDING"          # PENDING / OPEN / CLOSED / STOPPED
    entry_price: str | None = None
    exit_price: str | None = None
    opened_ts: float = field(default_factory=time.time)
    closed_ts: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Cycle":
        return cls(**data)


@dataclass
class Order:
    coid: str
    occ: str
    side: str                        # BUY / SELL
    qty: int
    price: str
    status: str = "SUBMITTED"
    broker_order_id: str | None = None
    dealt_qty: int = 0
    cycle_id: str | None = None
    generation: int = 0
    created_ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Order":
        return cls(**data)
