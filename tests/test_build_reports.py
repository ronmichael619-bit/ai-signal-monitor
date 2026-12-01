"""The reports branch: what a run publishes for the daily brief to read."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "build_reports", Path(__file__).resolve().parent.parent / "scripts" / "build_reports.py")
build_reports = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_reports)


def _outputs(root: Path) -> Path:
    out = root / "output"
    (out / "analysis").mkdir(parents=True)
    (out / "daily").mkdir()
    for day in ("2026-11-30", "2026-12-01"):
        (out / "analysis" / f"facts_{day}.json").write_text(json.dumps({"as_of": day}), "utf-8")
        (out / "daily" / f"{day}.txt").write_text(f"סיכום {day}", "utf-8")
        (out / f"snapshot_{day}.json").write_text("{}", "utf-8")
    (out / "dashboard.html").write_text("<html></html>", "utf-8")
    return out


def test_the_newest_day_becomes_latest(tmp_path):
    out = tmp_path / "reports"
    env = {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "42"}
    collectors = [{"collector": "gpu_prices", "status": "ok", "rows": 60}]
    build_reports.build(_outputs(tmp_path), out, collectors, env)

    assert json.loads((out / "latest" / "facts.json").read_text("utf-8"))["as_of"] == "2026-12-01"
    assert (out / "facts" / "2026-12-01.json").exists()
    assert not (out / "facts" / "2026-11-30.json").exists()  # already on the branch
    assert (out / "latest" / "daily.txt").read_text("utf-8") == "סיכום 2026-12-01"
    assert (out / "latest" / "dashboard.html").exists()
    meta = json.loads((out / "latest" / "meta.json").read_text("utf-8"))
    assert meta["as_of"] == "2026-12-01"
    assert meta["run_url"].endswith("/owner/repo/actions/runs/42")
    assert meta["facts_url"] == "https://raw.githubusercontent.com/owner/repo/reports/latest/facts.json"
    assert meta["collectors"] == collectors
    assert "owner/repo" in (out / "README.md").read_text("utf-8")


def test_no_fact_pack_is_an_error(tmp_path):
    (tmp_path / "output" / "analysis").mkdir(parents=True)
    with pytest.raises(SystemExit):
        build_reports.build(tmp_path / "output", tmp_path / "reports", [], {})
