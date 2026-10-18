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


WATERMARK_KEY = "normalize.watermark"


def normalize_daily(conn, as_of: date, lookback_days: int = 400, *, full: bool = False) -> int:
    """Fold raw observations into one value per metric per day.

    Several readings for the same day (intraday runs) collapse to their median,
    which is robust to a single bad scrape without discarding real movement.
    A day whose only rows are failures produces a NULL daily value carrying the
    error, so the gap survives into the dashboard instead of disappearing.

    Incremental by default: only the (metric, day) groups that received a raw
    row since the last pass are recomputed. Re-deriving all 150k rows every run
    took half a minute and grew daily. `full=True` recomputes everything and
    drops daily rows whose raw rows no longer exist -- needed after a raw
    relabelling such as scripts/fix_together_column_shift.py.
    """
    since = (as_of.toordinal() - lookback_days)
    since_iso = date.fromordinal(max(since, 1)).isoformat()
    watermark = None if full else db.kv_get(conn, WATERMARK_KEY)

    if watermark is None:
        rows = conn.execute(
            "SELECT metric_key, substr(ts,1,10) AS day, value, unit, tag, error, meta, fetched_at"
            " FROM raw_observations WHERE substr(ts,1,10) >= ? ORDER BY metric_key, day",
            (since_iso,),
        ).fetchall()
    else:
        # Every row of every group touched since the watermark, not just the
        # new rows: a day's median needs all of that day's readings.
        rows = conn.execute(
            "SELECT r.metric_key, substr(r.ts,1,10) AS day, r.value, r.unit, r.tag, r.error,"
            "       r.meta, r.fetched_at"
            " FROM raw_observations r"
            " JOIN (SELECT DISTINCT metric_key, substr(ts,1,10) AS day FROM raw_observations"
            "       WHERE fetched_at >= ?) t"
            "   ON r.metric_key = t.metric_key AND substr(r.ts,1,10) = t.day"
            " ORDER BY r.metric_key, day",
            (watermark,),
        ).fetchall()

    grouped: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for row in rows:
        grouped[(row["metric_key"], row["day"])].append(row)

    if full:
        # A daily row with no raw rows behind it is a value nobody observed.
        orphans = conn.execute(
            "DELETE FROM metrics_daily WHERE NOT EXISTS ("
            " SELECT 1 FROM raw_observations r WHERE r.metric_key = metrics_daily.metric_key"
            " AND substr(r.ts,1,10) = metrics_daily.date)"
        ).rowcount
        if orphans:
            log.info("normalize: removed %d daily rows with no raw readings behind them", orphans)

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
    if rows:
        db.kv_set(conn, WATERMARK_KEY, max(r["fetched_at"] for r in rows))
    log.info("normalized %d daily metric rows across %d series%s",
             written, len({k for k, _ in grouped}), " (full pass)" if watermark is None else "")
    return written
