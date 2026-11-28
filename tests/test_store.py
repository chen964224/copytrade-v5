import os

import pytest

from engine.idempotency import ClaimKind, DurableIdempotencyStore
from engine.models import Cycle
from engine.store import StateStore


def test_store_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.put_cycle(Cycle(cycle_id="c1", occ="US.AAPL261120C200000",
                          message_id="m1", target_qty=2))
    store.save()

    again = StateStore(path)
    assert again.get_cycle("c1").target_qty == 2


def test_store_atomic_write_leaves_no_temp_files(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(path)
    store.save()
    leftovers = [p for p in os.listdir(tmp_path) if p.startswith(".state-")]
    assert leftovers == []


def test_generations_are_monotonic_and_persisted(tmp_path):
    path = tmp_path / "state.json"
    store = StateStore(path)
    assert store.next_generation("k") == 1
    assert store.next_generation("k") == 2
    store.save()
    assert StateStore(path).generation("k") == 2
    assert StateStore(path).next_generation("k") == 3


def test_idempotency_replay_returns_original_result(tmp_path):
    store = DurableIdempotencyStore(str(tmp_path / "idem.sqlite3"))
    params = {"code": "US.AAPL261120C200000", "side": "BUY", "qty": 1, "price": "3.90"}
    first = store.claim("key-1", params)
    assert first.kind is ClaimKind.NEW
    store.mark_succeeded("key-1", {"order_id": "B1"}, token=first.token)

    second = store.claim("key-1", params)
    assert second.kind is ClaimKind.REPLAY
    assert second.result == {"order_id": "B1"}


def test_idempotency_conflicting_payload_is_not_replayed(tmp_path):
    store = DurableIdempotencyStore(str(tmp_path / "idem.sqlite3"))
    params = {"code": "X", "side": "BUY", "qty": 1, "price": "1"}
    claim = store.claim("key-2", params)
    store.mark_succeeded("key-2", {"ok": True}, token=claim.token)
    other = dict(params, qty=2)
    again = store.claim("key-2", other)
    assert again.kind is ClaimKind.CONFLICT


def test_stale_token_cannot_overwrite_terminal_state(tmp_path):
    store = DurableIdempotencyStore(str(tmp_path / "idem.sqlite3"))
    claim = store.claim("key-3", {"qty": 1})
    store.mark_succeeded("key-3", {"ok": True}, token=claim.token)
    with pytest.raises(RuntimeError):
        store.mark_rejected("key-3", {"ok": False}, token=claim.token)
