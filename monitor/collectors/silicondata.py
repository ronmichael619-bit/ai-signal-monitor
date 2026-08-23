"""Silicon Data — dormant until an API key exists.

Worth wiring now because it is the only source with real history (documented
from 2024-09-01) and the only forward curve available anywhere. Without it the
system is honest but cold: rolling signals stay INSUFFICIENT_HISTORY for about
two months from a standing start.

Endpoint shapes are taken from the public documentation at
docs.silicondata.com. They are unverified against a live response because that
requires a paid subscription, so this code is written defensively and any
unexpected shape is logged and skipped rather than guessed at.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from monitor.collectors.base import Collector, make_client
from monitor.models import Observation, Tag

log = logging.getLogger(__name__)


def _points(payload: Any) -> list[tuple[str, float]]:
    """Pull (date, value) pairs out of whatever envelope is returned."""
    if isinstance(payload, dict):
        for field in ("data", "results", "values", "series", "points"):
            if field in payload:
                return _points(payload[field])
        return []
    if not isinstance(payload, list):
        return []
    out: list[tuple[str, float]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        day = next((str(item[f])[:10] for f in ("date", "day", "as_of", "asOf") if item.get(f)), None)
        value = next((float(item[f]) for f in ("value", "index", "price", "level", "close")
                      if isinstance(item.get(f), (int, float))), None)
        if day and value is not None:
            out.append((day, value))
    return out


class SiliconDataCollector(Collector):
    name = "silicondata"
    version = "1"
    source_url = "https://www.silicondata.com"

    def enabled(self) -> tuple[bool, str]:
        cfg = self.config.get("silicondata") or {}
        if not cfg.get("enabled", True):
            return False, "disabled in config"
        if not self.env.get("SILICONDATA_API_KEY"):
            return False, ("SILICONDATA_API_KEY not set; free GPU price series stand in, "
                           "and rolling signals wait for their own history")
        return True, ""

    def fetch(self, as_of: date) -> list[Observation]:
        cfg = self.config.get("silicondata") or {}
        base = (cfg.get("base_url") or "https://api.silicondata.com").rstrip("/")
        key = self.env["SILICONDATA_API_KEY"]
        # Documented convention: a negative reading means "not yet generated".
        sentinel = float(cfg.get("null_sentinel_below", 0))
        start = (as_of - timedelta(days=3650 if self.backfill_requested else 400)).isoformat()

        out: list[Observation] = []
        with make_client(timeout=45, headers={"Authorization": f"Bearer {key}"}) as client:
            for series_key, spec in (cfg.get("indices") or {}).items():
                path = spec.get("path") if isinstance(spec, dict) else str(spec)
                body = {"filter": {"period": f"{start.replace('-', '/')}-"
                                             f"{as_of.isoformat().replace('-', '/')}",
                                   "interval": "day"}}
                if isinstance(spec, dict) and spec.get("index_version"):
                    body["filter"]["index_version"] = spec["index_version"]
                try:
                    resp = client.post(base + path, json=body)
                    resp.raise_for_status()
                    points = _points(resp.json())
                except Exception as exc:  # noqa: BLE001
                    log.info("silicondata/%s: unavailable (%s)", series_key, exc)
                    continue
                if not points:
                    log.info("silicondata/%s: no recognisable data in response", series_key)
                    continue
                for day, value in points:
                    if value <= sentinel:
                        continue  # documented "not generated yet" marker
                    out.append(Observation(
                        source="silicondata", metric_key=f"silicondata.{series_key}",
                        ts=datetime.combine(date.fromisoformat(day), time.min, tzinfo=timezone.utc),
                        value=value, unit="index", tag=Tag.FACT,
                        meta={"spec": spec}, collector_version="1",
                    ))
                log.info("silicondata/%s: %d points", series_key, len(points))

        return out

    @property
    def backfill_requested(self) -> bool:
        return bool(self.env.get("BACKFILL"))
