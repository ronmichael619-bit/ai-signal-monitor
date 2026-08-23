"""Token demand and token pricing from OpenRouter.

Two surfaces, with very different reliability:

  /api/v1/models                      documented, public, stable
  /api/frontend/v1/rankings/{models,apps}   undocumented, powers the rankings
                                            page, no stability contract

The rankings endpoints are the only free source of actual token volume, so they
are worth using — carefully. If they break, prices still land and the demand
panel shows explicit gaps.

Two traps, both paid for once already in an earlier build:

  1. A payload appears to span weeks, but only the most recent completed day is
     a full model panel. Other dates carry a handful of model *launch* rows.
     Summing those produced a daily total of 114k tokens against a real 1.77T.
  2. Rows dated today are a partial day. Storing them freezes a half-counted
     figure as the day's total, because raw rows are append-only.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any

from monitor.collectors.base import Collector, get, make_client, payload_hash
from monitor.models import Observation, Tag

log = logging.getLogger(__name__)

MODELS_URL = "https://openrouter.ai/api/v1/models"
RANKINGS_URL = "https://openrouter.ai/api/frontend/v1/rankings/models"
APPS_URL = "https://openrouter.ai/api/frontend/v1/rankings/apps"

VOLUME_FIELDS = {
    "completion": "total_completion_tokens",
    "prompt": "total_prompt_tokens",
    "requests": "count",
    "reasoning": "total_native_tokens_reasoning",
}


def _ts(day: str | date) -> datetime:
    d = day if isinstance(day, date) else date.fromisoformat(str(day)[:10])
    return datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc)


def _to_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def is_open_weight(slug: str, prefixes: list[str]) -> bool:
    return any(slug.startswith(p) for p in prefixes)


# ---------------------------------------------------------------------------
# Model prices
# ---------------------------------------------------------------------------


def parse_models(payload: dict, cfg: dict, as_of: date) -> list[Observation]:
    """Per-model input and output price, in USD per million tokens."""
    prefixes = cfg.get("openweight_prefixes") or []
    digest = payload_hash(len(payload.get("data") or []))
    out: list[Observation] = []
    for model in payload.get("data") or []:
        model_id = model.get("id")
        pricing = model.get("pricing") or {}
        if not model_id:
            continue
        # hugging_face_id is the reliable open-weight signal; the prefix list
        # is only a fallback for models that omit it.
        hf = model.get("hugging_face_id")
        open_weight = bool(hf) or is_open_weight(model_id, prefixes)
        meta = {
            "model": model_id,
            "canonical_slug": model.get("canonical_slug"),
            "context_length": model.get("context_length"),
            "open_weight": open_weight,
            "open_weight_signal": "hugging_face_id" if hf else "prefix",
        }
        for side, field in (("output", "completion"), ("input", "prompt")):
            per_token = _to_float(pricing.get(field))
            if per_token is None or per_token <= 0:
                continue  # free or unpriced: absent, not zero
            out.append(Observation(
                source="openrouter", metric_key=f"tokens.price.{model_id}.{side}",
                ts=_ts(as_of), value=per_token * 1_000_000, unit="usd_per_mtok",
                tag=Tag.FACT, meta=meta, raw_payload_hash=digest, collector_version="1",
            ))
    return out


# ---------------------------------------------------------------------------
# Token volume
# ---------------------------------------------------------------------------


def parse_volume(payloads: list[dict], cfg: dict, as_of: date) -> list[Observation]:
    """Per-model, per-day volume for completed days with a full model panel."""
    prefixes = cfg.get("openweight_prefixes") or []
    min_models = int(cfg.get("min_panel_models") or 50)
    min_ratio = float(cfg.get("min_panel_ratio") or 0.5)

    merged: dict[tuple[str, str, str], dict] = {}
    for payload in payloads:
        for row in (payload or {}).get("data") or []:
            slug, day = row.get("model_permaslug"), str(row.get("date") or "")[:10]
            if not slug or len(day) != 10 or day >= as_of.isoformat():
                continue  # partial day, or unusable row
            merged[(slug, str(row.get("variant") or "standard"), day)] = row

    if not merged:
        return []

    per_day = Counter(day for _slug, _variant, day in merged)
    widest = max(per_day.values())
    complete = {d for d, n in per_day.items() if n >= max(min_models, widest * min_ratio)}
    partial = sorted(set(per_day) - complete)
    if partial:
        log.info("openrouter: ignoring %d date(s) with a partial model panel (%s) -- "
                 "these are launch rows, not daily totals",
                 len(partial), ", ".join(partial[:4]) + ("..." if len(partial) > 4 else ""))

    digest = payload_hash(sorted(complete))
    out: list[Observation] = []
    for (slug, variant, day), row in sorted(merged.items()):
        if day not in complete:
            continue
        meta = {
            "model": slug, "variant": variant, "is_free": variant == "free",
            "open_weight": is_open_weight(slug, prefixes),
            "panel_models": per_day[day],
        }
        for suffix, field in VOLUME_FIELDS.items():
            value = _to_float(row.get(field))
            if value is None or value <= 0:
                continue  # absent is not zero
            out.append(Observation(
                source="openrouter",
                metric_key=f"tokens.volume.{slug}:{variant}.{suffix}",
                ts=_ts(day), value=value,
                unit="requests" if suffix == "requests" else "tokens",
                tag=Tag.FACT, meta=meta, raw_payload_hash=digest, collector_version="1",
            ))
    return out


def parse_apps(payload: dict, as_of: date) -> list[Observation]:
    """Top-app volume. Used to detect concentration, not to measure demand.

    These are cumulative window totals rather than a daily series, so they are
    stored as a concentration reading: when one app is a large share of the
    platform, its churn looks exactly like a demand crack.
    """
    data = (payload or {}).get("data") or {}
    rows = data.get("day") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return []

    totals: list[tuple[str, float]] = []
    for row in rows:
        tokens = _to_float(row.get("total_tokens"))
        app = (row.get("app") or {}).get("name") or f"app_{row.get('app_id')}"
        if tokens and tokens > 0:
            totals.append((str(app), tokens))
    if not totals:
        return []

    digest = payload_hash(len(totals))
    grand = sum(t for _a, t in totals)
    top_share = max(t for _a, t in totals) / grand if grand else None
    out = [Observation(
        source="openrouter", metric_key="tokens.apps.top20_total", ts=_ts(as_of),
        value=grand, unit="tokens", tag=Tag.FACT,
        meta={"apps": len(totals), "window": "day"},
        raw_payload_hash=digest, collector_version="1",
    )]
    if top_share is not None:
        leader = max(totals, key=lambda t: t[1])[0]
        out.append(Observation(
            source="openrouter", metric_key="tokens.apps.top1_share", ts=_ts(as_of),
            value=top_share, unit="fraction", tag=Tag.PROXY,
            meta={"leader": leader,
                  "note": "concentration: one app churning can mimic a demand crack"},
            raw_payload_hash=digest, collector_version="1",
        ))
    return out


class OpenRouterCollector(Collector):
    name = "openrouter"
    version = "1"
    source_url = MODELS_URL

    def enabled(self) -> tuple[bool, str]:
        cfg = self.config.get("openrouter") or {}
        if not cfg.get("enabled", True):
            return False, "disabled in config"
        return True, ""

    def fetch(self, as_of: date) -> list[Observation]:
        cfg = self.config.get("openrouter") or {}
        out: list[Observation] = []

        with make_client(timeout=45) as client:
            # Prices: documented endpoint, treated as required.
            payload = get(client, cfg.get("models_url") or MODELS_URL, retries=1).json()
            prices = parse_models(payload, cfg, as_of)
            out.extend(prices)
            log.info("openrouter: %d model prices", len(prices) // 2)

            # Volume: undocumented, so a failure degrades rather than raises.
            payloads = []
            for view in ("month", "week"):
                try:
                    resp = get(client, cfg.get("rankings_url") or RANKINGS_URL,
                               params={"view": view}, retries=1)
                    payloads.append(resp.json())
                except Exception as exc:  # noqa: BLE001
                    log.info("openrouter: volume view=%s unavailable (%s)", view, exc)
            volume = parse_volume(payloads, cfg, as_of) if payloads else []
            if volume:
                days = {o.ts.date().isoformat() for o in volume}
                log.info("openrouter: %d volume rows across %d completed day(s) (%s)",
                         len(volume), len(days), ", ".join(sorted(days)))
                out.extend(volume)
            else:
                log.warning("openrouter: no token volume -- demand axis will show a gap")
                out.append(self.failure_row(
                    as_of, "rankings endpoint returned no usable volume",
                    "tokens.volume.collector_status"))

            try:
                apps = parse_apps(get(client, cfg.get("apps_url") or APPS_URL,
                                      params={"view": "week"}, retries=1).json(), as_of)
                out.extend(apps)
            except Exception as exc:  # noqa: BLE001
                log.info("openrouter: apps rankings unavailable (%s)", exc)

        return out
