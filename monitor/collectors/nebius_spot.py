"""Nebius live spot prices: the public hourly price feed behind its console.

Nebius stopped printing a preemptible rate on its pricing page on 2026-09-22.
Preemptible capacity is now sold at a live price that moves by the hour, per
GPU platform and region, between a floor and the on-demand price. The series
is public, no key needed:

    GET https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series
        ?filters.startTime=<ISO>&aggregation.granularity=GRANULARITY_HOUR_1
        &aggregation.method=METHOD_AVG_PRICE&pageSize=100

It returns about a week of hourly prices per (SKU, region). Every run stores
each complete UTC day it sees, so a fresh start begins with a week of history
and a missed run loses nothing younger than a week.

Per GPU, region and day:   spot.<gpu>.nebius.<region>              mean $/GPU-hour
                           spot.<gpu>.nebius.<region>.floor_hours  hours at the floor
Per GPU and day, all regions together:
                           spot.<gpu>.nebius.avg                   mean of the regions
                           spot.<gpu>.nebius.floor_share           share of region-hours
                                                                   at the floor (0..1)

What it means: spot is spare, interruptible capacity. A price resting on the
floor in many regions says capacity stands idle; a price near on-demand says
it does not. It measures slack, not contract prices.
"""

from __future__ import annotations

import logging
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from monitor.collectors.base import Collector, get, make_client
from monitor.models import Observation, Tag

log = logging.getLogger(__name__)

API = "https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series"
#: The floor prices Nebius's spot market has rested on since it opened.
DEFAULT_FLOORS = {"h100": 0.79, "h200": 0.79, "b200": 0.99, "b300": 0.99}
#: A day with fewer hourly prices than this is a partial day and is skipped.
MIN_HOURS = 20
_PLATFORM = re.compile(r"gpu-([a-z]+\d+)")  # gpu-h100-sxm, gpu-b200-sxm-a, gpu-rtx6000-a


def gpu_of(series: dict[str, Any]) -> str | None:
    platform = str((series.get("computeInstance") or {}).get("platform") or "").lower()
    m = _PLATFORM.match(platform)
    return m.group(1) if m else None


def hourly_by_day(items: list[dict[str, Any]], today: date) -> dict[tuple[str, str, str], list[float]]:
    """{(gpu, region, day): hourly prices} for UTC days before `today`."""
    out: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    for series in items:
        gpu, region = gpu_of(series), str(series.get("region") or "").lower()
        if not gpu or not region:
            continue
        for point in series.get("points") or []:
            try:
                ts = datetime.fromisoformat(str(point["timestamp"]).replace("Z", "+00:00"))
                value = float(point["value"])
            except (KeyError, TypeError, ValueError):
                continue
            day = ts.astimezone(timezone.utc).date()
            if day < today and value > 0:
                out[(gpu, region, day.isoformat())].append(value)
    return out


def observations(items: list[dict[str, Any]], today: date, floors: dict[str, float],
                 source: str = "nebius_spot", version: str = "1") -> list[Observation]:
    """Daily readings from the hourly series; pure, so it can be tested offline."""
    obs: list[Observation] = []
    per_gpu_day: dict[tuple[str, str], list[tuple[float, int, int]]] = defaultdict(list)

    def add(key: str, day: str, value: float, unit: str, meta: dict[str, Any]) -> None:
        obs.append(Observation(
            source=source, metric_key=key, value=value, unit=unit, tag=Tag.FACT, meta=meta,
            ts=datetime.combine(date.fromisoformat(day), time.min, tzinfo=timezone.utc),
            collector_version=version))

    for (gpu, region, day), prices in sorted(hourly_by_day(items, today).items()):
        if len(prices) < MIN_HOURS:
            continue
        floor = floors.get(gpu)
        at_floor = sum(1 for p in prices if floor is not None and p <= floor + 0.005)
        mean = statistics.fmean(prices)
        add(f"spot.{gpu}.nebius.{region}", day, round(mean, 4), "usd_per_gpu_hour",
            {"hours": len(prices), "min": min(prices), "max": max(prices), "floor": floor})
        if floor is not None:
            add(f"spot.{gpu}.nebius.{region}.floor_hours", day, float(at_floor), "hours",
                {"hours": len(prices), "floor": floor})
        per_gpu_day[(gpu, day)].append((mean, at_floor, len(prices)))

    for (gpu, day), regions in sorted(per_gpu_day.items()):
        add(f"spot.{gpu}.nebius.avg", day, round(statistics.fmean(m for m, _, _ in regions), 4),
            "usd_per_gpu_hour", {"regions": len(regions)})
        if floors.get(gpu) is not None:
            hours = sum(h for _, _, h in regions)
            add(f"spot.{gpu}.nebius.floor_share", day,
                round(sum(f for _, f, _ in regions) / hours, 4), "share",
                {"regions": len(regions), "hours": hours, "floor": floors[gpu]})
    return obs


class NebiusSpotCollector(Collector):
    name = "nebius_spot"
    version = "1"
    source_url = API

    def enabled(self) -> tuple[bool, str]:
        if not (self.config.get("nebius_spot") or {}).get("enabled", True):
            return False, "disabled in config"
        return True, ""

    def fetch(self, as_of: date) -> list[Observation]:
        cfg = self.config.get("nebius_spot") or {}
        floors = {**DEFAULT_FLOORS, **(cfg.get("floors") or {})}
        today = datetime.now(timezone.utc).date()
        start = datetime.combine(today - timedelta(days=int(cfg.get("days", 8))), time.min,
                                 tzinfo=timezone.utc)
        params: dict[str, Any] = {
            "filters.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aggregation.granularity": "GRANULARITY_HOUR_1",
            "aggregation.method": "METHOD_AVG_PRICE",
            "pageSize": 100,
        }
        items: list[dict[str, Any]] = []
        with make_client() as client:
            for _page in range(10):
                data = get(client, cfg.get("url", API), params=params).json()
                items += data.get("items") or []
                token = data.get("nextPageToken")
                if not token:
                    break
                params["pageToken"] = token
        if not items:
            raise ValueError("the spot-price feed returned no series")
        obs = observations(items, today, floors, self.name, self.version)
        if not obs:
            raise ValueError(f"{len(items)} series but no complete day of prices")
        return obs
