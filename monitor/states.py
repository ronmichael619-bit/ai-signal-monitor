"""The interpretation layer.

This module answers one question: taken together, what are price, availability
and token volume saying? Emitting "metric X moved" would leave the reader to do
the joining, and the joining is where the meaning is.

    price  instances available  tokens   state                reading
    up     down                 up       DEMAND_TIGHTENING    strongest bullish confirmation
    up     down                 flat     TRAINING_SPIKE       one large training run; expect reversal
    down   up                   up       SUPPLY_WAVE          new capacity landing
    down   up                   down     DEMAND_CRACK         the real signal
    down   down                 up       MARGIN_COMPRESSION   price competition over existing demand

Note the sign convention. The table above counts *instances available*, but the
`availability_index` signal measures *scarcity* (0 = abundant, 100 = scarce),
which is the inverse. So "fewer instances available" arrives here as scarcity
UP. TABLE below is written in scarcity terms; reading it against the SPEC's
arrows without accounting for that inversion would flip every state.

Three rules keep it honest:

  1. A state is a candidate until it has held for `confirm_days`. Only a
     confirmed state is alertable.
  2. If any axis is missing, stale, or short of history, the state is
     UNDETERMINED. Two axes cannot separate demand from supply, so the system
     says so rather than guessing.
  3. Every transition is logged with the values that caused it, so a false
     positive can be audited afterwards rather than argued about.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from monitor import db
from monitor.models import UNRESOLVED, Direction, State

log = logging.getLogger(__name__)

#: (price, availability, tokens) -> state. Availability is expressed as
#: SCARCITY, so "up" means capacity is getting harder to find.
TABLE: dict[tuple[Direction, Direction, Direction], State] = {
    (Direction.UP, Direction.UP, Direction.UP): State.DEMAND_TIGHTENING,
    (Direction.UP, Direction.UP, Direction.FLAT): State.TRAINING_SPIKE,
    (Direction.DOWN, Direction.DOWN, Direction.UP): State.SUPPLY_WAVE,
    (Direction.DOWN, Direction.DOWN, Direction.DOWN): State.DEMAND_CRACK,
    (Direction.DOWN, Direction.UP, Direction.UP): State.MARGIN_COMPRESSION,
}

READINGS: dict[State, str] = {
    State.DEMAND_TIGHTENING: "Prices up, capacity scarcer, token volume up — the strongest "
                             "bullish confirmation available from these three series.",
    State.TRAINING_SPIKE: "Prices up and capacity scarcer while token volume is flat: "
                          "consumption has not risen, so this looks like a training run "
                          "rather than inference demand. Expect it to reverse.",
    State.SUPPLY_WAVE: "Prices down with capacity easier to find while volume rises: new "
                       "capacity is landing. Good for token sellers, bad for anyone "
                       "renting out spot capacity.",
    State.DEMAND_CRACK: "Prices down, capacity easier to find, and volume falling with it. "
                        "This is the state that would justify acting on the portfolio.",
    State.MARGIN_COMPRESSION: "Prices down while capacity stays scarce and volume rises: "
                              "providers competing on price over demand that already exists.",
    State.NO_PATTERN: "All three axes are readable, but the combination is not one of the five "
                      "defined readings. There is nothing to conclude today -- and nothing missing.",
    State.UNDETERMINED: "At least one axis is missing, stale, or short of history. Two axes "
                        "cannot separate falling demand from arriving supply.",
}


@dataclass
class Axis:
    name: str
    direction: Direction = Direction.UNKNOWN
    usable: bool = False
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Verdict:
    as_of: date
    candidate: State
    confirmed: State | None
    days_in_state: int
    confidence: float
    axes: dict[str, Any]
    transitioned: bool = False
    previous: State | None = None


def _axis_from_signal(conn, signal_key: str, name: str, as_of: date, *,
                      invert: bool = False) -> Axis:
    # The signal for THIS day. Reading "the latest row" meant a recomputation
    # of an earlier date (--as-of, --rebuild) quietly used today's signals.
    row = conn.execute(
        "SELECT * FROM signals_daily WHERE signal_key = ? AND date = ?",
        (signal_key, as_of.isoformat()),
    ).fetchone()
    if row is None:
        return Axis(name, reason=f"signal {signal_key} has never been computed")
    if row["value"] is None:
        return Axis(name, reason=(row["note"] or "no value"))
    if not row["history_sufficient"]:
        return Axis(name, direction=Direction(row["direction"] or "unknown"),
                    reason="INSUFFICIENT_HISTORY",
                    detail={"value": row["value"], "date": row["date"]})

    direction = Direction(row["direction"] or "unknown")
    if direction is Direction.UNKNOWN:
        return Axis(name, reason="direction could not be established",
                    detail={"value": row["value"]})
    if invert:
        direction = {Direction.UP: Direction.DOWN,
                     Direction.DOWN: Direction.UP}.get(direction, direction)
    return Axis(name, direction=direction, usable=True,
                detail={"value": row["value"], "date": row["date"], "signal": signal_key})


def read_axes(conn, cfg: dict, as_of: date) -> dict[str, Axis]:
    """Resolve the three axes for the day.

    Price uses the neocloud on-demand median rather than a hyperscaler list
    price, because it is the rate an inference operator actually pays and it
    moves first. Availability is already expressed as scarcity by the signal
    layer, so it needs no inversion here.
    """
    axes_cfg = cfg.get("axes") or {}
    sku = (axes_cfg.get("primary_sku") or "h100")

    price = _price_axis(conn, cfg, as_of, sku)
    availability = _axis_from_signal(conn, f"availability_index.{sku}", "availability", as_of)
    tokens = _axis_from_signal(conn, "token_volume_normalized", "tokens", as_of)

    # A mix shift means the token move is an artefact of one model, not demand.
    row = conn.execute(
        "SELECT inputs FROM signals_daily WHERE signal_key = 'token_volume_normalized'"
        " AND date = ?", (as_of.isoformat(),),
    ).fetchone()
    if row and tokens.usable:
        import json

        try:
            inputs = json.loads(row["inputs"] or "{}")
        except json.JSONDecodeError:
            inputs = {}
        if inputs.get("mix_shift"):
            tokens.usable = False
            tokens.reason = ("volume change is driven by one model — a mix shift, "
                             "not a demand change")
            tokens.detail.update({"leader": inputs.get("leader"),
                                  "share_of_change": inputs.get("share_of_change")})
    return {"price": price, "availability": availability, "tokens": tokens}


def _price_axis(conn, cfg: dict, as_of: date, sku: str) -> Axis:
    """Direction of the chained neocloud on-demand index for the primary SKU.

    Not a cross-provider median: that moved 11% when one scraper broke. See
    signals.chained_index.
    """
    from monitor import signals as sig

    rows = sig.price_index_series(conn, cfg, sku, until=as_of, with_meta=True)
    points = [(d, v) for d, v, _m in rows]
    if not points:
        return Axis("price", reason=f"no {sku.upper()} price history stored")
    panel = {"providers": rows[-1][2].get("providers"), "linked": rows[-1][2].get("linked"),
             "index_date": rows[-1][0], "basis": "chained neocloud on-demand index"}
    if not sig._sufficient(points, cfg):
        direction, detail = sig.direction_from(points, as_of, cfg)
        return Axis("price", direction=direction, reason="INSUFFICIENT_HISTORY",
                    detail={"n_history": len(points), **panel, **detail})
    direction, detail = sig.direction_from(points, as_of, cfg)
    detail = {**panel, **detail}
    if direction is Direction.UNKNOWN:
        return Axis("price", reason=detail.get("reason", "direction unavailable"), detail=detail)
    return Axis("price", direction=direction, usable=True, detail=detail)


def classify(axes: dict[str, Axis], min_axes: int = 3) -> State:
    usable = [a for a in axes.values() if a.usable]
    if len(usable) < min_axes:
        return State.UNDETERMINED
    key = (axes["price"].direction, axes["availability"].direction, axes["tokens"].direction)
    if key in TABLE:
        return TABLE[key]
    # Every axis readable, no defined reading. When min_axes allows a missing
    # axis, a non-match is still "cannot see", not "nothing to see".
    return State.NO_PATTERN if len(usable) == len(axes) else State.UNDETERMINED


def evaluate(conn, cfg: dict, as_of: date) -> Verdict:
    """Classify today, then decide whether the state has held long enough."""
    sm_cfg = cfg.get("state_machine") or {}
    confirm_days = int(sm_cfg.get("confirm_days") or 3)
    min_axes = int(sm_cfg.get("min_axes") or 3)

    axes = read_axes(conn, cfg, as_of)
    candidate = classify(axes, min_axes)

    axes_payload = {
        name: {"direction": a.direction.value, "usable": a.usable,
               "reason": a.reason, **a.detail}
        for name, a in axes.items()
    }

    # How many consecutive evaluated days, ending today, share this candidate.
    # A missed collection day (machine off) is skipped over rather than
    # treated as a break, up to `max_gap_days`; longer holes still reset it.
    max_gap = int(sm_cfg.get("max_gap_days", 1))
    streak = 1
    expected = as_of
    for prior in conn.execute(
        "SELECT date, candidate FROM state_daily WHERE date < ? ORDER BY date DESC LIMIT 400",
        (as_of.isoformat(),),
    ).fetchall():
        day = date.fromisoformat(prior["date"])
        if (expected - day).days - 1 > max_gap or prior["candidate"] != candidate.value:
            break
        streak += 1
        expected = day

    confirmed: State | None = candidate if (
        candidate not in UNRESOLVED and streak >= confirm_days
    ) else None

    # The previously confirmed state, for transition detection.
    previous_row = conn.execute(
        "SELECT confirmed FROM state_daily WHERE date < ? AND confirmed IS NOT NULL"
        " ORDER BY date DESC LIMIT 1",
        (as_of.isoformat(),),
    ).fetchone()
    previous = State(previous_row["confirmed"]) if previous_row else None

    usable_count = sum(1 for a in axes.values() if a.usable)
    confidence = 0.0 if candidate in UNRESOLVED else min(
        1.0, (usable_count / 3) * min(streak / confirm_days, 1.0)
    )

    db.save_state(conn, as_of, candidate, confirmed, streak, confidence, axes_payload)

    transitioned = False
    if confirmed is not None and confirmed is not previous:
        transitioned = db.record_transition(
            conn, as_of, previous, confirmed, axes_payload,
            note=f"held {streak} day(s); {usable_count}/3 axes usable",
        )
        if transitioned:
            log.info("state transition: %s -> %s",
                     previous.value if previous else "none", confirmed.value)

    log.info("state: candidate=%s streak=%d confirmed=%s axes_usable=%d/3",
             candidate.value, streak, confirmed.value if confirmed else "none", usable_count)
    return Verdict(as_of=as_of, candidate=candidate, confirmed=confirmed,
                   days_in_state=streak, confidence=confidence, axes=axes_payload,
                   transitioned=transitioned, previous=previous)
