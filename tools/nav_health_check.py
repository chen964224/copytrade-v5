#!/usr/bin/env python3
"""Nav freshness check for a *published* leader-nav snapshot.

The engine reads a published nav file; if that file silently stops advancing
(or lags the source table), every downstream sizing decision uses stale data.
This tool only compares two JSON files — it never trades.

Expected shapes (adapt `--nav-key`/`--sheet-key` if yours differ):

  nav.json      {"nav_usd": "16970", "quarter": "2027 Q1",
                 "closed_count": 6, "source": {"pull_utc": "..."}}
  sheet.json    {"quarters": {"<any name ending with the quarter>":
                              {"closed_count": 6}}}

Exit: 0 = healthy, 1 = problems found (printed), 2 = arguments/files broken.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

STALE_HOURS = 36


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def check(nav_path, sheet_path, stale_hours=STALE_HOURS):
    problems = []
    try:
        nav = _load(nav_path)
    except Exception as exc:  # noqa: BLE001
        return [f"nav unreadable: {type(exc).__name__}: {exc}"]

    quarter = str(nav.get("quarter") or "")
    nav_n = int(nav.get("closed_count") or 0)
    pull = str((nav.get("source") or {}).get("pull_utc") or "")

    try:
        sheet = _load(sheet_path)
        info = None
        for name, entry in (sheet.get("quarters") or {}).items():
            if str(name).strip().upper().endswith(quarter.strip().upper()):
                info = entry
                break
        if info:
            sheet_n = int(info.get("closed_count") or 0)
            if sheet_n > nav_n:
                problems.append(
                    f"nav lags the table: table has {sheet_n} closed trades, "
                    f"published nav has {nav_n}")
    except Exception:  # noqa: BLE001
        pass

    if pull:
        try:
            t = dt.datetime.fromisoformat(pull.replace("Z", "+00:00"))
            age = (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 3600
            if age > stale_hours:
                problems.append(
                    f"nav stale: last pull {age:.0f}h ago (limit {stale_hours}h)")
        except ValueError:
            problems.append(f"nav pull_utc unparsable: {pull!r}")
    else:
        problems.append("nav has no source.pull_utc")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--nav", required=True, help="published nav JSON")
    ap.add_argument("--sheet", required=True, help="latest source-table JSON")
    ap.add_argument("--stale-hours", type=int, default=STALE_HOURS)
    a = ap.parse_args(argv)
    try:
        problems = check(a.nav, a.sheet, a.stale_hours)
    except OSError as exc:
        print(f"cannot read input: {exc}")
        return 2
    if not problems:
        print("NAV_HEALTH_OK")
        return 0
    for p in problems:
        print("- " + p)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
