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

import bisect
import logging
import math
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
# Provider panels and the fixed-panel price index
# ---------------------------------------------------------------------------


def _providers(cfg: dict, tier: str | None = None,
               exclude_kinds: Sequence[str] = ()) -> set[str] | None:
    providers = ((cfg.get("gpu") or {}).get("providers") or {})
    if tier is None and not exclude_kinds:
        return None
    return {name for name, p in providers.items()
            if (tier is None or (p or {}).get("tier") == tier)
            and (p or {}).get("kind", "list") not in exclude_kinds}


def provider_panel(conn, cfg: dict, sku: str, leg: str = "ondemand", *,
                   tier: str | None = None, exclude_kinds: Sequence[str] = (),
                   until: date | None = None) -> dict[str, list[Point]]:
    """{provider: [(date, price)]} for one SKU and leg, optionally one tier."""
    allowed = _providers(cfg, tier, exclude_kinds)
    out: dict[str, list[Point]] = {}
    for key, points in db.daily_values_by_key(conn, f"price.{sku}.%.{leg}", until).items():
        parts = key.split(".")
        if len(parts) != 4:
            continue
        provider = parts[2]
        if allowed is not None and provider not in allowed:
            continue
        out[provider] = points
    return out


def chained_index(panel: dict[str, list[Point]], link_gap_days: int = 4) -> list[tuple[str, float, dict]]:
    """A chain-linked price index that a change in the panel cannot move.

    A cross-provider median moves whenever a provider appears or disappears:
    when Nebius stopped parsing on 2026-09-23 the H100 median fell 11% with no
    price having changed anywhere. Here each day is linked to the last one
    through the providers quoted on both (a provider's previous quote counts if
    it is at most `link_gap_days` old), and the index moves by the mean of their
    log price changes. A provider leaving or joining changes who is averaged,
    never the level.

    The level is anchored to the first day's median so it reads in dollars, but
    it is an index: after the first day it is not any provider's price.
    """
    by_day: dict[str, dict[str, float]] = {}
    for provider, points in panel.items():
        for day, value in points:
            if value and value > 0:
                by_day.setdefault(day, {})[provider] = value

    out: list[tuple[str, float, dict]] = []
    last_seen: dict[str, tuple[date, float]] = {}
    level: float | None = None
    for day in sorted(by_day):
        quotes = by_day[day]
        current = date.fromisoformat(day)
        if level is None:
            level = statistics.median(quotes.values())
            out.append((day, level, {"providers": sorted(quotes), "linked": [], "base": True}))
        else:
            linked = [p for p in quotes
                      if p in last_seen and (current - last_seen[p][0]).days <= link_gap_days]
            if linked:
                moves = [math.log(quotes[p] / last_seen[p][1]) for p in linked]
                level *= math.exp(statistics.fmean(moves))
                out.append((day, level, {"providers": sorted(quotes), "linked": sorted(linked)}))
            # A day sharing no provider with the recent past cannot be linked;
            # it is skipped rather than guessed, and becomes the next link base.
        for p, v in quotes.items():
            last_seen[p] = (current, v)
    return out


def price_index_series(conn, cfg: dict, sku: str, *, until: date | None = None,
                       with_meta: bool = False):
    """The price axis: chained on-demand index over published list prices.

    The Vast marketplace is left out (`kind: marketplace`). Once Together,
    Nebius and Crusoe went quiet in November, Vast was the only member that
    moved, so the "price axis" was one marketplace's daily noise -- and that
    same marketplace's offer count is the availability axis. Two axes reading
    one small market produced a one-day TRAINING_SPIKE on 2026-11-26 out of a
    single noisy Vast day. List prices move rarely, but when they move it is a
    decision a provider published.
    """
    price_cfg = ((cfg.get("axes") or {}).get("price") or {})
    tier = price_cfg.get("tier", "neocloud")
    gap = int(price_cfg.get("link_gap_days") or 4)
    exclude = price_cfg.get("exclude_kinds", ["marketplace"]) or []
    rows = chained_index(provider_panel(conn, cfg, sku, tier=tier, exclude_kinds=exclude,
                                        until=until), gap)
    if with_meta:
        return rows
    return [(d, v) for d, v, _m in rows]


def marketplace_series(conn, cfg: dict, sku: str, *, until: date | None = None,
                       window: int = 7) -> list[Point]:
    """Marketplace price (Vast) smoothed by a rolling median, for context only.

    Shown beside the list-price index so a move in the real-time market is
    visible, but never fed to a state: its daily value swings 20% with the
    mix of SXM and PCIe offers that happen to be listed.
    """
    panel = provider_panel(conn, cfg, sku, until=until)
    names = [n for n, p in ((cfg.get("gpu") or {}).get("providers") or {}).items()
             if (p or {}).get("kind") == "marketplace"]
    points = sorted(p for n in names for p in panel.get(n, []))
    out: list[Point] = []
    for i, (day, _v) in enumerate(points):
        recent = [v for d, v in points[max(0, i - window + 1): i + 1]
                  if (date.fromisoformat(day) - date.fromisoformat(d)).days < window]
        out.append((day, statistics.median(recent)))
    return out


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

    The committed leg is `signals.spread_spot_vs_reserved.commit_term`,
    31-90 days by default. It was 91-180 days until Together stopped publishing
    that term on 2026-11-11 (it now reads "91+ days: Request Capacity"); 31-90
    is the longest term published without a break since August, so the ratio
    keeps one definition over the whole history.
    """
    out: list[Signal] = []
    hist_cfg = cfg.get("history") or {}
    stale = int(hist_cfg.get("staleness_days") or 4)
    term = (((cfg.get("signals") or {}).get("spread_spot_vs_reserved") or {})
            .get("commit_term") or "commit_31_90d")
    label = TERM_LABELS.get(term, term)

    for sku in (cfg.get("gpu") or {}).get("skus") or {}:
        od_points = db.daily_series(conn, f"price.{sku}.together.ondemand", as_of)
        commit_points = db.daily_series(conn, f"price.{sku}.together.{term}", as_of)
        od = latest(od_points, as_of, stale)
        commit = latest(commit_points, as_of, stale)
        key = f"spread_spot_vs_reserved.{sku}"

        if not od or not commit or not commit[1]:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.ESTIMATE,
                history_sufficient=False,
                note=f"needs both an on-demand and a {label} day committed price from Together",
                inputs={"have_ondemand": bool(od), "have_committed": bool(commit),
                        # A leg Together has never published will not arrive
                        # by waiting; a leg that went quiet might.
                        "status": "NO_SOURCE" if not od_points or not commit_points
                        else "NO_DATA"},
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
            inputs={"ondemand": od[1], "committed": commit[1], "commit_term": term,
                    "percentile": pct, "n_history": len(ratio_points),
                    "term_curve_source": "together", **detail},
            note=f"on-demand divided by {label} day commitment; above 1 means immediacy costs more",
        ))
    return out


#: Printed length of each stored commitment term.
TERM_LABELS = {"commit_7_30d": "3-30", "commit_31_90d": "31-90", "commit_91_180d": "91-180",
               "commit_91d_plus": "91+", "commit_181d_plus": "181+"}


# ---------------------------------------------------------------------------
# Signal 2 -- generational spread
# ---------------------------------------------------------------------------


def matched_ratio_series(conn, cfg: dict, new_sku: str, old_sku: str,
                         until: date | None = None) -> list[tuple[str, float, int]]:
    """Median over providers of new/old, using only providers quoting both.

    Dividing one cross-provider median by another mixes two different panels:
    a provider that lists only the new chip (Crusoe added B200 on 2026-10-16)
    moved the old ratio without any price changing. A per-provider ratio is
    like for like.
    """
    new = provider_panel(conn, cfg, new_sku, until=until)
    old = provider_panel(conn, cfg, old_sku, until=until)
    by_day: dict[str, list[float]] = {}
    for provider in set(new) & set(old):
        old_map = dict(old[provider])
        for day, value in new[provider]:
            base = old_map.get(day)
            if base:
                by_day.setdefault(day, []).append(value / base)
    return sorted((d, statistics.median(v), len(v)) for d, v in by_day.items() if v)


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
        key = f"spread_newgen_vs_oldgen.{new_sku}_over_{old_sku}"
        rows = matched_ratio_series(conn, cfg, new_sku, old_sku, until=as_of)
        ratio_points = [(d, v) for d, v, _n in rows]
        current = latest(ratio_points, as_of, stale)
        if current is None:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.ESTIMATE,
                history_sufficient=False,
                inputs={"status": "NO_SOURCE" if not ratio_points else "NO_DATA"},
                note=f"needs a current median price for both {new_sku.upper()} and {old_sku.upper()}",
            ))
            continue

        providers = dict((d, n) for d, _v, n in rows).get(current[0], 0)
        direction, detail = direction_from(ratio_points, as_of, cfg)
        out.append(Signal(
            date=as_of, signal_key=key, value=current[1], tag=Tag.ESTIMATE,
            history_sufficient=_sufficient(ratio_points, cfg), direction=direction,
            confidence=1.0 if _sufficient(ratio_points, cfg) else 0.3,
            inputs={"providers_matched": providers,
                    "percentile": percentile_of(current[1], [v for _d, v in ratio_points]),
                    "n_history": len(ratio_points), "basis": "median of per-provider ratios",
                    **detail},
            note=f"{new_sku.upper()} priced against {old_sku.upper()} by providers quoting both; "
                 "old-generation decay alone is not informative",
        ))
    return out


# ---------------------------------------------------------------------------
# Signal 3 -- availability, the quantity axis
# ---------------------------------------------------------------------------


def informative(points: Sequence[Point], as_of: date, window_days: int) -> bool:
    """Whether a series moved at all in the recent window.

    A component that has not changed is pinned at the 50th percentile of its
    own history, so it drags the composite towards 50 while saying nothing:
    for two months the Azure and CoreWeave spot ratios held 40% of the H100
    index's weight without moving once.
    """
    recent = [v for _d, v in window(points, as_of, window_days)]
    return len(recent) >= 2 and len({round(v, 9) for v in recent}) > 1


def availability_index(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Composite scarcity reading.

    One true count (Vast.ai rentable capacity) plus price-revealed scarcity
    ratios (spot or preemptible over on-demand). Spot capacity is unsold
    capacity, so a rising ratio means the fleet is filling up.

    The ratios are prices, so this axis is not fully independent of the price
    axis. The count therefore carries the largest weight, a component that has
    not moved in `info_window_days` is left out rather than pinned at 50, and
    `inputs` records exactly which components counted so a false positive is
    auditable.
    """
    avail_cfg = ((cfg.get("axes") or {}).get("availability") or {})
    weights = avail_cfg.get("weights") or {}
    info_window = int(avail_cfg.get("info_window_days") or 30)
    stale = int((cfg.get("history") or {}).get("staleness_days") or 4)
    min_obs = int((cfg.get("history") or {}).get("min_observations") or 60)
    out: list[Signal] = []

    for sku in (cfg.get("gpu") or {}).get("skus") or {}:
        components: dict[str, dict[str, Any]] = {}
        dormant: list[str] = []

        # GPUs rather than offers once the GPU count has its own history: an
        # eight-GPU machine is eight GPUs of idle capacity, not one.
        gpus = db.daily_series(conn, f"availability.{sku}.vast.gpus", as_of)
        offers = db.daily_series(conn, f"availability.{sku}.vast.listings", as_of)
        basis, listings = ("gpus", gpus) if len(gpus) >= min_obs else ("offers", offers)
        if (point := latest(listings, as_of, stale)) is not None:
            if informative(listings, as_of, info_window):
                pct = percentile_of(point[1], [v for _d, v in listings])
                components["listings_vast"] = {
                    "value": point[1], "percentile": pct, "points": listings,
                    # More idle capacity means less scarcity: invert.
                    "scarcity_percentile": None if pct is None else 100 - pct,
                    "tag": Tag.FACT, "basis": basis,
                }
            else:
                dormant.append("listings_vast")

        for name, cheap_key, ref_key in (
            ("spot_ratio_azure", f"price.{sku}.azure.spot", f"price.{sku}.azure.ondemand"),
            ("spot_ratio_coreweave", f"price.{sku}.coreweave.spot", f"price.{sku}.coreweave.ondemand"),
            ("preemptible_ratio_nebius", f"price.{sku}.nebius.preemptible", f"price.{sku}.nebius.ondemand"),
            ("preemptible_ratio_together", f"price.{sku}.together.preemptible",
             f"price.{sku}.together.ondemand"),
        ):
            cheap = db.daily_series(conn, cheap_key, as_of)
            ref = dict(db.daily_series(conn, ref_key, as_of))
            ratio_points = [(d, v / ref[d]) for d, v in cheap if d in ref and ref[d]]
            if (point := latest(ratio_points, as_of, stale)) is None:
                continue
            if not informative(ratio_points, as_of, info_window):
                dormant.append(name)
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
                inputs={"dormant": dormant,
                        "status": "NO_DATA" if dormant else "NO_SOURCE"},
                note=("inputs present but none has moved recently" if dormant
                      else "no availability input reported for this SKU"),
            ))
            continue

        usable = {n: c for n, c in components.items() if c["scarcity_percentile"] is not None}
        if not usable:
            out.append(Signal(
                date=as_of, signal_key=key, value=None, tag=Tag.PROXY,
                history_sufficient=False,
                inputs={"components": {n: c["value"] for n, c in components.items()},
                        "status": "NO_DATA"},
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
                "missing": sorted(set(weights) - set(usable) - set(dormant)),
                "dormant": sorted(dormant),
                "vast_basis": (components.get("listings_vast") or {}).get("basis"),
                "driver": driver, "driver_detail": detail,
                "note": "0 = abundant capacity, 100 = scarce",
            },
            note="composite: one true count plus spot-revealed scarcity; "
                 "not fully independent of the price axis",
        ))
    return out


# ---------------------------------------------------------------------------
# Signal 4 -- token volume, quarantined and mix-adjusted
# ---------------------------------------------------------------------------


def token_panel(conn, cfg: dict, until: date | None = None) -> dict[str, Any]:
    """Daily served completion tokens, per model and in total.

    A one-day spike is quarantined: kept in the database, shown on the
    dashboard, but left out of every distribution. On 2026-08-31 two models
    reported three to five times their usual volume for one day, the total read
    9.6T between two days of 2.6T and 2.8T, and that single point would
    otherwise sit in every z-score for months.

    A spike is a day more than `outlier_pct` away from the median of the seven
    accepted days before it, whose NEXT day is back within the band. A jump
    that holds is a level shift and is accepted, however large. The newest day
    has no successor yet, so a jump on it is quarantined provisionally and
    judged again when the next day arrives (the panel is rebuilt every run).
    """
    thresholds = ((cfg.get("signals") or {}).get("token_volume_normalized") or {})
    outlier = float(thresholds.get("outlier_pct") or 50.0) / 100.0

    per_model: dict[str, dict[str, float]] = {}
    for key, points in db.daily_values_by_key(conn, "tokens.volume.%.completion", until).items():
        model = key[len("tokens.volume."):-len(".completion")]
        for day, value in points:
            per_model.setdefault(day, {})[model] = value

    totals = sorted((d, sum(m.values())) for d, m in per_model.items())
    clean: list[Point] = []
    quarantined: dict[str, dict[str, Any]] = {}
    for i, (day, total) in enumerate(totals):
        prior = [v for _d, v in clean[-7:]]
        if len(prior) >= 3:
            ref = statistics.median(prior)
            if ref > 0 and abs(total / ref - 1) > outlier:
                following = totals[i + 1][1] if i + 1 < len(totals) else None
                reverted = following is not None and abs(following / ref - 1) <= outlier
                if following is None or reverted:
                    quarantined[day] = {"total": total, "reference_median": ref,
                                        "change_pct": (total / ref - 1) * 100,
                                        "provisional": following is None}
                    continue
        clean.append((day, total))

    first_seen: dict[str, str] = {}
    for day in sorted(per_model):
        for model in per_model[day]:
            first_seen.setdefault(model, day)
    return {"points": clean, "per_model": per_model, "quarantined": quarantined,
            "first_seen": first_seen}


def mix_shift(points: Sequence[Point], per_model: dict[str, dict[str, float]],
              as_of: date, cfg: dict) -> tuple[bool, dict[str, Any]]:
    """Is the move one model's, or the market's?

    The first version divided the leading model's day-over-day change by the
    platform's NET change. On a quiet day the net change is near zero, so the
    ratio exploded (8.2 was observed) and 56 of 64 days were flagged, which
    disabled the token axis for good. Two corrections:

      - the leader's change is compared with the GROSS change (sum of absolute
        per-model changes), so the share lies in [0, 1];
      - a high share is only a mix shift if removing that one model would read
        a different direction. If the platform moves the same way without it,
        the move is broad, whoever led it.

    The comparison runs over the same lookback the direction uses.
    """
    thresholds = ((cfg.get("signals") or {}).get("token_volume_normalized") or {})
    share_bar = float(thresholds.get("mix_shift_share") or 0.40)
    lookback = int(((cfg.get("axes") or {}).get("lookback_days")) or 7)
    if len(points) < 2:
        return False, {}

    day, total = points[-1]
    cutoff = (date.fromisoformat(day) - timedelta(days=lookback)).isoformat()
    older = [p for p in points[:-1] if p[0] <= cutoff]
    ref_day, ref_total = older[-1] if older else points[-2]

    today, before = per_model.get(day, {}), per_model.get(ref_day, {})
    contributions = {m: v - before.get(m, 0.0) for m, v in today.items()}
    for m, v in before.items():
        contributions.setdefault(m, -v)
    gross = sum(abs(v) for v in contributions.values())
    if gross <= 0:
        return False, {}
    leader, lead_delta = max(contributions.items(), key=lambda kv: abs(kv[1]))
    share = abs(lead_delta) / gross

    with_dir, _ = direction_from(points, as_of, cfg)
    without = [(d, v - per_model.get(d, {}).get(leader, 0.0)) for d, v in points]
    without_dir, _ = direction_from(without, as_of, cfg)
    known = Direction.UNKNOWN not in (with_dir, without_dir)
    flag = share >= share_bar and (with_dir is not without_dir if known else True)
    return flag, {
        "leader": leader, "leader_delta": lead_delta, "share_of_change": share,
        "share_basis": "gross", "total_delta": total - ref_total, "reference_day": ref_day,
        "new_model": leader not in before,
        "direction_with_leader": with_dir.value, "direction_without_leader": without_dir.value,
    }


def token_volume_normalized(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Daily served tokens, with a flag when one model drives the change.

    Most volume spikes are mix shifts rather than new demand: a model launches,
    or an existing one goes free, and the platform total jumps. That is not the
    same event as the market buying more inference, so it is flagged rather
    than read as demand.
    """
    panel = token_panel(conn, cfg, until=as_of)
    points, per_model = panel["points"], panel["per_model"]
    if not points:
        return [Signal(date=as_of, signal_key="token_volume_normalized", value=None,
                       tag=Tag.FACT, history_sufficient=False,
                       inputs={"status": "NO_SOURCE"},
                       note="no token volume collected")]

    day, total = points[-1]
    direction, detail = direction_from(points, as_of, cfg)
    flag, mix_detail = mix_shift(points, per_model, as_of, cfg)
    recent_quarantine = {d: q for d, q in panel["quarantined"].items()
                         if d > (as_of - timedelta(days=14)).isoformat()}

    sufficient = _sufficient(points, cfg)
    return [Signal(
        date=as_of, signal_key="token_volume_normalized", value=total, tag=Tag.FACT,
        history_sufficient=sufficient, direction=direction,
        confidence=1.0 if sufficient and not flag else (0.3 if not sufficient else 0.6),
        inputs={"observation_date": day, "models": len(per_model.get(day, {})),
                "mix_shift": flag, "quarantined_recent": recent_quarantine,
                "quarantined_total": len(panel["quarantined"]),
                **mix_detail, **detail},
        note=("a single model drives most of this change -- read as a mix shift, not demand"
              if flag else "platform-wide served completion tokens"),
    )]


# ---------------------------------------------------------------------------
# Signal 5 -- implied token revenue, and the volume-weighted price
# ---------------------------------------------------------------------------


def implied_token_revenue(conn, cfg: dict, as_of: date) -> list[Signal]:
    """Volume times price, per model, summed -- and the price it implies.

    Volume rising while revenue falls is margin compression under strong
    demand -- a state that neither series shows on its own.

    The second signal, `token_price_weighted`, divides that revenue by the
    volume it covers: what a served token actually cost on average. The plain
    median of list prices across ~450 models sat at $2.00 nearly every day,
    because most of those models carry almost no traffic.
    """
    price_series = {k[len("tokens.price."):-len(".output")]: v
                    for k, v in db.daily_values_by_key(conn, "tokens.price.%.output", as_of).items()}
    panel = token_panel(conn, cfg, until=as_of)
    quarantined = set(panel["quarantined"])
    if not price_series or not panel["per_model"]:
        return [Signal(date=as_of, signal_key=k, value=None, tag=Tag.ESTIMATE,
                       history_sufficient=False, inputs={"status": "NO_SOURCE"},
                       note="needs both per-model prices and per-model volume")
                for k in ("implied_token_revenue", "token_price_weighted")]

    # Volume closes a day behind the price snapshot, so an exact date join
    # matches nothing. Prices move slowly, so the nearest snapshot within a few
    # days is used and the date actually applied is recorded.
    tolerance = int((cfg.get("history") or {}).get("staleness_days") or 4)
    indexed = {slug: ([date.fromisoformat(d).toordinal() for d, _v in pts], pts)
               for slug, pts in price_series.items()}

    def price_near(slug: str, day: str) -> tuple[float, str] | None:
        entry = indexed.get(slug) or indexed.get(_strip_date(slug))
        if not entry:
            return None
        ordinals, pts = entry
        target = date.fromisoformat(day).toordinal()
        i = bisect.bisect_left(ordinals, target)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(ordinals):
                gap = abs(ordinals[j] - target)
                if gap <= tolerance and (best is None or gap < best[0]):
                    best = (gap, j)
        return (pts[best[1]][1], pts[best[1]][0]) if best else None

    revenue_by_day: dict[str, float] = {}
    tokens_by_day: dict[str, float] = {}
    matched_by_day: dict[str, int] = {}
    price_dates: dict[str, set[str]] = {}
    for day, models in panel["per_model"].items():
        if day in quarantined:
            continue
        for model, tokens in models.items():
            found = price_near(model.split(":")[0], day)
            if found is None:
                continue
            price, used = found
            revenue_by_day[day] = revenue_by_day.get(day, 0.0) + tokens * price / 1e6
            tokens_by_day[day] = tokens_by_day.get(day, 0.0) + tokens
            matched_by_day[day] = matched_by_day.get(day, 0) + 1
            price_dates.setdefault(day, set()).add(used)

    points = sorted(revenue_by_day.items())
    if not points:
        return [Signal(date=as_of, signal_key=k, value=None, tag=Tag.ESTIMATE,
                       history_sufficient=False, inputs={"status": "NO_DATA"},
                       note="no day had both volume and a matching price")
                for k in ("implied_token_revenue", "token_price_weighted")]

    day, value = points[-1]
    direction, detail = direction_from(points, as_of, cfg)
    weighted = [(d, revenue_by_day[d] / tokens_by_day[d] * 1e6)
                for d, _v in points if tokens_by_day.get(d)]
    w_direction, w_detail = direction_from(weighted, as_of, cfg)
    coverage = tokens_by_day.get(day, 0.0) / (sum(panel["per_model"].get(day, {}).values()) or 1)
    return [
        Signal(
            date=as_of, signal_key="implied_token_revenue", value=value, tag=Tag.ESTIMATE,
            history_sufficient=_sufficient(points, cfg), direction=direction,
            confidence=1.0 if _sufficient(points, cfg) else 0.3,
            inputs={"observation_date": day, "models_matched": matched_by_day.get(day, 0),
                    "price_dates_used": sorted(price_dates.get(day, [])), **detail},
            note="list price times served volume; a floor on real spend, since "
                 "enterprise contracts are not visible here",
        ),
        Signal(
            date=as_of, signal_key="token_price_weighted",
            value=weighted[-1][1] if weighted else None, tag=Tag.ESTIMATE,
            history_sufficient=_sufficient(weighted, cfg), direction=w_direction,
            confidence=1.0 if _sufficient(weighted, cfg) else 0.3,
            inputs={"observation_date": day, "volume_coverage": coverage, **w_detail},
            note="revenue divided by the volume it covers: the average list price of a "
                 "served output token, in USD per million",
        ),
    ]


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
                       history_sufficient=False, inputs={"status": "MANUAL_EMPTY"},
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
            inputs={"entries_total": len(entries), "max_age_days": max_age,
                    "status": "MANUAL_EMPTY"},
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
