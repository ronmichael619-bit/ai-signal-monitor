"""Fixtures: an in-memory database and a config that mirrors the real one."""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor import db  # noqa: E402
from monitor.models import Observation, Tag  # noqa: E402


@pytest.fixture(autouse=True)
def _never_touch_the_real_desktop(tmp_path, monkeypatch):
    """Keep every test out of the user's real home directory.

    This is not hypothetical: an earlier version of the archive tests wrote
    fixture data straight onto the Desktop, overwriting the published history
    page with a synthetic straight line. Nobody noticed until the numbers were
    read as real. Applied to every test, not just the archive ones.
    """
    fake_home = tmp_path / "fake-home"
    (fake_home / "Desktop").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    db.migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def as_of() -> date:
    return date(2026, 8, 6)


@pytest.fixture
def cfg() -> dict:
    return {
        "history": {"min_observations": 60, "rolling_window_days": 90, "staleness_days": 4},
        "axes": {
            "z_move": 1.0, "fallback_pct_move": 5.0, "lookback_days": 7,
            "primary_sku": "h100",
            "availability": {"weights": {
                "listings_vast": 0.50, "spot_ratio_azure": 0.20,
                "spot_ratio_coreweave": 0.20, "preemptible_ratio_nebius": 0.10}},
        },
        "state_machine": {"confirm_days": 3, "min_axes": 3},
        "gpu": {
            "skus": {"h100": ["H100"], "b200": ["B200"]},
            "providers": {
                "vast": {"tier": "neocloud"}, "together": {"tier": "neocloud"},
                "azure": {"tier": "hyperscaler"},
            },
        },
        "market": {"physical": ["VRT", "ETN"], "reference": ["NVDA"], "thin": []},
        "signals": {
            "token_volume_normalized": {"mix_shift_share": 0.40},
            "basket_relative": {"window_days": 20},
            "residual_gap": {"max_age_days": 120},
        },
        "alerts": {
            "digest": {"enabled": True, "style": "brief",
                       "max_numbers": 4, "min_move_pct": 2.0},
            "urgent": {"enabled": True, "min_hold_days": 3, "max_per_week": 3,
                       "states": ["DEMAND_CRACK", "DEMAND_TIGHTENING", "MARGIN_COMPRESSION"]},
        },
    }


def seed_daily(conn, metric_key: str, points, tag: Tag = Tag.FACT, source: str = "test"):
    """Insert raw observations for (date, value) pairs and normalize them."""
    from monitor.collect import normalize_daily

    observations = [
        Observation(
            source=source, metric_key=metric_key,
            ts=datetime.combine(
                d if isinstance(d, date) else date.fromisoformat(d), time.min, tzinfo=timezone.utc),
            value=v, unit="", tag=tag,
        )
        for d, v in points
    ]
    db.insert_observations(conn, observations)
    last = max(
        (d if isinstance(d, date) else date.fromisoformat(d)) for d, _ in points
    )
    normalize_daily(conn, last)


def daily_points(end: date, days: int, start: float, step: float):
    """A clean daily series ending at `end`, oldest first."""
    return [((end - timedelta(days=days - 1 - i)).isoformat(), start + step * i)
            for i in range(days)]
