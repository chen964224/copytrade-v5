from engine.models import Signal
from engine.strategy import load as load_strategy

from .test_engine_entry import OCC, make_engine, open_sig


def exit_sig(action="OUT", **kw):
    base = {"action": action, "occ": OCC, "message_id": "s1"}
    base.update(kw)
    return Signal.from_dict(base)


def test_exit_sells_named_contract_and_closes_cycle(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    opened = eng.handle_signal(open_sig())
    assert broker.positions()[OCC] == 1

    out = eng.handle_signal(exit_sig())
    assert out["ok"] is True
    assert broker.positions()[OCC] == 0
    cycle = store.get_cycle(opened["cycle_id"])
    assert cycle.status == "CLOSED"


def test_exit_never_touches_other_contracts(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    eng.handle_signal(open_sig())
    broker._positions["US.OTHER261120C100000"] = 5     # unrelated holding
    eng.handle_signal(exit_sig())
    assert broker.positions()["US.OTHER261120C100000"] == 5


def test_exit_without_tracked_cycle_refuses(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    broker._positions[OCC] = 3                          # position exists, no cycle
    out = eng.handle_signal(exit_sig())
    assert out["ok"] is False and out["blocked"] == "exit_unresolved"
    assert broker.positions()[OCC] == 3                  # nothing sold


def test_partial_exit_ratio_is_refused_by_reference_strategy(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    eng.handle_signal(open_sig())
    out = eng.handle_signal(exit_sig(ratio="0.5"))
    assert out["blocked"] == "exit_unresolved"
    assert broker.positions()[OCC] == 1                  # refuses instead of guessing


def test_second_exit_is_a_noop_once_flat(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    eng.handle_signal(open_sig())
    first = eng.handle_signal(exit_sig())
    assert first["ok"] is True
    second = eng.handle_signal(exit_sig(message_id="s2"))
    assert second["ok"] is False and second["blocked"] == "exit_unresolved"
    assert broker.positions()[OCC] == 0


def test_exit_cannot_oversell_when_cycle_smaller_than_position(tmp_path):
    eng, broker, store = make_engine(tmp_path)
    eng.handle_signal(open_sig())
    broker._positions[OCC] = 10                          # broker reports more
    eng.handle_signal(exit_sig())
    assert broker.positions()[OCC] == 9                  # only the tracked 1 sold
