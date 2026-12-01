"""Assemble the files the "reports" branch carries, from one run's outputs.

    python scripts/build_reports.py --out DIR

DIR is a checkout of the reports branch (or an empty folder for the first
run). The script writes:

    latest/facts.json       the fact pack: what the daily neocloud brief reads
    latest/snapshot.json    state, signals and collector statuses
    latest/daily.txt        the Hebrew daily summary
    latest/dashboard.html   the dashboard and its history page
    latest/history.html
    latest/meta.json        when and where this was produced, per-collector results
    facts/<date>.json       one file per day; the day's last run wins
    daily/<date>.txt
    README.md

Only the newest day is copied: run.py writes the current day's files, and the
older ones are already on the branch from earlier runs.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "output"
DB_PATH = ROOT / "data" / "monitor.db"

README = """\
# ai-signal-monitor — reports

This branch is written by the `daily-signal-run` workflow after every run.
Nothing here is edited by hand.

ענף זה נכתב אוטומטית אחרי כל ריצה של המוניטור. אין לערוך אותו ידנית.

| File | What it is |
|---|---|
| `latest/facts.json` | The fact pack: every computed number, with trends over 7/28/84 days, the current price board, repricings, equities and data-quality issues. The daily brief reads this file. |
| `latest/snapshot.json` | System state, signals and collector statuses. |
| `latest/daily.txt` | The Hebrew daily summary. |
| `latest/dashboard.html`, `latest/history.html` | The dashboard pages (download to view). |
| `latest/meta.json` | When the run happened, a link to it, and each collector's result. |
| `facts/<date>.json`, `daily/<date>.txt` | One file per day (the day's last run). |

Raw URL of the fact pack:
https://raw.githubusercontent.com/{repo}/reports/latest/facts.json
"""


def newest(folder: Path, pattern: str) -> Path | None:
    """The file matching `pattern` whose name sorts last (names carry ISO dates)."""
    files = sorted(folder.glob(pattern))
    return files[-1] if files else None


def collector_results(db_path: Path) -> list[dict]:
    """Each collector's most recent run, from the database."""
    if not db_path.exists():
        return []
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT collector, status, rows, message, started_at FROM collector_runs"
            " WHERE id IN (SELECT MAX(id) FROM collector_runs GROUP BY collector)"
            " ORDER BY collector").fetchall()
    finally:
        conn.close()
    return [{"collector": c, "status": s, "rows": n, "started_at": t,
             "message": (m or "")[:300]} for c, s, n, m, t in rows]


def build(output: Path, out: Path, collectors: list[dict],
          env: dict[str, str] | None = None) -> list[Path]:
    """Copy the newest outputs into `out`; return the files written."""
    env = os.environ if env is None else env
    facts = newest(output / "analysis", "facts_*.json")
    if facts is None:
        raise SystemExit(f"no fact pack under {output / 'analysis'}; run scripts/analysis.py facts")
    day = facts.stem.removeprefix("facts_")

    copies = [(facts, "latest/facts.json"), (facts, f"facts/{day}.json")]
    daily = output / "daily" / f"{day}.txt"
    if daily.exists():
        copies += [(daily, "latest/daily.txt"), (daily, f"daily/{day}.txt")]
    snapshot = output / f"snapshot_{day}.json"
    if snapshot.exists():
        copies.append((snapshot, "latest/snapshot.json"))
    for name in ("dashboard.html", "history.html"):
        if (output / name).exists():
            copies.append((output / name, f"latest/{name}"))

    written = []
    for src, rel in copies:
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        written.append(target)

    repo = env.get("GITHUB_REPOSITORY", "")
    run_url = (f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{repo}"
               f"/actions/runs/{env['GITHUB_RUN_ID']}") if env.get("GITHUB_RUN_ID") else None
    meta = {
        "as_of": day,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_url": run_url,
        "facts_url": (f"https://raw.githubusercontent.com/{repo}/reports/latest/facts.json"
                      if repo else None),
        "collectors": collectors,
    }
    meta_path = out / "latest" / "meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    readme = out / "README.md"
    readme.write_text(README.replace("{repo}", repo or "<owner>/<repo>"), encoding="utf-8")
    return written + [meta_path, readme]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="checkout of the reports branch")
    parser.add_argument("--db", default=str(DB_PATH))
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    written = build(OUTPUT, Path(args.out), collector_results(Path(args.db)))
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
