import json

import pytest

from engine.broker import PaperBroker
from engine.engine import Engine
from engine.idempotency import DurableIdempotencyStore
from engine.models import Signal, SignalError
from engine.store import StateStore
from engine.strategy import load as load_strategy

OCC = "US.AAPL261120C200000"
OTHER = "US.AAPL261120C210000"


def make_engine(tmp_path, *, quotes=None, strategy=None, cfg=None):
    quotes = quotes or {OCC: {"bid": 3.60, "ask": 3.80}}
    broker = PaperBroker({k: (v["bid"], v["ask"]) for k, v in quotes.items()})
    store = StateStore(tmp_path / "state.json")
    idem = DurableIdempotencyStore(str(tmp_path / "orders.sqlite3"))
    cfg = {"account": "test", "state_dir": str(tmp_path), "max_order_qty": 5,
           "max_reprices": 1, **(cfg or {})}
    eng = Engine(cfg, broker, strategy or load_strategy("example_fixed_one"),
                 store, idem)
    return eng, broker, store


def open_sig(**kw):
    base = {"action": "OPEN", "occ": OCC, "message_id": "m1",
            "qty": 7, "price": "3.90"}
    base.update(kw)
    return Signal.from_dict(base)


def test_open_fills_at_signal_price_via_paper_broker(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    out = eng.handle_signal(open_sig())
    assert out["ok"] is True
    orders = store.orders()
    assert len(orders) == 1 and orders[0].side == "BUY" and orders[0].qty == 1
    cycle = store.get_cycle(out["cycle_id"])
    assert cycle.status == "OPEN" and cycle.filled_qty == 1


def test_duplicate_signal_does_not_order_twice(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    first = eng.handle_signal(open_sig())
    second = eng.handle_signal(open_sig())
    assert second["duplicate"] is True
    assert len(store.orders()) == 1
    assert len(broker.open_orders()) == 0


def test_restart_keeps_idempotency(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    out = eng.handle_signal(open_sig())
    coid = out["client_order_id"]
    # Simulate a crash: rebuild engine from the same state dir.
    eng2, broker2, store2 = make_engine(tmp_path)
    assert store2.get_order(coid) is not None
    # Same signal on the rebuilt engine must be a no-op, not a second order.
    again = eng2.handle_signal(open_sig())
    assert again.get("duplicate") is True
    assert len(store2.orders()) == 1


def test_qty_cap_blocks_instead_of_oversizing(tmp_path):
    eng, broker, store = make_engine(
        tmp_path, strategy=load_strategy("example_fixed_one", qty=99))
    out = eng.handle_signal(open_sig())
    assert out["blocked"] == "qty_cap"
    assert store.orders() == []


def test_missing_quote_sends_nothing(tmp_path):
    eng, broker, store = make_engine(tmp_path, quotes={OCC: {"bid": 1, "ask": 1}})
    broker._quotes.clear()
    out = eng.handle_signal(open_sig())
    assert out["blocked"] == "quote_or_price"
    assert store.orders() == []


def test_bad_signal_is_rejected_before_engine(tmp_path):
    with pytest.raises(SignalError):
        Signal.from_dict({"action": "OPEN", "occ": "NOPE", "message_id": "m1",
                          "qty": 1, "price": "1.0"})
    with pytest.raises(SignalError):
        Signal.from_dict({"action": "OPEN", "occ": OCC, "message_id": "",
                          "qty": 1, "price": "1.0"})


def test_state_file_is_readable_json(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    eng.handle_signal(open_sig())
    raw = json.loads((tmp_path / "state.json").read_text())
    assert OCC in json.dumps(raw)
