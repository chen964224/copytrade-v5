"""Durable state: cycles, orders, and a crash-safe JSON snapshot.

Write path is atomic (tmp + fsync + rename) so a kill -9 cannot leave a
half-written file.  The engine holds one lock around mutations.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from .models import Cycle, Order


class StateStore:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data: dict = {"cycles": {}, "orders": {}, "generations": {}, "events": []}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise ValueError("state file is not an object")
        for key in self.data:
            if key in loaded:
                self.data[key] = loaded[key]

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ---- cycles
    def cycles(self) -> list[Cycle]:
        with self._lock:
            return [Cycle.from_dict(v) for v in self.data["cycles"].values()]

    def get_cycle(self, cycle_id: str) -> Cycle | None:
        with self._lock:
            raw = self.data["cycles"].get(cycle_id)
            return Cycle.from_dict(raw) if raw else None

    def put_cycle(self, cycle: Cycle) -> None:
        with self._lock:
            self.data["cycles"][cycle.cycle_id] = cycle.to_dict()

    # ---- orders
    def orders(self) -> list[Order]:
        with self._lock:
            return [Order.from_dict(v) for v in self.data["orders"].values()]

    def get_order(self, coid: str) -> Order | None:
        with self._lock:
            raw = self.data["orders"].get(coid)
            return Order.from_dict(raw) if raw else None

    def put_order(self, order: Order) -> None:
        with self._lock:
            self.data["orders"][order.coid] = order.to_dict()

    # ---- retry generations (part of the idempotency key)
    def next_generation(self, scope: str) -> int:
        with self._lock:
            gen = int(self.data["generations"].get(scope, 0)) + 1
            self.data["generations"][scope] = gen
            return gen

    def generation(self, scope: str) -> int:
        with self._lock:
            return int(self.data["generations"].get(scope, 0))

    # ---- audit trail
    def log_event(self, kind: str, **fields) -> None:
        with self._lock:
            self.data["events"].append({"kind": kind, **fields})
            # Keep the snapshot bounded; the durable audit is the broker's.
            if len(self.data["events"]) > 5000:
                del self.data["events"][:1000]
