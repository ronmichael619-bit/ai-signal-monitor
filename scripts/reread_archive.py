#!/usr/bin/env python
"""Re-read archived pages (data/pages/) with today's parsers.

Every scraped page is kept for 120 days for exactly this: when a site changes
its layout and a parser goes silent or misreads, fixing the parser fixes the
future, and this script fixes the past.

For each (day, provider) with an archived page, the page is parsed again and
compared with what the database holds for that provider on that day:

  missing   the reading is inserted (it was lost to the broken parser)
  differs   the stored value is corrected; `meta.corrected_from` keeps the old
  vanished  a stored reading the page does not support (e.g. a price picked up
            from a neighbouring table) becomes a NULL with an error, so the
            day shows as a gap instead of a wrong number

Nothing is deleted, and nothing is touched without --apply, which takes a
backup first. Afterwards: python run.py --rebuild --no-collect --no-email

    python scripts/reread_archive.py                       dry run, all providers
    python scripts/reread_archive.py together crusoe       dry run, two providers
    python scripts/reread_archive.py --apply               write
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from monitor.collectors import gpu_prices  # noqa: E402

PROVIDERS = ("together", "nebius", "crusoe", "coreweave", "runpod", "lambda")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("providers", nargs="*", default=list(PROVIDERS))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--since", default="0000-00-00")
    parser.add_argument("--db", default=str(ROOT / "data" / "monitor.db"))
    parser.add_argument("--pages", default=str(ROOT / "data" / "pages"))
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    skus = yaml.safe_load((ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))["gpu"]["skus"]
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

    plan: list[tuple[str, ...]] = []   # (action, day, provider, key, old, new)
    inserts, updates = [], []
    for day_dir in sorted(Path(args.pages).iterdir()):
        if not day_dir.is_dir() or day_dir.name < args.since:
            continue
        day = date.fromisoformat(day_dir.name)
        for provider in args.providers:
            page = day_dir / f"{provider}.html.gz"
            if not page.exists():
                continue
            try:
                html = gzip.open(page, "rt", encoding="utf-8", errors="replace").read()
            except (EOFError, OSError) as exc:
                html, why = "", type(exc).__name__
            else:
                why = f"{len(html)} bytes"
            if len(html) < gpu_prices.MIN_PAGE_BYTES:
                # Truncated or empty: a run interrupted mid-write (fixed since in
                # archive_page). That day keeps whatever the database has.
                print(f"skipping unusable archive {page.relative_to(ROOT)} ({why})")
                continue
            parsed = {o.metric_key: o for o in getattr(gpu_prices, f"parse_{provider}")(html, skus, day)
                      if o.value is not None}
            stored = {r["metric_key"]: r for r in conn.execute(
                "SELECT id, metric_key, value, meta FROM raw_observations WHERE source = ?"
                " AND substr(ts,1,10) = ? AND metric_key NOT LIKE '%.collector_status'",
                (provider, day.isoformat()))}
            reread = {"reread_from": f"data/pages/{day.isoformat()}/{provider}.html.gz",
                      "reread_at": stamp}

            for key, obs in parsed.items():
                row = stored.get(key)
                if row is None:
                    obs.meta.update(reread)
                    inserts.append(obs)
                    plan.append(("insert", day.isoformat(), provider, key, "", f"{obs.value:g}"))
                elif row["value"] is None or abs(row["value"] - obs.value) > 1e-9:
                    if key.startswith("layout."):
                        continue  # a fingerprint is what the page looked like then; leave it
                    meta = _meta(row["meta"])
                    meta.update({"corrected_from": row["value"], **reread,
                                 "correction": "value re-read from the archived page"})
                    updates.append((obs.value, None, json.dumps(meta, ensure_ascii=False,
                                                                sort_keys=True), row["id"]))
                    plan.append(("correct", day.isoformat(), provider, key,
                                 f"{row['value']}", f"{obs.value:g}"))
            for key, row in stored.items():
                if key in parsed or row["value"] is None or key.startswith("layout."):
                    continue
                meta = _meta(row["meta"])
                meta.update({"superseded_value": row["value"], **reread})
                updates.append((None, "superseded: not on the archived page when re-read "
                                      "(the old parser read it from elsewhere on the page)",
                                json.dumps(meta, ensure_ascii=False, sort_keys=True), row["id"]))
                plan.append(("vanish", day.isoformat(), provider, key, f"{row['value']:g}", "NULL"))

    counts: dict[tuple[str, str], int] = {}
    for action, _day, provider, *_rest in plan:
        counts[(provider, action)] = counts.get((provider, action), 0) + 1
    for (provider, action), n in sorted(counts.items()):
        print(f"{provider:10s} {action:8s} {n}")
    for row in [p for p in plan if p[0] != "insert"][:40]:
        print("  ", *row)
    if not plan:
        print("nothing to do -- the database already matches every archived page")
        return 0
    if not args.apply:
        print("\ndry run -- re-run with --apply to write")
        return 0

    backup = Path(args.db).resolve().parent / "backup" / f"monitor-before-reread-{datetime.now():%Y%m%d-%H%M%S}.db"
    backup.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(backup)
    conn.backup(dst)
    dst.close()
    print(f"backup: {backup}")

    from monitor import db

    with conn:
        conn.executemany("UPDATE raw_observations SET value = ?, error = ?, meta = ? WHERE id = ?", updates)
    written = db.insert_observations(conn, inserts)
    print(f"inserted {written}, corrected or superseded {len(updates)}.\n"
          "next: python run.py --rebuild --no-collect --no-email")
    return 0


def _meta(raw: str | None) -> dict:
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}


if __name__ == "__main__":
    sys.exit(main())
