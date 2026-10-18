"""Typed records shared by every layer.

The epistemic tag is the spine of this system: it travels with a value from the
collector that produced it all the way to the dashboard cell that renders it,
so a modelled number can never be read as an observed one.
"""

from __future__ import annotations

import enum
from datetime import date, datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Tag(str, enum.Enum):
    """How much a number is worth trusting."""

    FACT = "fact"          # published figure, directly observed
    PROXY = "proxy"        # measures something adjacent to what we want
    ESTIMATE = "estimate"  # derived or modelled by us
    MANUAL = "manual"      # entered by a human from a document


class State(str, enum.Enum):
    """Joint reading of price x availability x tokens."""

    DEMAND_TIGHTENING = "DEMAND_TIGHTENING"
    TRAINING_SPIKE = "TRAINING_SPIKE"
    SUPPLY_WAVE = "SUPPLY_WAVE"
    DEMAND_CRACK = "DEMAND_CRACK"
    MARGIN_COMPRESSION = "MARGIN_COMPRESSION"
    # All three axes are readable, but together they match none of the five
    # readings. Distinct from UNDETERMINED, which means an axis is missing:
    # "nothing to conclude" and "cannot see" call for different responses.
    NO_PATTERN = "NO_PATTERN"
    UNDETERMINED = "UNDETERMINED"


#: States that are never confirmed and never alert.
UNRESOLVED = frozenset({State.NO_PATTERN, State.UNDETERMINED})


class Direction(str, enum.Enum):
    UP = "up"
    DOWN = "down"
    FLAT = "flat"
    UNKNOWN = "unknown"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Observation(BaseModel):
    """One reading, or one explicit failure to obtain a reading.

    A failed collection is still a row: `value` is None and `error` says why.
    That is what makes a gap visible instead of silent.
    """

    model_config = ConfigDict(use_enum_values=False)

    source: str
    metric_key: str
    ts: datetime
    value: float | None = None
    unit: str = ""
    tag: Tag = Tag.FACT
    meta: dict[str, Any] = Field(default_factory=dict)
    raw_payload_hash: str | None = None
    collector_version: str = "0"
    error: str | None = None

    @field_validator("ts")
    @classmethod
    def _tz_aware(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v

    @field_validator("value")
    @classmethod
    def _finite(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("value must be finite")
        return v

    @property
    def failed(self) -> bool:
        return self.value is None

    def day(self) -> date:
        return self.ts.date()


class DailyMetric(BaseModel):
    """A normalized daily value, aggregated from one or more observations."""

    model_config = ConfigDict(use_enum_values=False)

    date: date
    metric_key: str
    value: float | None
    tag: Tag
    confidence: float = 1.0
    n_inputs: int = 0
    meta: dict[str, Any] = Field(default_factory=dict)


class Signal(BaseModel):
    """A derived signal, with the honesty flags the SPEC requires."""

    model_config = ConfigDict(use_enum_values=False)

    date: date
    signal_key: str
    value: float | None
    tag: Tag = Tag.ESTIMATE
    confidence: float = 1.0
    history_sufficient: bool = False
    direction: Direction = Direction.UNKNOWN
    inputs: dict[str, Any] = Field(default_factory=dict)
    note: str = ""

    @property
    def usable(self) -> bool:
        """A value we may act on: present and backed by enough history."""
        return self.value is not None and self.history_sufficient


class CollectorRun(BaseModel):
    collector: str
    started_at: datetime
    finished_at: datetime | None = None
    status: str = "ok"  # ok | partial | failed | skipped
    rows: int = 0
    message: str = ""
