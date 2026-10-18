#!/usr/bin/env python
"""Relabel Together prices stored one column to the left (2026-09-03 onwards).

What happened: on 2026-09-03 Together added a "Preemptible Compute" column in
front of the on-demand price. The old parser mapped cells by position, so each
price was stored under the term to its left:

    stored as            was actually
    ondemand             preemptible
    commit_7_30d         ondemand
    commit_31_90d        commit_7_30d   (the page now says "3-30 days")
    commit_91_180d       commit_31_90d
    commit_181d_plus     commit_91_180d

The fix is applied per (SKU, day) only where the stored values show the
signature of the slip -- "on-demand" cheaper than a 7-30 day commitment, which
a real term structure never does. That makes the script idempotent: once a
day is corrected its curve is monotonic and it is left alone.

Raw rows are relabelled, not rewritten: the value, timestamp and fetch time
stay as observed, and `meta` records the key each row was first stored under.

    python scripts/fix_together_column_shift.py            dry run
    python scripts/fix_together_column_shift.py --apply    write (backs up first)

Afterwards: python run.py --rebuild --no-collect --no-email
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "monitor.db"
SINCE = "2026-09-03"

SHIFT = {
    "ondemand": "preemptible",
    "commit_7_30d": "ondemand",
    "commit_31_90d": "commit_7_30d",
    "commit_91_180d": "commit_31_90d",
    "commit_181d_plus": "commit_91_180d",
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--db", default=str(DB))
    args = parser.parse_args()
    # The project path is Hebrew; the Windows console codepage cannot print it.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, metric_key, substr(ts,1,10) AS day, value, meta FROM raw_observations"
        " WHERE source = 'together' AND metric_key LIKE 'price.%.together.%'"
        " AND substr(ts,1,10) >= ? AND value IS NOT NULL",
        (SINCE,),
    ).fetchall()

    groups: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        sku = row["metric_key"].split(".")[1]
        groups[(sku, row["day"])].append(row)

    plan: list[tuple[int, str, str]] = []
    for (sku, day), items in sorted(groups.items()):
        by_term = {r["metric_key"].split(".")[-1]: r for r in items}
        if "preemptible" in by_term:
            continue  # already stored by the header-aware parser
        od, short = by_term.get("ondemand"), by_term.get("commit_7_30d")
        if not od or not short or od["value"] >= short["value"]:
            continue  # no slip signature: leave it as observed
        for term, row in by_term.items():
            new_term = SHIFT.get(term)
            if new_term:
                plan.append((row["id"], row["metric_key"], f"price.{sku}.together.{new_term}"))

    days = sorted({k[1] for k in groups})
    affected = sorted({(k.split(".")[1]) for _i, k, _n in plan})
    print(f"together rows since {SINCE}: {len(rows)} across {len(days)} day(s)")
    print(f"rows to relabel: {len(plan)} (SKUs: {', '.join(affected) or 'none'})")
    for _id, old, new in plan[:6]:
        print(f"  {old}  ->  {new}")
    if not plan:
        print("nothing to do")
        return 0
    if not args.apply:
        print("\ndry run -- re-run with --apply to write")
        return 0

    backup = (Path(args.db).resolve().parent / "backup"
              / f"monitor-before-together-fix-{datetime.now():%Y%m%d-%H%M%S}.db")
    backup.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(backup)
    conn.backup(dst)
    dst.close()
    print(f"backup: {backup}")

    stamp = datetime.now().isoformat(timespec="seconds")
    with conn:
        # Two passes so no intermediate key collides with the UNIQUE constraint.
        for row_id, _old, new in plan:
            conn.execute("UPDATE raw_observations SET metric_key = ? WHERE id = ?",
                         (f"tmp::{new}", row_id))
        for row_id, old, new in plan:
            meta_raw = conn.execute("SELECT meta FROM raw_observations WHERE id = ?",
                                    (row_id,)).fetchone()["meta"]
            try:
                meta = json.loads(meta_raw or "{}")
            except json.JSONDecodeError:
                meta = {}
            meta.update({"stored_as": old, "relabelled_at": stamp,
                         "relabel_reason": "positional parse after Together added a "
                                           "Preemptible Compute column (2026-09-03)",
                         "term": new.split(".")[-1]})
            conn.execute("UPDATE raw_observations SET metric_key = ?, meta = ? WHERE id = ?",
                         (new, json.dumps(meta, ensure_ascii=False, sort_keys=True), row_id))
        # The daily layer is derived; drop the affected rows so the next full
        # normalisation rebuilds them from the corrected raw rows.
        conn.execute("DELETE FROM metrics_daily WHERE metric_key LIKE 'price.%.together.%'"
                     " AND date >= ?", (SINCE,))
    print(f"relabelled {len(plan)} rows.\n"
          "next: python run.py --rebuild --no-collect --no-email")
    return 0


if __name__ == "__main__":
    sys.exit(main())
