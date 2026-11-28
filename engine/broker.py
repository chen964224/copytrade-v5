"""Broker boundary.

Two implementations:
  * ``PaperBroker``  - deterministic in-memory fills, used by tests/demo;
  * ``DaemonBroker`` - JSON/HTTP client for a local trade daemon that fronts
    Futu OpenD (or any broker).  The daemon is deliberately out of scope:
    this repo only needs a stable request/response shape.

Request shapes (daemon side):
  GET  /quote?code=<occ>              -> {bid, ask, ask_size, ts}
  GET  /positions                     -> {positions: [{code, qty, can_sell_qty}]}
  POST /order/place  {idempotency_key, code, side, qty, price, order_type, time_in_force}
  POST /order/cancel {order_id}
  GET  /order/status?ref=<order_id>   -> {status, dealt_qty, broker_order_id}
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Protocol

from .models import Quote

TERMINAL = frozenset({"FILLED_ALL", "CANCELLED_ALL", "REJECTED", "EXPIRED", "FAILED"})
LIVE = frozenset({"SUBMITTED", "WAITING_SUBMIT", "FILLED_PART", "CANCELLING_ALL", "CANCELLING_PART"})


class BrokerError(RuntimeError):
    pass


class Broker(Protocol):
    def quote(self, occ: str) -> Quote: ...
    def place(self, *, coid: str, occ: str, side: str, qty: int,
              price: Decimal, tif: str = "GTC") -> dict: ...
    def cancel(self, broker_order_id: str) -> dict: ...
    def status(self, broker_order_id: str) -> dict: ...
    def positions(self) -> dict[str, int]: ...


class PaperBroker:
    """Simulated fills: a buy crosses when limit >= ask, a sell when limit <= bid."""

    def __init__(self, quotes: dict[str, tuple[float, float]] | None = None):
        self._quotes = {k: (Decimal(str(b)), Decimal(str(a)))
                        for k, (b, a) in (quotes or {}).items()}
        self._sizes: dict[str, int | None] = {}
        self._orders: dict[str, dict] = {}
        self._positions: dict[str, int] = {}
        self._seq = 0

    def set_quote(self, occ: str, bid, ask, ask_size=None) -> None:
        self._quotes[occ] = (Decimal(str(bid)), Decimal(str(ask)))
        self._sizes[occ] = None if ask_size is None else int(ask_size)

    def quote(self, occ: str) -> Quote:
        try:
            bid, ask = self._quotes[occ]
        except KeyError as exc:
            raise BrokerError(f"no quote for {occ}") from exc
        return Quote(occ=occ, bid=bid, ask=ask, ask_size=self._sizes.get(occ))

    def place(self, *, coid: str, occ: str, side: str, qty: int,
              price: Decimal, tif: str = "GTC") -> dict:
        if coid in self._orders:                      # replay, never a second order
            row = self._orders[coid]
            return {"order_id": row["order_id"], "status": row["status"],
                    "client_order_id": coid, "dup": True}
        self._seq += 1
        oid = f"P{self._seq}"
        self._orders[oid] = {"order_id": oid, "client_order_id": coid, "code": occ,
                             "side": side, "qty": qty, "price": price,
                             "status": "SUBMITTED", "dealt_qty": 0,
                             "tif": tif}
        self._try_fill(oid)
        return {"order_id": oid, "status": self._orders[oid]["status"],
                "client_order_id": coid}

    def _try_fill(self, oid: str) -> None:
        row = self._orders[oid]
        if row["status"] not in LIVE:
            return
        bid, ask = self._quotes[row["code"]]
        if row["side"] == "BUY" and Decimal(str(row["price"])) >= ask:
            row["status"], row["dealt_qty"] = "FILLED_ALL", row["qty"]
            self._positions[row["code"]] = self._positions.get(row["code"], 0) + row["qty"]
        elif row["side"] == "SELL":
            held = self._positions.get(row["code"], 0)
            qty = min(row["qty"], held)
            if qty and Decimal(str(row["price"])) <= bid:
                row["status"] = "FILLED_ALL" if qty == row["qty"] else "FILLED_PART"
                row["dealt_qty"] = qty
                self._positions[row["code"]] = held - qty

    def cancel(self, broker_order_id: str) -> dict:
        row = self._orders.get(broker_order_id)
        if row is None:
            raise BrokerError("unknown order")
        if row["status"] in LIVE:
            row["status"] = "CANCELLED_PART" if row["dealt_qty"] else "CANCELLED_ALL"
        return {"ok": True, "status": row["status"]}

    def status(self, broker_order_id: str) -> dict:
        row = self._orders.get(broker_order_id)
        if row is None:
            return {"status": "NOT_FOUND"}
        self._try_fill(broker_order_id)
        return {"status": row["status"], "dealt_qty": row["dealt_qty"],
                "broker_order_id": broker_order_id, "code": row["code"],
                "client_order_id": row["client_order_id"]}

    def positions(self) -> dict[str, int]:
        return dict(self._positions)

    def open_orders(self) -> list[dict]:
        return [{"order_id": k, **v} for k, v in self._orders.items() if v["status"] in LIVE]


class DaemonBroker:
    def __init__(self, base_url: str, token_file: str, timeout: float = 10.0):
        self.base = base_url.rstrip("/")
        self.token_file = token_file
        self.timeout = timeout

    def _token(self) -> str:
        with open(self.token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
        if not token:
            raise BrokerError("empty token file")
        return token

    def _call(self, method: str, path: str, payload: dict | None = None,
              query: dict | None = None) -> dict:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {"X-Token": self._token()}
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode() or "{}")
        except Exception as exc:  # noqa: BLE001 - transport failures must fail closed
            raise BrokerError(f"{method} {path} failed: {exc}") from exc
        if isinstance(body, dict) and body.get("error"):
            raise BrokerError(str(body["error"]))
        return body

    def quote(self, occ: str) -> Quote:
        body = self._call("GET", "/quote", query={"code": occ})
        return Quote.from_dict({**body, "occ": occ})

    def place(self, *, coid: str, occ: str, side: str, qty: int,
              price: Decimal, tif: str = "GTC") -> dict:
        return self._call("POST", "/order/place", {
            "idempotency_key": coid, "code": occ, "side": side, "qty": qty,
            "price": str(price), "order_type": "NORMAL", "time_in_force": tif,
        })

    def cancel(self, broker_order_id: str) -> dict:
        return self._call("POST", "/order/cancel", {"order_id": broker_order_id})

    def status(self, broker_order_id: str) -> dict:
        return self._call("GET", "/order/status", query={"ref": broker_order_id})

    def positions(self) -> dict[str, int]:
        body = self._call("GET", "/positions")
        out: dict[str, int] = {}
        for row in body.get("positions") or []:
            code = row.get("code")
            qty = row.get("can_sell_qty", row.get("qty", 0))
            if code:
                out[str(code)] = int(qty or 0)
        return out
