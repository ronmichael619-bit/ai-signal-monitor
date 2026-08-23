"""Derived signals.

Two rules run through everything here:

  - No absolute thresholds. A level is judged against the metric's own rolling
    history as a percentile or z-score, because what is extreme for H100 is
    ordinary for B200, and what was extreme last year is not this year.
  - No signal claims validity it has not earned. Until a metric has
    `history.min_observations` of its own daily history, its signal is emitted
    with `history_sufficient=False` and the dashboard says INSUFFICIENT_HISTORY.
"""

from __future__ import annotations

import logging
import statistics
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

import yaml

from monitor import db
from monitor.models import Direction, Signal, Tag

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
Point = tuple[str, float]


# ---------------------------------------------------------------------------
# Statistics over a metric's own history
# ---------------------------------------------------------------------------


def percentile_of(value: float, history: Sequence[float]) -> float | None:
    """Where `value` sits in its own past, 0-100."""
    if len(history) < 2:
        return None
    below = sum(1 for h in history if h < value)
    equal = sum(1 for h in history if h == value)
    return (below + 0.5 * equal) / len(history) * 100


def zscore_of(value: float, history: Sequence[float]) -> float | None:
    if len(history) < 3:
        return None
    mean = statistics.fmean(history)
    try:
        sd = statistics.stdev(history)
    except statistics.StatisticsError:
        return None
    return (value - mean) / sd if sd > 0 else None


def window(points: Sequence[Point], as_of: date, days: int) -> list[Point]:
    cutoff = (as_of - timedelta(days=days)).isoformat()
    return [(d, v) for d, v in points if d >= cutoff]


def latest(points: Sequence[Point], as_of: date, staleness_days: int) -> Point | None:
    """Most recent point, provided it is not stale.

    A value from three weeks ago is not a current reading, and presenting it as
    one is the quiet failure this whole system is built to avoid.
    """
    usable = [(d, v) for d, v in points if d <= as_of.isoformat()]
    if not usable:
        return None
    day, value = max(usable, key=lambda p: p[0])
    if (as_of - date.fromisoformat(day)).days > staleness_days:
        return None
    return day, value


def direction_from(points: Sequence[Point], as_of: date, cfg: dict) -> tuple[Direction, dict]:
    """Which way a series is moving, judged against its own volatility."""
    axes = cfg.get("axes") or {}
    hist_cfg = cfg.get("history") or {}
    lookback = int(axes.get("lookback_days") or 7)
    z_move = float(axes.get("z_move") or 1.0)
    fallback = float(axes.get("fallback_pct_move") or 5.0)
    min_obs = int(hist_cfg.get("min_observations") or 60)

    current = latest(points, as_of, int(hist_cfg.get("staleness_days") or 4))
    if current is None:
        return Direction.UNKNOWN, {"reason": "no recent reading"}

    prior = [(d, v) for d, v in points if d < (as_of - timedelta(days=lookback)).isoformat()]
    if not prior:
        return Direction.UNKNOWN, {"reason": f"no reading older than {lookback} days"}
    _pd, prior_value = max(prior, key=lambda p: p[0])
    if prior_value == 0:
        return Direction.UNKNOWN, {"reason": "prior value was zero"}

    pct = (current[1] - prior_value) / abs(prior_value) * 100
    changes = _pct_changes(points, lookback)
    z = zscore_of(pct, changes) if len(changes) >= 3 else None
    detail = {"latest": current[1], "latest_date": current[0], "prior": prior_value,
              "pct_change": pct, "z": z, "n_history": len(points)}

    # With enough history the z-score decides; before that a percentage move is
    # shown for orientation but is explicitly not signal-grade.
    if len(points) >= min_obs and z is not None:
        if z >= z_move:
            return Direction.UP, detail
        if z <= -z_move:
            return Direction.DOWN, detail
        return Direction.FLAT, detail
    detail["provisional"] = True
    if pct >= fallback:
        return Direction.UP, detail
    if pct <= -fallback:
        return Direction.DOWN, detail
    return Direction.FLAT, detail


def _pct_changes(points: Sequence[Point], lookback: int) -> list[float]:
    """Distribution of `lookback`-day percentage moves in this series' past."""
    by_day = dict(points)
    out: list[float] = []
    for day, value in points:
        prior_day = (date.fromisoformat(day) - timedelta(days=lookback)).isoformat()
        prior = by_day.get(prior_day)
        if prior:
            out.append((value - prior) / abs(prior) * 100)
    return out


def _sufficient(points: Sequence[Point], cfg: dict) -> bool:
    return len(points) >= int((cfg.get("history") or {}).get("min_observations") or 60)


def _median(values: list[float]) -> float | None:
    clean = [v for v in values if v is not None]
    return statistics.median(clean) if clean else None


# ---------------------------------------------------------------------------
# Signal 1 -- commitment spread
# ---------------------------------------------------------------------------


def spread_spot_vs_reserved(conn, cfg: dict, as_of: date) -> list[Signal]:
    """On-demand divided by committed, per SKU.

    Above 1.0 means immediacy costs more than commitment, which is the normal
    shape. Widening says the market is paying up to avoid locking in — the
    signature of tightening demand.

    Only Together publishes a real term structure; Azure reservations aside,
    everyone else's cheap leg is spot or preemptible, which answers a different
    question and is kept out of this signal deliberately.
    """
    out: list[Signal] = []
    hist_cfg = cfg.get("history") or {}
    stale = int(hist_cfg.get("staleness_days") or 4)

    for sku in (cfg.get("gpu") or {}).get("skus") or {}:
        od_points = db.daily_series(conn, f"price.{sku}.together.ondemand")
        commit_points = db.daily_series(conn, f"price.{sku}.together.commit_91_180d")
        od = latest(od_points, as_of, stale)
        commit = latest(commit_points, as_of, stale)
        key = f"spread_spot_vs_reserved.{sku}"

        if not od or not commit or not commit[1]:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.ESTIMATE,
                history_sufficient=False,
                note="needs both an on-demand and a 91-180 day committed price from Together",
                inputs={"have_ondemand": bool(od), "have_committed": bool(commit)},
            ))
            continue

        ratio = od[1] / commit[1]
        # Build the ratio's own history so the percentile is self-referential.
        commit_map = dict(commit_points)
        ratio_points = [(d, v / commit_map[d]) for d, v in od_points
                        if d in commit_map and commit_map[d]]
        pct = percentile_of(ratio, [v for _d, v in ratio_points])
        direction, detail = direction_from(ratio_points, as_of, cfg)
        out.append(Signal(
            date=as_of, signal_key=key, value=ratio, tag=Tag.ESTIMATE,
            history_sufficient=_sufficient(ratio_points, cfg), direction=direction,
            confidence=1.0 if _sufficient(ratio_points, cfg) else 0.3,
            inputs={"ondemand": od[1], "committed_91_180d": commit[1],
                    "percentile": pct, "n_history": len(ratio_points),
                    "term_curve_source": "together", **detail},
            note="on-demand divided by 91-180 day commitment; above 1 means immediacy costs more",
        ))
    return out


# ---------------------------------------------------------------------------
# Signal 2 -- generational spread
# ---------------------------------------------------------------------------


def _sku_median_series(conn, sku: str, leg: str = "ondemand") -> list[Point]:
    """Median across providers per day, so no single provider dominates."""
    keys = [k for k in db.daily_keys_like(conn, f"price.{sku}.%.{leg}")]
    by_day: dict[str, list[float]] = {}
    for key in keys:
        for day, value in db.daily_series(conn, key):
            by_day.setdefault(day, []).append(value)
    return sorted((d, statistics.median(v)) for d, v in by_day.items() if v)


def spread_newgen_vs_oldgen(conn, cfg: dict, as_of: date) -> list[Signal]:
    """New-generation price relative to old.

    Old-generation decay is the base case and carries no information. It is
    new-generation weakness that would say something, so this is watched from
    the low side.
    """
    stale = int((cfg.get("history") or {}).get("staleness_days") or 4)
    pairs = [("b200", "h100"), ("b300", "h200")]
    out: list[Signal] = []

    for new_sku, old_sku in pairs:
        new_points = _sku_median_series(conn, new_sku)
        old_points = _sku_median_series(conn, old_sku)
        key = f"spread_newgen_vs_oldgen.{new_sku}_over_{old_sku}"
        new_latest = latest(new_points, as_of, stale)
        old_latest = latest(old_points, as_of, stale)

        if not new_latest or not old_latest or not old_latest[1]:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.ESTIMATE,
                history_sufficient=False,
                note=f"needs a current median price for both {new_sku.upper()} and {old_sku.upper()}",
            ))
            continue

        old_map = dict(old_points)
        ratio_points = [(d, v / old_map[d]) for d, v in new_points if d in old_map and old_map[d]]
        ratio = new_latest[1] / old_latest[1]
        direction, detail = direction_from(ratio_points, as_of, cfg)
        out.append(Signal(
            date=as_of, signal_key=key, value=ratio, tag=Tag.ESTIMATE,
            history_sufficient=_sufficient(ratio_points, cfg), direction=direction,
            confidence=1.0 if _sufficient(ratio_points, cfg) else 0.3,
            inputs={"new": new_latest[1], "old": old_latest[1],
                    "percentile": percentile_of(ratio, [v for _d, v in ratio_points]),
                    "n_history": len(ratio_points), **detail},
            note=f"{new_sku.upper()} priced against {old_sku.upper()}; "
                 "old-generation decay alone is not informative",
        ))
    return out


# ---------------------------------------------------------------------------
# Signal 3 -- availability, the quantity axis
# ---------------------------------------------------------------------------


def availability_index(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Composite scarcity reading.

    One true count (Vast.ai rentable offers) plus three price-revealed
    scarcity ratios (spot or preemptible over on-demand). Spot capacity is
    unsold capacity, so a rising ratio means the fleet is filling up.

    The ratios are prices, so this axis is not fully independent of the price
    axis. The count therefore carries the largest weight, and `inputs` records
    exactly which components were available so a false positive is auditable.
    """
    weights = ((cfg.get("axes") or {}).get("availability") or {}).get("weights") or {}
    stale = int((cfg.get("history") or {}).get("staleness_days") or 4)
    out: list[Signal] = []

    for sku in (cfg.get("gpu") or {}).get("skus") or {}:
        components: dict[str, dict[str, Any]] = {}

        listings = db.daily_series(conn, f"availability.{sku}.vast.listings")
        if (point := latest(listings, as_of, stale)) is not None:
            pct = percentile_of(point[1], [v for _d, v in listings])
            components["listings_vast"] = {
                "value": point[1], "percentile": pct, "points": listings,
                # More idle offers means more spare capacity, so the scarcity
                # reading is the inverse of the listing count.
                "scarcity_percentile": None if pct is None else 100 - pct,
                "tag": Tag.FACT,
            }

        for name, cheap_key, ref_key in (
            ("spot_ratio_azure", f"price.{sku}.azure.spot", f"price.{sku}.azure.ondemand"),
            ("spot_ratio_coreweave", f"price.{sku}.coreweave.spot", f"price.{sku}.coreweave.ondemand"),
            ("preemptible_ratio_nebius", f"price.{sku}.nebius.preemptible", f"price.{sku}.nebius.ondemand"),
        ):
            cheap = db.daily_series(conn, cheap_key)
            ref = dict(db.daily_series(conn, ref_key))
            ratio_points = [(d, v / ref[d]) for d, v in cheap if d in ref and ref[d]]
            if (point := latest(ratio_points, as_of, stale)) is None:
                continue
            pct = percentile_of(point[1], [v for _d, v in ratio_points])
            components[name] = {
                "value": point[1], "percentile": pct, "points": ratio_points,
                # A higher spot-to-on-demand ratio means less spare capacity.
                "scarcity_percentile": pct,
                "tag": Tag.PROXY,
            }

        key = f"availability_index.{sku}"
        if not components:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.PROXY,
                history_sufficient=False,
                note="no availability input reported for this SKU",
            ))
            continue

        usable = {n: c for n, c in components.items() if c["scarcity_percentile"] is not None}
        if not usable:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.PROXY,
                history_sufficient=False,
                inputs={"components": {n: c["value"] for n, c in components.items()}},
                note="inputs present but none has enough history for a percentile",
            ))
            continue

        total_weight = sum(float(weights.get(n, 0)) or 0 for n in usable) or float(len(usable))
        score = sum(c["scarcity_percentile"] * (float(weights.get(n, 0)) or 1.0)
                    for n, c in usable.items()) / total_weight

        # Direction comes from the heaviest available component, so the axis
        # moves for a reason that can be named rather than an average of averages.
        driver = max(usable, key=lambda n: float(weights.get(n, 0)) or 0.0)
        direction, detail = direction_from(components[driver]["points"], as_of, cfg)
        if driver == "listings_vast":
            # Falling listings means rising scarcity: invert to keep the axis
            # meaning "scarcity" in every component.
            direction = {Direction.UP: Direction.DOWN, Direction.DOWN: Direction.UP}.get(
                direction, direction)

        sufficient = all(_sufficient(c["points"], cfg) for c in usable.values())
        out.append(Signal(
            date=as_of, signal_key=key, value=score,
            tag=Tag.FACT if "listings_vast" in usable and len(usable) == 1 else Tag.PROXY,
            history_sufficient=sufficient, direction=direction,
            confidence=min(1.0, len(usable) / 4) if sufficient else 0.3,
            inputs={
                "components": {n: {"value": c["value"], "scarcity_percentile": c["scarcity_percentile"]}
                               for n, c in usable.items()},
                "missing": sorted(set(weights) - set(usable)),
                "driver": driver, "driver_detail": detail,
                "note": "0 = abundant capacity, 100 = scarce",
            },
            note="composite: one true count plus spot-revealed scarcity; "
                 "not fully independent of the price axis",
        ))
    return out


# ---------------------------------------------------------------------------
# Signal 4 -- token volume, mix-adjusted
# ---------------------------------------------------------------------------


def token_volume_normalized(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Daily served tokens, with a flag when one model drives the change.

    Most volume spikes are mix shifts rather than new demand: a model launches,
    or an existing one goes free, and the platform total jumps. That is not the
    same event as the market buying more inference, so it is flagged rather
    than read as demand.
    """
    thresholds = ((cfg.get("signals") or {}).get("token_volume_normalized") or {})
    mix_share = float(thresholds.get("mix_shift_share") or 0.40)

    keys = db.daily_keys_like(conn, "tokens.volume.%.completion")
    by_day: dict[str, float] = {}
    per_model: dict[str, dict[str, float]] = {}
    for key in keys:
        model = key[len("tokens.volume."):-len(".completion")]
        for day, value in db.daily_series(conn, key):
            by_day[day] = by_day.get(day, 0.0) + value
            per_model.setdefault(day, {})[model] = value

    points = sorted(by_day.items())
    if not points:
        return [Signal(date=as_of, signal_key="token_volume_normalized", value=None,
                       tag=Tag.FACT, history_sufficient=False,
                       note="no token volume collected")]

    day, total = points[-1]
    direction, detail = direction_from(points, as_of, cfg)

    # Attribute the day-over-day change to individual models.
    mix_flag, mix_detail = False, {}
    if len(points) >= 2:
        prev_day, prev_total = points[-2]
        delta = total - prev_total
        if abs(delta) > 0:
            prev_models = per_model.get(prev_day, {})
            contributions = {
                m: v - prev_models.get(m, 0.0)
                for m, v in per_model.get(day, {}).items()
            }
            for m, missing in prev_models.items():
                contributions.setdefault(m, -missing)
            leader, lead_delta = max(contributions.items(), key=lambda kv: abs(kv[1]))
            share = abs(lead_delta) / abs(delta)
            mix_flag = share >= mix_share
            mix_detail = {"leader": leader, "leader_delta": lead_delta,
                          "share_of_change": share, "total_delta": delta,
                          "new_model": leader not in prev_models}

    sufficient = _sufficient(points, cfg)
    return [Signal(
        date=as_of, signal_key="token_volume_normalized", value=total, tag=Tag.FACT,
        history_sufficient=sufficient, direction=direction,
        confidence=1.0 if sufficient and not mix_flag else (0.3 if not sufficient else 0.6),
        inputs={"observation_date": day, "models": len(per_model.get(day, {})),
                "mix_shift": mix_flag, **mix_detail, **detail},
        note=("a single model drives most of this change -- read as a mix shift, not demand"
              if mix_flag else "platform-wide served completion tokens"),
    )]


# ---------------------------------------------------------------------------
# Signal 5 -- implied token revenue
# ---------------------------------------------------------------------------


def implied_token_revenue(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Volume times price, per model, summed.

    Volume rising while this falls is margin compression under strong demand —
    a state that neither series shows on its own.
    """
    price_keys = {k[len("tokens.price."):-len(".output")]: k
                  for k in db.daily_keys_like(conn, "tokens.price.%.output")}
    volume_keys = db.daily_keys_like(conn, "tokens.volume.%.completion")
    if not price_keys or not volume_keys:
        return [Signal(date=as_of, signal_key="implied_token_revenue", value=None,
                       tag=Tag.ESTIMATE, history_sufficient=False,
                       note="needs both per-model prices and per-model volume")]

    # Volume closes a day behind the price snapshot, so an exact date join
    # matches nothing. Prices move slowly, so the nearest snapshot within a few
    # days is used and the date actually applied is recorded.
    tolerance = int((cfg.get("history") or {}).get("staleness_days") or 4)

    def price_near(prices: dict[str, float], day: str) -> tuple[float, str] | None:
        if day in prices:
            return prices[day], day
        target = date.fromisoformat(day)
        candidates = [(abs((date.fromisoformat(d) - target).days), d) for d in prices]
        if not candidates:
            return None
        gap, best = min(candidates)
        return (prices[best], best) if gap <= tolerance else None

    revenue_by_day: dict[str, float] = {}
    matched_by_day: dict[str, int] = {}
    price_dates: dict[str, set[str]] = {}
    for vkey in volume_keys:
        slug = vkey[len("tokens.volume."):-len(".completion")].split(":")[0]
        # Volume slugs carry a date suffix that price ids do not.
        pkey = price_keys.get(slug) or price_keys.get(_strip_date(slug))
        if not pkey:
            continue
        prices = dict(db.daily_series(conn, pkey))
        for day, tokens in db.daily_series(conn, vkey):
            found = price_near(prices, day)
            if found is None:
                continue
            price, used = found
            revenue_by_day[day] = revenue_by_day.get(day, 0.0) + tokens * price / 1e6
            matched_by_day[day] = matched_by_day.get(day, 0) + 1
            price_dates.setdefault(day, set()).add(used)

    points = sorted(revenue_by_day.items())
    if not points:
        return [Signal(date=as_of, signal_key="implied_token_revenue", value=None,
                       tag=Tag.ESTIMATE, history_sufficient=False,
                       note="no day had both volume and a matching price")]

    day, value = points[-1]
    direction, detail = direction_from(points, as_of, cfg)
    return [Signal(
        date=as_of, signal_key="implied_token_revenue", value=value, tag=Tag.ESTIMATE,
        history_sufficient=_sufficient(points, cfg), direction=direction,
        confidence=1.0 if _sufficient(points, cfg) else 0.3,
        inputs={"observation_date": day, "models_matched": matched_by_day.get(day, 0),
                "price_dates_used": sorted(price_dates.get(day, [])), **detail},
        note="list price times served volume; a floor on real spend, since "
             "enterprise contracts are not visible here",
    )]


def _strip_date(slug: str) -> str:
    import re

    return re.sub(r"-\d{8}$", "", slug)


# ---------------------------------------------------------------------------
# Signal 6 -- residual value (manual only)
# ---------------------------------------------------------------------------


def residual_gap(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Secondary-market price against straight-line depreciation.

    eBay is closed to us in both directions (robots.txt disallows the sold
    listings path; the Marketplace Insights API is partner-only), so this reads
    from a hand-maintained file. No entries means an explicit gap, never a
    fabricated curve. See docs/FEASIBILITY.md section C.
    """
    path = ROOT / "config" / "residual_observations.yaml"
    max_age = int(((cfg.get("signals") or {}).get("residual_gap") or {}).get("max_age_days") or 120)
    key = "residual_gap"

    if not path.exists():
        return [Signal(date=as_of, signal_key=key, value=None, tag=Tag.MANUAL,
                       history_sufficient=False,
                       note="no manual residual observations file")]
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return [Signal(date=as_of, signal_key=key, value=None, tag=Tag.MANUAL,
                       history_sufficient=False, note=f"could not parse the file: {exc}")]

    entries = [e for e in (doc.get("observations") or []) if e.get("price_usd")]
    fresh = [e for e in entries
             if e.get("as_of") and (as_of - _as_date(e["as_of"])).days <= max_age]
    if not fresh:
        return [Signal(
            date=as_of, signal_key=key, value=None, tag=Tag.MANUAL,
            history_sufficient=False,
            inputs={"entries_total": len(entries), "max_age_days": max_age},
            note=("no residual observation newer than "
                  f"{max_age} days -- add one to config/residual_observations.yaml"),
        )]

    gaps = []
    for entry in fresh:
        original = float(entry.get("original_cost_usd") or 0)
        age_years = float(entry.get("age_years") or 0)
        if original <= 0:
            continue
        # Straight line over six years, the convention these balance sheets use.
        expected = original * max(0.0, 1 - age_years / 6.0)
        if expected > 0:
            gaps.append(float(entry["price_usd"]) / expected)

    if not gaps:
        return [Signal(date=as_of, signal_key=key, value=None, tag=Tag.MANUAL,
                       history_sufficient=False,
                       note="entries present but missing original cost or age")]

    value = _median(gaps)
    return [Signal(
        date=as_of, signal_key=key, value=value, tag=Tag.MANUAL,
        history_sufficient=False,  # manual cadence never reaches the daily bar
        confidence=0.4,
        inputs={"observations": len(gaps),
                "sources": [e.get("source") for e in fresh][:5]},
        note="below 1 means hardware resells for less than book; "
             "hand-entered, low frequency, not a live feed",
    )]


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


# ---------------------------------------------------------------------------
# Signal 7 -- physical layer vs NVDA
# ---------------------------------------------------------------------------


def basket_relative(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Physical-layer basket against NVDA over 20 sessions.

    The companies selling power and cooling into these builds run short-cycle
    order books, so they tend to move before the narrative does. Aggregated by
    median because two names in the basket are thinly traded.
    """
    market_cfg = cfg.get("market") or {}
    sig_cfg = ((cfg.get("signals") or {}).get("basket_relative") or {})
    days = int(sig_cfg.get("window_days") or 20)

    def total_return(ticker: str) -> float | None:
        points = db.daily_series(conn, f"market.{ticker.lower().replace('-', '_')}.close")
        recent = [p for p in points if p[0] <= as_of.isoformat()]
        if len(recent) < days + 1:
            return None
        start, end = recent[-(days + 1)][1], recent[-1][1]
        return (end - start) / start * 100 if start else None

    basket = [t for t in (market_cfg.get("physical") or [])]
    returns = {t: r for t in basket if (r := total_return(t)) is not None}
    nvda = total_return("NVDA")
    key = "basket_relative"

    if not returns or nvda is None:
        return [Signal(date=as_of, signal_key=key, value=None, tag=Tag.ESTIMATE,
                       history_sufficient=False,
                       inputs={"basket_with_data": len(returns), "have_nvda": nvda is not None},
                       note=f"needs {days + 1} sessions for the basket and NVDA")]

    basket_return = statistics.median(returns.values())
    relative = basket_return - nvda
    return [Signal(
        date=as_of, signal_key=key, value=relative, tag=Tag.ESTIMATE,
        history_sufficient=True,  # equities carry real history
        direction=Direction.UP if relative > 0 else (Direction.DOWN if relative < 0 else Direction.FLAT),
        inputs={"basket_median_pct": basket_return, "nvda_pct": nvda,
                "window_days": days, "members": len(returns),
                "per_member": {k: round(v, 2) for k, v in sorted(returns.items())},
                "thin_names": market_cfg.get("thin") or []},
        note="physical layer minus NVDA; negative means the build-out suppliers "
             "are lagging the chip narrative",
    )]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

BLOCKS = [
    ("spread_spot_vs_reserved", spread_spot_vs_reserved),
    ("spread_newgen_vs_oldgen", spread_newgen_vs_oldgen),
    ("availability_index", availability_index),
    ("token_volume_normalized", token_volume_normalized),
    ("implied_token_revenue", implied_token_revenue),
    ("residual_gap", residual_gap),
    ("basket_relative", basket_relative),
]


def compute_all(conn, cfg: dict, as_of: date) -> int:
    """Compute every signal. A failing block is logged and skipped."""
    produced: list[Signal] = []
    for name, fn in BLOCKS:
        try:
            produced.extend(fn(conn, cfg, as_of) or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("signal block %s failed: %s: %s", name, type(exc).__name__, exc)
    written = db.upsert_signals(conn, produced)
    usable = sum(1 for s in produced if s.usable)
    log.info("signals: %d written, %d usable (rest are gaps or awaiting history)",
             written, usable)
    return written
