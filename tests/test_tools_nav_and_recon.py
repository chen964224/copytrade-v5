"""Tests for the generic reconciler and nav publisher tools."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import manual_fill_reconciler as R  # noqa: E402
import nav_publish as N  # noqa: E402

OCC = "US.TEST270115C200000"


def cycle(**kw):
    base = {"occ": OCC, "status": "OPEN", "entry_filled_qty": 5,
            "adopted_qty": 0, "sold_qty": 0, "remaining_qty": 5,
            "opened_at_utc": "2026-12-04T14:00:00Z"}
    base.update(kw)
    return base


def deal(qty=1, oid="D1", side="SELL", when="2026-12-04 10:00:00.000", code=OCC):
    return {"code": code, "trd_side": side, "qty": qty, "price": 5.0,
            "order_id": oid, "create_time": when}


class Reconciler(unittest.TestCase):
    def test_detects_manual_sell(self):
        out = R.propose({"c1": cycle()}, {}, [deal(qty=2)])
        self.assertEqual(out[0]["add"], 2, out)

    def test_same_day_rerun_book_只补增量(self):
        c = cycle(manual_sell_deal_ids=["D1"],
                  manual_sell_day_qty={"D1": {"date": "2026-12-04", "qty": 1}})
        out = R.propose({"c1": c}, {}, [deal(qty=3)])
        self.assertEqual(out[0]["add"], 2, out)

    def test_cross_day_counts_full(self):
        c = cycle(manual_sell_deal_ids=["D1"],
                  manual_sell_day_qty={"D1": {"date": "2026-12-03", "qty": 3}})
        out = R.propose({"c1": c}, {}, [deal(qty=2)])
        self.assertEqual(out[0]["add"], 2, out)

    def test_buyback_offsets_once(self):
        c = cycle(manual_buyback_deal_ids=["B1"])
        deals = [deal(qty=2, oid="D1"), deal(qty=2, oid="B1", side="BUY")]
        out = R.propose({"c1": c}, {}, deals)
        self.assertEqual(out[0]["add"], 0, out)
        self.assertEqual(out[0]["buyback_consume"], 2, out)

    def test_multi_cycle_same_occ_skipped(self):
        cycles = {"c1": cycle(), "c2": cycle()}
        skipped = []
        self.assertEqual(R.propose(cycles, {}, [deal()], skipped=skipped), [])
        self.assertEqual(skipped[0]["reason"], "multi_cycle_same_occ")

    def test_deal_without_time_skipped(self):
        d = deal()
        d.pop("create_time")
        self.assertEqual(R.propose({"c1": cycle()}, {}, [d]), [])

    def test_apply_writes_and_backs_up(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "state.json")
            with open(path, "w") as fh:
                json.dump({"cycles": {"c1": cycle()}, "orders": {}}, fh)
            proposals = R.propose({"c1": cycle()}, {}, [deal(qty=2)])
            rc, backup = R.apply(proposals, path)
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(backup))
            with open(path) as fh:
                data = json.load(fh)
            self.assertEqual(data["cycles"]["c1"]["sold_qty"], 2)
            self.assertEqual(data["cycles"]["c1"]["remaining_qty"], 3)

    def test_apply_refused_when_engine_lock(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "state.json")
            lock = os.path.join(td, "engine.lock")
            open(lock, "w").close()
            with open(path, "w") as fh:
                json.dump({"cycles": {"c1": cycle()}}, fh)
            rc, _ = R.apply([], path, engine_lock=lock)
            self.assertEqual(rc, 2)


class NavPublish(unittest.TestCase):
    def _prev(self, nav="16970", quarter="2027 Q1", closed=6, seq=18,
              basis="sheet_reference"):
        return {"schema_version": 1, "nav_usd": str(nav), "quarter": quarter,
                "sheet_quarter": quarter, "closed_count": closed,
                "nav_basis": basis, "seq": seq}

    def _decoded(self, pl=6970, closed=6, missing=0, quarter="2027 Q1"):
        return {"quarter": quarter, "base_usd": 10000, "pl_usd": pl,
                "closed_count": closed, "closed_missing_pl": missing}

    def test_same_quarter_refresh_applies(self):
        rec, err = N.build_nav(self._prev(nav=10340, closed=1), self._decoded())
        self.assertIsNone(err)
        self.assertEqual(rec["nav_usd"], "16970", rec)

    def test_missing_pl_refused(self):
        rec, err = N.build_nav(self._prev(), self._decoded(missing=1))
        self.assertIsNone(rec)
        self.assertIn("without P/L", err)

    def test_closed_count_backwards_refused(self):
        rec, err = N.build_nav(self._prev(closed=6), self._decoded(closed=5))
        self.assertIsNone(rec)
        self.assertIn("backwards", err)

    def test_older_sheet_keeps_newer_nav_and_quarter(self):
        prev = self._prev(nav=16970)
        rec, err = N.build_nav(prev, self._decoded(pl=500, closed=3, quarter="2026 Q4"),
                              state_quarter="2027 Q1")
        self.assertIsNone(err)
        self.assertEqual(rec["nav_usd"], "16970", rec)
        self.assertEqual(rec["sheet_quarter"], "2027 Q1", rec)

    def test_quarter_reset_uses_base(self):
        prev = self._prev(nav=16970, quarter="2026 Q4")
        rec, err = N.build_nav(prev, self._decoded(pl=0, closed=0, quarter="2026 Q4"),
                              state_quarter="2027 Q1")
        self.assertIsNone(err)
        self.assertEqual(rec["nav_usd"], "10000", rec)


if __name__ == "__main__":
    unittest.main()
