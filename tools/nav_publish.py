#!/usr/bin/env python3
"""Publish a leader NAV snapshot from a decoded results table.

Pure functions + a tiny CLI. No broker access, no trading, no strategy.

Why this exists
---------------
When a copy engine sizes from a published "leader NAV" file, two silent
failure modes cost real money:

1. **Frozen NAV** — the publisher keeps an older value because its
   "previous quarter is newer" test uses `>=`, so a same-quarter refresh
   never lands.
2. **Old snapshot wins** — a delayed table (fewer closed trades) is
   accepted, overwriting a newer NAV.

Both are handled here explicitly, along with a hard refusal to publish a
table that has closed rows without P/L.

Decoded table shape (bring your own decoder)::

    {"quarter": "2027 Q1", "base_usd": "10000", "pl_usd": "6970",
     "closed_count": 6, "closed_missing_pl": 0}

Published record shape::

    {"schema_version": 1, "quarter": "...", "sheet_quarter": "...",
     "nav_usd": "...", "nav_basis": "...", "closed_count": 6, "seq": 19}
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from decimal import Decimal

SCHEMA = 1


def quarter_key(label):
    """'2027 Q1' / '2027Q1' -> (2027, 1); unparsable -> None."""
    if not label:
        return None
    text = str(label).replace(" ", "").upper()
    year = text[:4]
    qpos = text.find("Q")
    if not (year.isdigit() and qpos != -1):
        return None
    qdigit = text[qpos + 1:qpos + 2]
    if not qdigit.isdigit():
        return None
    return (int(year), int(qdigit))


def build_nav(prev, decoded, state_quarter=None):
    """Return (record, refused_reason). `refused_reason` None means OK."""
    quarter = str(decoded.get("quarter") or "")
    base = Decimal(str(decoded.get("base_usd") or 0))
    pl = Decimal(str(decoded.get("pl_usd") or 0))
    closed_n = int(decoded.get("closed_count") or 0)
    missing_pl = int(decoded.get("closed_missing_pl") or 0)
    reference = base + pl

    if missing_pl > 0:
        return None, "closed rows without P/L: %d" % missing_pl
    if reference <= 0:
        return None, "reference nav nonpositive"

    sheet_key = quarter_key(quarter)
    state_key = quarter_key(state_quarter) if state_quarter else None
    prev = prev or {}
    prev_q = prev.get("sheet_quarter") or prev.get("quarter")
    prev_key = quarter_key(prev_q)

    keep_newer = bool(prev_key and sheet_key and prev_key > sheet_key
                      and (state_key is None or prev_key >= state_key))
    if keep_newer:
        nav = Decimal(str(prev["nav_usd"]))
        basis = "keep_newer_sheet"
        out_quarter = prev_q          # keep the quarter this value belongs to
    elif state_key and sheet_key and state_key > sheet_key:
        nav = base
        basis = "quarter_reset_pending_sheet"
        out_quarter = quarter
    else:
        # Same quarter (refresh) or a genuinely newer sheet.
        if (prev_key and sheet_key and prev_key == sheet_key
                and int(prev.get("closed_count") or 0) > closed_n):
            return None, ("closed_count would go backwards (%d < %d)"
                          % (closed_n, int(prev.get("closed_count") or 0)))
        nav = reference
        basis = "sheet_reference"
        out_quarter = quarter

    seq = int(prev.get("seq") or 0) + 1
    record = {
        "schema_version": SCHEMA,
        "quarter": out_quarter,
        "sheet_quarter": out_quarter,
        "nav_usd": str(nav),
        "nav_basis": basis,
        "closed_count": closed_n,
        "published_at": dt.datetime.now(dt.timezone.utc)
                          .isoformat().replace("+00:00", "Z"),
        "seq": seq,
    }
    return record, None


def publish(record, path):
    """Atomic write (tmp + replace)."""
    import os
    import tempfile
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".nav_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--decoded", required=True, help="decoded table JSON")
    ap.add_argument("--nav", required=True, help="published nav JSON (in/out)")
    ap.add_argument("--state-quarter", default=None,
                    help="quarter already announced upstream, if newer than the sheet")
    ap.add_argument("--out", default=None, help="write here instead of --nav")
    a = ap.parse_args(argv)

    with open(a.decoded, encoding="utf-8") as fh:
        decoded = json.load(fh)
    try:
        with open(a.nav, encoding="utf-8") as fh:
            prev = json.load(fh)
    except (OSError, ValueError):
        prev = None

    record, reason = build_nav(prev, decoded, a.state_quarter)
    if reason:
        print("REFUSED: " + reason)
        return 1
    target = a.out or a.nav
    publish(record, target)
    print(json.dumps({"published": target, "nav_usd": record["nav_usd"],
                      "quarter": record["quarter"], "seq": record["seq"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
