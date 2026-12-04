#!/usr/bin/env python3
"""Reconcile manual fills against a cycle ledger (pure functions + CLI).

Problem this solves
-------------------
A copy engine only knows about orders *it* placed. When the operator sells or
buys back contracts by hand, the ledger keeps the old quantity, so the next
exit can oversell (or the recorded position drifts from the broker).

This tool proposes the *delta* to book, from a broker deal list and the engine
state. It is deliberately conservative:

* same order filled in several pieces → book only the increase for that day
  (a per-day watermark, because most broker APIs return "today" only);
* a buy-back can offset a manual sell **exactly once** (per-day consumption);
* two live cycles on the same contract → skip and report: attribution is
  ambiguous and guessing would corrupt both;
* deals older than the cycle's `opened_at_utc` are ignored (history, not this
  cycle);
* deals without a parsable timestamp are skipped (cannot be attributed).

Input shapes (adapt to your engine)::

    cycles = {"<id>": {"occ": "...", "status": "OPEN",
                       "entry_filled_qty": 3, "adopted_qty": 0,
                       "sold_qty": 0, "remaining_qty": 3,
                       "opened_at_utc": "2026-12-03T20:00:00Z",
                       "manual_sell_deal_ids": ["D1"],
                       "manual_sell_day_qty": {"D1": {"date": "2026-12-04", "qty": 1}},
                       "manual_buyback_deal_ids": ["B1"],
                       "manual_buyback_consumed_day": {"date": "2026-12-04", "qty": 1}}}
    orders = {"<coid>": {"daemon_order_id": "...", ...}}
    deals  = [{"code": "US.XXXX...", "trd_side": "SELL", "qty": 1,
               "price": 5.0, "order_id": "D2", "create_time": "2026-12-04 10:00:00.000"}]

Exit codes: 0 = nothing to do / applied, 2 = engine lock present, 4 = verify failed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import time

LIVE = ("OPEN", "EXITING", "FROZEN")


def _parse_deal_time(text):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _opened_at_et(opened_at_utc):
    """UTC ISO -> naive local-exchange time (fixed -5h keeps date attribution)."""
    try:
        utc = dt.datetime.strptime(str(opened_at_utc).replace("Z", ""),
                                   "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return utc - dt.timedelta(hours=5)


def propose(cycles, orders, deals, skipped=None):
    """Return proposals: [{cycle_id, occ, add, day, deals, booked_after,
    buyback_consume, buyback_mark}]."""
    engine_order_ids = {str(o.get("daemon_order_id"))
                        for o in orders.values()
                        if isinstance(o, dict) and o.get("daemon_order_id")}
    proposals = []
    occ_live = {}
    for c in cycles.values():
        if isinstance(c, dict) and str(c.get("status")).upper() in LIVE:
            occ = str(c.get("occ") or "")
            if occ:
                occ_live[occ] = occ_live.get(occ, 0) + 1

    deals_day = max((str(d.get("create_time") or "")[:10] for d in deals),
                    default="") or time.strftime("%Y-%m-%d")

    for cid, c in cycles.items():
        if not isinstance(c, dict):
            continue
        if str(c.get("status")).upper() not in LIVE:
            continue
        occ = str(c.get("occ") or "")
        if not occ:
            continue

        opened_at = str(c.get("opened_at_utc") or "")
        open_et = _opened_at_et(opened_at) if opened_at else None
        same_occ_total = sum(1 for x in cycles.values()
                             if isinstance(x, dict)
                             and str(x.get("occ") or "") == occ)
        if same_occ_total > 1 and (not opened_at or open_et is None):
            if isinstance(skipped, list):
                skipped.append({"occ": occ, "reason": "cycle_open_time_unknown"})
            continue
        if occ_live.get(occ, 0) > 1:
            if isinstance(skipped, list):
                skipped.append({"occ": occ, "reason": "multi_cycle_same_occ",
                                "cycles": occ_live[occ]})
            continue

        booked_ids = set(c.get("manual_sell_deal_ids") or [])
        booked_day = dict(c.get("manual_sell_day_qty") or {})
        booked_qty = {str(k): int(v) for k, v in
                      (c.get("manual_sell_deal_qty") or {}).items()}

        buyback_ids = {str(x) for x in (c.get("manual_buyback_deal_ids") or [])}
        buyback_qty = sum(int(d.get("qty") or 0) for d in deals
                          if str(d.get("order_id") or "") in buyback_ids)
        cons_day = c.get("manual_buyback_consumed_day") or {}
        buyback_mark = 0
        if not cons_day and int(c.get("manual_buyback_consumed_qty") or 0) > 0:
            # Legacy cumulative consumption without a date: cannot tell whether
            # today's buy-back was already used. Do not offset today, and mark
            # today's buy-back as consumed so it never leaks into later days.
            consumed_today = buyback_qty
            buyback_mark = buyback_qty
            if isinstance(skipped, list):
                skipped.append({"occ": occ, "reason": "legacy_buyback_ambiguous"})
        elif not cons_day:
            consumed_today = 0
        else:
            consumed_today = (int(cons_day.get("qty") or 0)
                              if str(cons_day.get("date") or "") == deals_day else 0)
        buyback_left = max(0, buyback_qty - consumed_today)

        agg = {}
        for d in deals:
            if str(d.get("code") or "") != occ:
                continue
            if str(d.get("trd_side") or "").upper() != "SELL":
                continue
            oid = str(d.get("order_id") or "")
            if not oid or oid in engine_order_ids:
                continue
            deal_time = _parse_deal_time(str(d.get("create_time") or ""))
            day = str(d.get("create_time") or "")[:10]
            if not day or deal_time is None:
                continue                      # cannot attribute → skip
            if open_et is not None and deal_time < open_et:
                continue                      # belongs to an older cycle
            if oid in booked_ids and oid not in booked_qty and oid not in booked_day:
                continue                      # legacy id, qty unknown: don't guess
            slot = agg.setdefault(oid, {"qty": 0, "price": 0.0, "time": "", "day": ""})
            slot["qty"] += int(d.get("qty") or 0)
            slot["day"] = max(slot["day"], day)
            if not slot["price"]:
                slot["price"] = float(d.get("price") or 0)
                slot["time"] = str(d.get("create_time") or "")

        manual = []
        booked_after = {}
        for oid, slot in agg.items():
            prev = booked_day.get(oid) or {}
            if slot["day"] and prev.get("date") == slot["day"]:
                delta = int(slot["qty"]) - int(prev.get("qty") or 0)
            elif slot["day"] and prev.get("date"):
                delta = int(slot["qty"])       # new day: everything is new
            elif oid in booked_qty:
                delta = int(slot["qty"])       # legacy cumulative, no date
                if isinstance(skipped, list):
                    skipped.append({"occ": occ, "reason": "legacy_qty_ambiguous",
                                    "order_id": oid})
            else:
                delta = int(slot["qty"])
            if delta <= 0:
                continue
            manual.append({"order_id": oid, "qty": delta,
                           "price": slot["price"], "time": slot["time"]})
            booked_after[oid] = {"date": slot.get("day") or deals_day,
                                 "qty": int(slot["qty"])}

        if not manual:
            if not buyback_mark:
                continue
            proposals.append({"cycle_id": cid, "occ": occ, "add": 0, "day": deals_day,
                              "deals": [], "booked_after": {},
                              "buyback_consume": 0, "buyback_mark": buyback_mark,
                              "new_manual": int(c.get("manual_sold_qty") or 0)})
            continue

        seen_raw = sum(m["qty"] for m in manual)
        consume_now = min(buyback_left, seen_raw)
        add = max(0, seen_raw - consume_now - legacy_already(c))
        day_books = {k: v for k, v in booked_after.items()
                     if v["date"] != (booked_day.get(k) or {}).get("date")
                     or v["qty"] > int((booked_day.get(k) or {}).get("qty") or 0)}
        if add == 0 and not (consume_now or day_books or buyback_mark):
            continue
        proposals.append({"cycle_id": cid, "occ": occ, "add": add, "day": deals_day,
                          "deals": manual, "booked_after": day_books,
                          "buyback_consume": consume_now,
                          "buyback_mark": buyback_mark,
                          "new_manual": int(c.get("manual_sold_qty") or 0) + add})
    return proposals


def legacy_already(cycle):
    """Cycles booked before per-day watermarks: trust manual_sold_qty when no ids."""
    if cycle.get("manual_sell_deal_ids"):
        return 0
    return int(cycle.get("manual_sold_qty") or 0)


def apply(proposals, state_path, engine_lock=None):
    if engine_lock and os.path.exists(engine_lock):
        return 2, "engine lock present"
    backup = f"{state_path}.bak_{time.strftime('%Y%m%dT%H%M%S')}"
    shutil.copy2(state_path, backup)
    with open(state_path, encoding="utf-8") as fh:
        data = json.load(fh)
    cycles = data.setdefault("cycles", {})
    for p in proposals:
        c = cycles.get(p["cycle_id"])
        if not isinstance(c, dict):
            continue
        ids = list(c.get("manual_sell_deal_ids") or [])
        ids.extend(d["order_id"] for d in p["deals"])
        c["manual_sell_deal_ids"] = sorted(set(ids))
        day_map = dict(c.get("manual_sell_day_qty") or {})
        for oid, val in (p.get("booked_after") or {}).items():
            day_map[oid] = {"date": val["date"], "qty": int(val["qty"])}
        c["manual_sell_day_qty"] = day_map
        if p.get("buyback_mark"):
            c["manual_buyback_consumed_day"] = {"date": p["day"],
                                                "qty": int(p["buyback_mark"])}
        if p.get("buyback_consume"):
            prev = c.get("manual_buyback_consumed_day") or {}
            same = str(prev.get("date") or "") == str(p["day"])
            c["manual_buyback_consumed_day"] = {
                "date": p["day"],
                "qty": (int(prev.get("qty") or 0) if same else 0)
                       + int(p["buyback_consume"])}
            c["manual_buyback_consumed_qty"] = (
                int(c.get("manual_buyback_consumed_qty") or 0)
                + int(p["buyback_consume"]))
        c["manual_sold_qty"] = int(p["new_manual"])
        c["sold_qty"] = int(c.get("sold_qty") or 0) + int(p["add"])
        total = int(c.get("entry_filled_qty") or 0) + int(c.get("adopted_qty") or 0)
        c["remaining_qty"] = max(0, total - int(c["sold_qty"])
                                 - int(c.get("phantom_qty") or 0))
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, state_path)
    return 0, backup


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True, help="engine state JSON")
    ap.add_argument("--deals", required=True, help="broker deals JSON (list)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--engine-lock", default=None)
    a = ap.parse_args(argv)

    with open(a.state, encoding="utf-8") as fh:
        state = json.load(fh)
    with open(a.deals, encoding="utf-8") as fh:
        deals = json.load(fh)

    skipped = []
    proposals = propose(state.get("cycles") or {}, state.get("orders") or {},
                        deals, skipped=skipped)
    for s in skipped:
        print("SKIP %s: %s" % (s.get("occ"), s.get("reason")))
    if not proposals:
        print("nothing to reconcile")
        return 0
    for p in proposals:
        print("· %s +%d (cycle %s)" % (p["occ"], p["add"], p["cycle_id"]))
    if not a.apply:
        print("[dry-run] pass --apply to write")
        return 0
    rc, info = apply(proposals, a.state, a.engine_lock)
    if rc != 0:
        print("refused: " + info)
        return rc
    print("applied; backup " + info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
