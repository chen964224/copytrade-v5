#!/usr/bin/env python3
"""End-to-end demo on the paper broker: one entry, one exit, no network."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.app import build
from engine.models import Signal

OCC = "US.SPY261218C700000"


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = {
            "account": "paper",
            "state_dir": tmp,
            "max_order_qty": 5,
            "max_reprices": 1,
            "strategy": {"name": "example_fixed_one", "params": {"qty": 1}},
            "broker": {"kind": "paper"},
            "paper_quotes": {OCC: {"bid": 3.60, "ask": 3.80}},
        }
        engine = build(cfg)
        open_sig = Signal.from_dict({"action": "OPEN", "occ": OCC, "message_id": "demo-1",
                                     "qty": 7, "price": "3.90"})
        print("entry:", json.dumps(engine.handle_signal(open_sig), ensure_ascii=False))
        print("poll :", engine.poll())
        print("cycle:", engine.store.get_cycle(open_sig and f"demo-1:{OCC}").to_dict())
        exit_sig = Signal.from_dict({"action": "OUT", "occ": OCC, "message_id": "demo-2"})
        print("exit :", json.dumps(engine.handle_signal(exit_sig), ensure_ascii=False))
        print("poll :", engine.poll())
        print("cycle:", engine.store.get_cycle(f"demo-1:{OCC}").to_dict())
        print("state file:", Path(tmp, "state.json").read_text()[:200], "...")


if __name__ == "__main__":
    main()
