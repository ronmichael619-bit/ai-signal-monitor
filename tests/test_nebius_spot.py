"""Nebius live spot: hourly prices folded into daily readings, and into the fact pack."""

from __future__ import annotations

import json
from datetime import date

import pytest

from conftest import daily_points, seed_daily
from monitor import analysis
from monitor.collectors import nebius_spot as ns

TODAY = date(2026, 12, 1)


def _series(platform: str, region: str, points: list[tuple[str, float]]) -> dict:
    return {"skuId": f"sku-{platform}-{region}", "region": region, "currency": "usd",
            "productTitle": "Preemptible NVIDIA H100 NVLink", "unitTitle": "GPU hour",
            "computeInstance": {"platform": platform},
            "points": [{"timestamp": ts, "value": str(v)} for ts, v in points]}


def _hours(day: str, values: list[float]) -> list[tuple[str, float]]:
    return [(f"{day}T{h:02d}:00:00Z", v) for h, v in enumerate(values)]


ITEMS = [
    _series("gpu-h100-sxm", "eu-north1",
            _hours("2026-11-29", [0.79] * 12 + [1.00] * 12)   # half the day on the floor
            + _hours("2026-11-30", [1.10] * 5)                # partial day: skipped
            + _hours("2026-12-01", [2.00] * 24)),             # today, incomplete: skipped
    _series("gpu-h100-sxm", "us-central1", _hours("2026-11-29", [1.20] * 24)),
    _series("cpu-d3", "eu-north1", _hours("2026-11-29", [0.05] * 24)),  # not a GPU
]


def test_hourly_prices_become_daily_readings():
    obs = {(o.metric_key, o.ts.date().isoformat()): o for o in
           ns.observations(ITEMS, TODAY, ns.DEFAULT_FLOORS)}
    day = "2026-11-29"
    assert obs[("spot.h100.nebius.eu-north1", day)].value == pytest.approx(0.895)
    assert obs[("spot.h100.nebius.eu-north1.floor_hours", day)].value == 12
    assert obs[("spot.h100.nebius.us-central1.floor_hours", day)].value == 0
    assert obs[("spot.h100.nebius.avg", day)].value == pytest.approx(1.0475)
    assert obs[("spot.h100.nebius.floor_share", day)].value == pytest.approx(0.25)
    assert obs[("spot.h100.nebius.avg", day)].meta["regions"] == 2
    days = {d for _, d in obs}
    assert days == {day}, "partial and current days must not be stored"
    assert not any(k.startswith("spot.d3") or ".cpu" in k for k, _ in obs)


def test_a_gpu_without_a_known_floor_still_gets_its_price():
    items = [_series("gpu-rtx6000-a", "uk-south2", _hours("2026-11-29", [1.5] * 24))]
    keys = {o.metric_key for o in ns.observations(items, TODAY, ns.DEFAULT_FLOORS)}
    assert keys == {"spot.rtx6000.nebius.uk-south2", "spot.rtx6000.nebius.avg"}


def test_the_fact_pack_carries_spot_and_floor_time(conn, cfg):
    as_of = date(2026, 11, 30)
    seed_daily(conn, "spot.h100.nebius.avg", daily_points(as_of, 40, 1.20, -0.01))
    seed_daily(conn, "spot.h100.nebius.floor_share", daily_points(as_of, 40, 0.0, 0.02))
    seed_daily(conn, "spot.h100.nebius.eu-north1", daily_points(as_of, 40, 1.20, -0.01))
    seed_daily(conn, "spot.h100.nebius.eu-north1.floor_hours", daily_points(as_of, 40, 0, 0.5))
    facts = analysis.build_facts(conn, cfg, as_of)
    json.dumps(facts, ensure_ascii=False)
    metrics = {m["key"]: m for m in facts["metrics"]}
    spot = metrics["nebius_spot_h100"]["trend"]
    assert spot["now"] == 0.81 and spot["chg28_pct"] < 0
    floor = metrics["nebius_spot_floor_pct_h100"]["trend"]
    assert floor["now"] > floor["d28"] and "chg28" in floor and "chg28_pct" not in floor
    region = facts["nebius_spot_regions"][0]
    assert region == {"gpu": "H100", "region": "eu-north1", "date": "2026-11-30",
                      "avg": 0.81, "floor_hours": 19}
