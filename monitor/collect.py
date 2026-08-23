"""Collection and daily normalization.

Raw observations may arrive several times a day and at differing timestamps.
`normalize_daily` folds them into one value per (date, metric_key), which is
what the signal layer consumes. The raw layer is never modified.
"""

from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from datetime import date
from typing import Any

from monitor import db
from monitor.models import DailyMetric, Observation, Tag

log = logging.getLogger(__name__)


def collect_all(conn, collectors, as_of: date) -> dict[str, str]:
    """Run every collector in isolation. Returns {name: status}."""
    statuses: dict[str, str] = {}
    for collector in collectors:
        run, observations = collector.run(as_of)
        statuses[run.collector] = run.status
        if observations:
            written = db.insert_observations(conn, observations)
            log.info("%s: %d new rows (%d returned, rest already stored)",
                     run.collector, written, len(observations))
        db.record_run(conn, run.collector, run.started_at, run.status,
                      rows=run.rows, message=run.message)
    return statuses


def _tag_of(rows: list[Any]) -> Tag:
    """The weakest tag among the inputs wins.

    Mixing a fact and a proxy yields a proxy: an aggregate can never be more
    trustworthy than its least trustworthy input.
    """
    order = [Tag.FACT, Tag.PROXY, Tag.ESTIMATE, Tag.MANUAL]
    tags = {str(r["tag"]) for r in rows}
    worst = Tag.FACT
    for candidate in order:
        if candidate.value in tags:
            worst = candidate
    return worst


def normalize_daily(conn, as_of: date, lookback_days: int = 400) -> int:
    """Fold raw observations into one value per metric per day.

    Several readings for the same day (intraday runs) collapse to their median,
    which is robust to a single bad scrape without discarding real movement.
    A day whose only rows are failures produces a NULL daily value carrying the
    error, so the gap survives into the dashboard instead of disappearing.
    """
    since = (as_of.toordinal() - lookback_days)
    since_iso = date.fromordinal(max(since, 1)).isoformat()

    rows = conn.execute(
        "SELECT metric_key, substr(ts,1,10) AS day, value, unit, tag, error, meta"
        " FROM raw_observations WHERE substr(ts,1,10) >= ? ORDER BY metric_key, day",
        (since_iso,),
    ).fetchall()

    grouped: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in rows:
        grouped[(row["metric_key"], row["day"])].append(row)

    metrics: list[DailyMetric] = []
    for (metric_key, day), items in grouped.items():
        values = [r["value"] for r in items if r["value"] is not None]
        errors = [r["error"] for r in items if r["error"]]
        if values:
            metrics.append(DailyMetric(
                date=date.fromisoformat(day), metric_key=metric_key,
                value=statistics.median(values), tag=_tag_of(items),
                confidence=1.0, n_inputs=len(values),
                meta={"readings": len(values),
                      "spread": (max(values) - min(values)) if len(values) > 1 else 0.0},
            ))
        else:
            # Recorded failure: the value is missing and we know why.
            metrics.append(DailyMetric(
                date=date.fromisoformat(day), metric_key=metric_key,
                value=None, tag=_tag_of(items), confidence=0.0, n_inputs=0,
                meta={"error": errors[0] if errors else "no reading"},
            ))

    written = db.upsert_daily_metrics(conn, metrics)
    log.info("normalized %d daily metric rows across %d series",
             written, len({k for k, _ in grouped}))
    return written
