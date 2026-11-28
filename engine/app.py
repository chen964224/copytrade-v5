"""Wiring: build an engine from config, then run the poll loop."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from .broker import Broker, DaemonBroker, PaperBroker
from .engine import Engine
from .idempotency import DurableIdempotencyStore
from .models import Signal, SignalError
from .store import StateStore
from .strategy import Strategy, load as load_strategy

log = logging.getLogger("copytrade")


def load_config(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError("config must be an object")
    for key in ("account", "strategy", "state_dir"):
        if key not in cfg:
            raise ValueError(f"config missing {key!r}")
    return cfg


def build(cfg: dict, broker: Broker | None = None,
          strategy: Strategy | None = None) -> Engine:
    state_dir = Path(cfg["state_dir"])
    state_dir.mkdir(parents=True, exist_ok=True)
    store = StateStore(state_dir / "state.json")
    idem = DurableIdempotencyStore(str(state_dir / "orders.sqlite3"))
    if strategy is None:
        strategy = load_strategy(cfg["strategy"]["name"], **(cfg["strategy"].get("params") or {}))
    if broker is None:
        broker_cfg = cfg.get("broker") or {}
        kind = broker_cfg.get("kind", "paper")
        if kind == "paper":
            broker = PaperBroker({k: (v["bid"], v["ask"]) for k, v in
                                  (cfg.get("paper_quotes") or {}).items()})
        elif kind == "daemon":
            broker = DaemonBroker(broker_cfg["url"], broker_cfg["token_file"])
        else:
            raise ValueError(f"unknown broker kind: {kind}")
    return Engine(cfg, broker, strategy, store, idem)


def run(engine: Engine, source, *, interval_s: float = 2.0,
        max_cycles: int | None = None) -> None:
    """Consume signals, then poll until stopped.

    ``max_cycles`` is for tests/demo; production runs without it.
    """
    seen = 0
    for raw in source.stream():
        try:
            sig = Signal.from_dict(raw)
        except SignalError as exc:
            log.warning("bad signal dropped: %s", exc)
            continue
        result = engine.handle_signal(sig)
        log.info("signal %s -> %s", sig.message_id, result)
        seen += 1
        if max_cycles is not None and seen >= max_cycles:
            break
    try:
        while True:
            for row in engine.poll():
                log.info("poll %s", row)
            time.sleep(interval_s)
    except KeyboardInterrupt:
        log.info("stopped")
