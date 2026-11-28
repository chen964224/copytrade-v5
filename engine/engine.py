"""Engine core: execute strategy decisions exactly once, fail closed.

Guarantees the skeleton provides (and that any strategy inherits):
  * every order carries a deterministic idempotency key and a durable claim,
    so a restart or a retry can never double-send;
  * a replacement order (reprice) is only sent after the previous order is
    confirmed dead, and uses a NEW key generation;
  * exits sell only what the strategy names, capped by the live position and
    by the tracked cycle; an empty leg list means "do nothing", never "sell all".
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from decimal import Decimal

from .broker import LIVE, Broker, BrokerError
from .idempotency import ClaimKind, DurableIdempotencyStore
from .models import Cycle, Signal, SignalError
from .store import StateStore
from .strategy import Strategy


class EngineError(RuntimeError):
    pass


@dataclass
class Ctx:
    store: StateStore
    _positions: dict[str, int]

    def cycles(self):
        return [c for c in self.store.cycles() if c.status == "OPEN"]

    def position(self, occ: str) -> int:
        return int(self._positions.get(occ, 0))

    def now(self) -> float:
        return time.time()


class Engine:
    def __init__(self, cfg: dict, broker: Broker, strategy: Strategy,
                 store: StateStore, idem: DurableIdempotencyStore):
        self.cfg = cfg
        self.broker = broker
        self.strategy = strategy
        self.store = store
        self.idem = idem
        self.account = str(cfg.get("account") or "default")
        self.max_qty = int(cfg.get("max_order_qty", 10))
        self.max_reprices = int(cfg.get("max_reprices", 0))

    # ---------------------------------------------------------------- keys
    def order_key(self, message_id: str, occ: str, side: str, cycle_id: str,
                  generation: int) -> str:
        raw = "|".join((self.strategy.name, self.account, message_id, occ,
                        side, cycle_id, str(generation)))
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    # ------------------------------------------------------------- entries
    def handle_signal(self, sig: Signal) -> dict:
        if sig.is_open:
            return self._open(sig)
        return self._exit(sig)

    def _open(self, sig: Signal) -> dict:
        cycle_id = f"{sig.message_id}:{sig.occ}"
        existing = self.store.get_cycle(cycle_id)
        if existing is not None:
            return {"ok": True, "duplicate": True, "cycle_id": cycle_id,
                    "status": existing.status}

        ctx = Ctx(self.store, self.broker.positions())
        try:
            qty = int(self.strategy.entry_qty(sig, ctx))
        except Exception as exc:  # noqa: BLE001 - strategy bugs must not order
            self.store.log_event("strategy_error", phase="entry_qty",
                                 cycle_id=cycle_id, error=str(exc)[:200])
            return {"ok": False, "blocked": "strategy_error", "cycle_id": cycle_id}
        if qty <= 0:
            self.store.log_event("entry_skipped", cycle_id=cycle_id, reason="qty<=0")
            return {"ok": True, "skipped": "qty<=0", "cycle_id": cycle_id}
        if qty > self.max_qty:
            self.store.log_event("entry_blocked", cycle_id=cycle_id, reason="qty cap")
            return {"ok": False, "blocked": "qty_cap", "cycle_id": cycle_id}

        try:
            quote = self.broker.quote(sig.occ)
            limit = Decimal(str(self.strategy.entry_limit(sig, quote, ctx)))
        except Exception as exc:  # noqa: BLE001
            self.store.log_event("entry_blocked", cycle_id=cycle_id,
                                 reason="quote_or_price", error=str(exc)[:200])
            return {"ok": False, "blocked": "quote_or_price", "cycle_id": cycle_id}
        if not limit.is_finite() or limit <= 0:
            return {"ok": False, "blocked": "invalid_limit", "cycle_id": cycle_id}

        cycle = Cycle(cycle_id=cycle_id, occ=sig.occ, message_id=sig.message_id,
                      target_qty=qty, status="PENDING", entry_price=str(limit))
        self.store.put_cycle(cycle)
        sent = self._send(sig, cycle, side="BUY", qty=qty, price=limit, generation=0)
        self.store.save()
        return {"ok": bool(sent.get("ok")), "cycle_id": cycle_id, **sent}

    def _send(self, sig: Signal, cycle: Cycle, *, side: str, qty: int,
              price: Decimal, generation: int) -> dict:
        key = self.order_key(sig.message_id, cycle.occ, side, cycle.cycle_id, generation)
        params = {"code": cycle.occ, "side": side, "qty": qty, "price": str(price)}
        claim = self.idem.claim(key, params)
        if claim.kind is ClaimKind.REPLAY:
            return {"ok": True, "replayed": True, "client_order_id": key,
                    "result": claim.result}
        if claim.kind is not ClaimKind.NEW:
            # IN_PROGRESS / UNKNOWN / CONFLICT: never send a second order.
            return {"ok": False, "blocked": f"idempotency:{claim.kind.value}",
                    "client_order_id": key}

        self.idem.mark_broker_called(key, claim.token)
        try:
            result = self.broker.place(coid=key, occ=cycle.occ, side=side,
                                       qty=qty, price=price)
        except BrokerError as exc:
            self.idem.mark_unknown(key, str(exc)[:200], token=claim.token)
            self.store.log_event("broker_unknown", cycle_id=cycle.cycle_id,
                                 coid=key, error=str(exc)[:200])
            return {"ok": False, "blocked": "broker_unknown", "client_order_id": key}
        self.idem.mark_succeeded(key, result, token=claim.token)

        from .models import Order
        order = Order(coid=key, occ=cycle.occ, side=side, qty=qty, price=str(price),
                      status=str(result.get("status") or "SUBMITTED"),
                      broker_order_id=result.get("order_id"), cycle_id=cycle.cycle_id,
                      generation=generation)
        self.store.put_order(order)
        self._apply_immediate(order, result)
        return {"ok": True, "client_order_id": key,
                "broker_order_id": order.broker_order_id, "generation": generation}

    def _apply_immediate(self, order, result: dict) -> None:
        """Credit fills a synchronous broker (or a paper broker) already reported."""
        dealt = result.get("dealt_qty")
        if dealt is None and str(result.get("status")) == "FILLED_ALL":
            dealt = order.qty
        dealt = int(dealt or 0)
        if dealt <= 0:
            return
        self._apply_fill(order, {"status": result.get("status") or order.status,
                                 "dealt_qty": dealt}, [])

    # --------------------------------------------------------------- exits
    def _exit(self, sig: Signal) -> dict:
        ctx = Ctx(self.store, self.broker.positions())
        try:
            legs = self.strategy.exit_legs(sig, ctx)
        except Exception as exc:  # noqa: BLE001
            self.store.log_event("strategy_error", phase="exit_legs",
                                 message_id=sig.message_id, occ=sig.occ,
                                 error=str(exc)[:200])
            return {"ok": False, "blocked": "strategy_error"}
        if not legs:
            # Fail closed: an empty resolution is a refusal, never "sell all".
            self.store.log_event("exit_refused", message_id=sig.message_id, occ=sig.occ)
            return {"ok": False, "blocked": "exit_unresolved"}

        results = []
        try:
            quote = self.broker.quote(sig.occ)
        except BrokerError as exc:
            self.store.log_event("exit_blocked", message_id=sig.message_id,
                                 occ=sig.occ, error=str(exc)[:200])
            return {"ok": False, "blocked": "quote_unavailable"}
        # Reference exit pricing: cross the bid so the sell can actually fill.
        price = quote.bid

        for leg in legs:
            if leg.occ != sig.occ:
                results.append({"ok": False, "blocked": "leg_occ_mismatch", "occ": leg.occ})
                continue
            cycle = self.store.get_cycle(leg.cycle_id)
            if cycle is None or cycle.status not in {"OPEN", "PENDING"}:
                results.append({"ok": False, "blocked": "cycle_not_open",
                                "cycle_id": leg.cycle_id})
                continue
            held = ctx.position(leg.occ)
            # ``filled_qty`` is the live tracked holding (decremented on sells).
            qty = min(int(leg.qty), held, max(0, cycle.filled_qty))
            if qty <= 0:
                results.append({"ok": False, "blocked": "nothing_to_sell",
                                "cycle_id": leg.cycle_id})
                continue
            generation = self.store.next_generation(f"exit:{cycle.cycle_id}")
            sent = self._send(sig, cycle, side="SELL", qty=qty, price=price,
                              generation=generation)
            results.append({"ok": bool(sent.get("ok")), "cycle_id": leg.cycle_id, **sent})
        self.store.save()
        return {"ok": all(r.get("ok") for r in results), "legs": results}

    # ---------------------------------------------------------------- poll
    def poll(self) -> list[dict]:
        """Advance every live order.  Called on a fixed interval by the loop."""
        out = []
        for order in self.store.orders():
            if order.status in LIVE and order.broker_order_id:
                try:
                    row = self.broker.status(order.broker_order_id)
                except BrokerError as exc:
                    out.append({"coid": order.coid, "wait": "status_unavailable",
                                "error": str(exc)[:120]})
                    continue
                self._apply_fill(order, row, out)
        self.store.save()
        return out

    def _apply_fill(self, order, row: dict, out: list[dict]) -> None:
        dealt = int(row.get("dealt_qty") or 0)
        if dealt > order.dealt_qty:
            delta = dealt - order.dealt_qty
            order.dealt_qty = dealt
            cycle = self.store.get_cycle(order.cycle_id) if order.cycle_id else None
            if cycle is not None:
                if order.side == "BUY":
                    cycle.filled_qty = min(cycle.target_qty, cycle.filled_qty + delta)
                    if cycle.filled_qty > 0:
                        cycle.status = "OPEN"
                else:
                    cycle.filled_qty = max(0, cycle.filled_qty - delta)
                    if cycle.filled_qty == 0:
                        cycle.status = "CLOSED"
                        cycle.closed_ts = time.time()
                        cycle.exit_price = order.price
                self.store.put_cycle(cycle)
        order.status = str(row.get("status") or order.status)
        self.store.put_order(order)
        out.append({"coid": order.coid, "status": order.status, "dealt": order.dealt_qty})

        if order.side == "BUY" and order.status in {"SUBMITTED", "FILLED_PART"}:
            self._maybe_reprice(order, out)

    def _maybe_reprice(self, order, out: list[dict]) -> None:
        if self.max_reprices <= 0 or order.generation >= self.max_reprices:
            return
        cycle = self.store.get_cycle(order.cycle_id) if order.cycle_id else None
        if cycle is None:
            return
        try:
            quote = self.broker.quote(order.occ)
            new_price = self.strategy.reprice(
                Signal.from_dict({"action": "OPEN", "occ": order.occ,
                                  "message_id": cycle.message_id, "qty": cycle.target_qty,
                                  "price": order.price}),
                quote, filled=order.dealt_qty, last_price=Decimal(order.price),
                attempt=order.generation + 1, ctx=Ctx(self.store, self.broker.positions()))
        except Exception as exc:  # noqa: BLE001
            out.append({"coid": order.coid, "wait": "reprice_error", "error": str(exc)[:120]})
            return
        if new_price is None or Decimal(str(new_price)) <= Decimal(order.price):
            return
        # Cancel -> confirm terminal -> only then place the replacement.
        try:
            self.broker.cancel(order.broker_order_id)
            row = self.broker.status(order.broker_order_id)
        except BrokerError as exc:
            out.append({"coid": order.coid, "wait": "cancel_unconfirmed",
                        "error": str(exc)[:120]})
            return
        if str(row.get("status")) not in {"CANCELLED_ALL", "CANCELLED_PART", "REJECTED", "EXPIRED"}:
            out.append({"coid": order.coid, "wait": "cancel_unconfirmed",
                        "status": row.get("status")})
            return
        self._apply_fill(order, row, out)
        remaining = order.qty - order.dealt_qty
        if remaining <= 0:
            return
        generation = self.store.next_generation(f"entry:{cycle.cycle_id}")
        order.generation = generation
        # place under a fresh key
        sig = Signal.from_dict({"action": "OPEN", "occ": order.occ,
                                "message_id": cycle.message_id,
                                "qty": cycle.target_qty, "price": order.price})
        sent = self._send(sig, cycle, side="BUY", qty=remaining,
                          price=Decimal(str(new_price)), generation=generation)
        out.append({"coid": order.coid, "reprice": "sent" if sent.get("ok") else sent})
