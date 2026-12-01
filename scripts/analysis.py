#!/usr/bin/env python
"""Weekly analysis helpers, run by the scheduled analysis task.

    python scripts/analysis.py facts                    write today's fact pack, print its path
    python scripts/analysis.py check  ANALYSIS.md       list numbers the pack does not support
    python scripts/analysis.py publish ANALYSIS.md      check, then render and publish the page

ANALYSIS.md is expected at output/analysis/analysis_<YYYY-MM-DD>.md; its fact
pack is output/analysis/facts_<same date>.json unless --facts says otherwise.
Exit code 1 from check/publish means numbers were found that the pack does
not contain: fix the text, do not publish around it.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run  # noqa: E402
from monitor import analysis, db  # noqa: E402


def _facts_for(md: Path, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    m = re.search(r"(\d{4}-\d{2}-\d{2})", md.name)
    day = m.group(1) if m else date.today().isoformat()
    return analysis.OUT_DIR / f"facts_{day}.json"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("facts")
    f.add_argument("--as-of", default=None)
    for name in ("check", "publish"):
        p = sub.add_parser(name)
        p.add_argument("analysis")
        p.add_argument("--facts", default=None)
    args = parser.parse_args()
    cfg = run.load_config()

    if args.cmd == "facts":
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        conn = db.connect(ROOT / "data" / "monitor.db")
        try:
            db.migrate(conn)
            path = analysis.write_facts(analysis.build_facts(conn, cfg, as_of))
        finally:
            conn.close()
        print(path)
        return 0

    md = Path(args.analysis)
    facts_path = _facts_for(md, args.facts)
    if not facts_path.exists():
        print(f"fact pack not found: {facts_path} -- run `python scripts/analysis.py facts` first")
        return 2
    if args.cmd == "check":
        import json

        problems = analysis.check_text(md.read_text(encoding="utf-8"),
                                       json.loads(facts_path.read_text(encoding="utf-8")))
    else:
        problems, written = analysis.publish(md, facts_path, cfg)
    if problems:
        print(f"{len(problems)} number(s) not found in {facts_path.name}:")
        for p in problems:
            print(f"  {p['number']!r}  ...{p['context']}...")
        return 1
    if args.cmd == "check":
        print("all numbers are in the fact pack")
    else:
        for path in written:
            print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
