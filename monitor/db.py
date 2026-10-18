"""Three-layer storage.

  raw_observations  immutable, append-only, one row per reading OR failure
  metrics_daily     normalized daily series, recomputed from raw
  signals_daily     derived signals and state evaluations

The raw layer is kept even where it looks redundant: sources change their page
structure without notice, and re-deriving from stored payloads is the only way
to repair history after the fact.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from monitor.models import DailyMetric, Observation, Signal, State, Tag

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "monitor.db"


def _iso(value: datetime | date) -> str:
    if isinstance(value, datetime):
        v = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat(timespec="seconds")
    return value.isoformat()


MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS raw_observations (
            id                INTEGER PRIMARY KEY,
            source            TEXT NOT NULL,
            metric_key        TEXT NOT NULL,
            ts                TEXT NOT NULL,
            value             REAL,
            unit              TEXT,
            tag               TEXT NOT NULL,
            meta              TEXT,
            raw_payload_hash  TEXT,
            collector_version TEXT,
            error             TEXT,
            fetched_at        TEXT NOT NULL,
            UNIQUE (source, metric_key, ts)
        );
        CREATE INDEX IF NOT EXISTS idx_raw_key_ts ON raw_observations (metric_key, ts);
        CREATE INDEX IF NOT EXISTS idx_raw_source ON raw_observations (source, ts);

        CREATE TABLE IF NOT EXISTS metrics_daily (
            date        TEXT NOT NULL,
            metric_key  TEXT NOT NULL,
            value       REAL,
            tag         TEXT NOT NULL,
            confidence  REAL NOT NULL DEFAULT 1.0,
            n_inputs    INTEGER NOT NULL DEFAULT 0,
            meta        TEXT,
            computed_at TEXT NOT NULL,
            PRIMARY KEY (date, metric_key)
        );

        CREATE TABLE IF NOT EXISTS signals_daily (
            date               TEXT NOT NULL,
            signal_key         TEXT NOT NULL,
            value              REAL,
            tag                TEXT NOT NULL,
            confidence         REAL NOT NULL DEFAULT 1.0,
            history_sufficient INTEGER NOT NULL DEFAULT 0,
            direction          TEXT,
            inputs             TEXT,
            note               TEXT,
            computed_at        TEXT NOT NULL,
            PRIMARY KEY (date, signal_key)
        );

        CREATE TABLE IF NOT EXISTS state_daily (
            date         TEXT PRIMARY KEY,
            candidate    TEXT NOT NULL,
            confirmed    TEXT,
            days_in_state INTEGER NOT NULL DEFAULT 0,
            confidence   REAL NOT NULL DEFAULT 0,
            axes         TEXT,
            computed_at  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS state_transitions (
            id          INTEGER PRIMARY KEY,
            date        TEXT NOT NULL,
            from_state  TEXT,
            to_state    TEXT NOT NULL,
            axes        TEXT,
            note        TEXT,
            created_at  TEXT NOT NULL,
            UNIQUE (date, to_state)
        );

        CREATE TABLE IF NOT EXISTS collector_runs (
            id          INTEGER PRIMARY KEY,
            collector   TEXT NOT NULL,
            started_at  TEXT NOT NULL,
            finished_at TEXT,
            status      TEXT NOT NULL,
            rows        INTEGER DEFAULT 0,
            message     TEXT
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id         INTEGER PRIMARY KEY,
            date       TEXT NOT NULL,
            kind       TEXT NOT NULL,
            subject    TEXT,
            body_hash  TEXT,
            sent_at    TEXT,
            status     TEXT,
            UNIQUE (date, kind, body_hash)
        );
        """,
    ),
    (
        2,
        # metrics_daily is keyed (date, metric_key), but every signal reads it by
        # metric_key. Without this index each per-series read was a full scan, and
        # the signal step took close to two minutes a run.
        """
        CREATE INDEX IF NOT EXISTS idx_metrics_key_date ON metrics_daily (metric_key, date);
        CREATE INDEX IF NOT EXISTS idx_signals_key_date ON signals_daily (signal_key, date);
        CREATE INDEX IF NOT EXISTS idx_raw_fetched ON raw_observations (fetched_at);

        CREATE TABLE IF NOT EXISTS kv (
            key        TEXT PRIMARY KEY,
            value      TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quality_issues (
            date      TEXT NOT NULL,
            check_key TEXT NOT NULL,
            subject   TEXT NOT NULL,
            severity  TEXT NOT NULL,
            detail    TEXT,
            PRIMARY KEY (date, check_key, subject)
        );
        """,
    ),
]


def connect(db_path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version"
        " (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    current = conn.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"] or 0
    for version, script in MIGRATIONS:
        if version <= current:
            continue
        log.info("applying migration %d", version)
        conn.executescript(script)
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, _iso(datetime.now(timezone.utc))),
        )
        current = version
    conn.commit()
    return current


@contextmanager
def session(db_path: Path | str = DEFAULT_DB) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        migrate(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def insert_observations(conn: sqlite3.Connection, observations: Iterable[Observation]) -> int:
    """Append raw readings and failures alike.

    Existing (source, metric_key, ts) rows are left untouched, which is what
    makes a same-day re-run a no-op instead of a duplicate.
    """
    fetched_at = _iso(datetime.now(timezone.utc))
    rows = [
        (
            o.source, o.metric_key, _iso(o.ts), o.value, o.unit,
            o.tag.value if isinstance(o.tag, Tag) else str(o.tag),
            json.dumps(o.meta, ensure_ascii=False, sort_keys=True, default=str),
            o.raw_payload_hash, o.collector_version, o.error, fetched_at,
        )
        for o in observations
    ]
    if not rows:
        return 0
    cur = conn.executemany(
        "INSERT OR IGNORE INTO raw_observations"
        " (source, metric_key, ts, value, unit, tag, meta, raw_payload_hash,"
        "  collector_version, error, fetched_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return cur.rowcount


def upsert_daily_metrics(conn: sqlite3.Connection, metrics: Iterable[DailyMetric]) -> int:
    computed_at = _iso(datetime.now(timezone.utc))
    rows = [
        (
            _iso(m.date), m.metric_key, m.value,
            m.tag.value if isinstance(m.tag, Tag) else str(m.tag),
            m.confidence, m.n_inputs,
            json.dumps(m.meta, ensure_ascii=False, sort_keys=True, default=str),
            computed_at,
        )
        for m in metrics
    ]
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO metrics_daily (date, metric_key, value, tag, confidence, n_inputs, meta, computed_at)"
        " VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT (date, metric_key) DO UPDATE SET"
        "   value=excluded.value, tag=excluded.tag, confidence=excluded.confidence,"
        "   n_inputs=excluded.n_inputs, meta=excluded.meta, computed_at=excluded.computed_at",
        rows,
    )
    conn.commit()
    return len(rows)


def upsert_signals(conn: sqlite3.Connection, signals: Iterable[Signal]) -> int:
    computed_at = _iso(datetime.now(timezone.utc))
    rows = [
        (
            _iso(s.date), s.signal_key, s.value,
            s.tag.value if isinstance(s.tag, Tag) else str(s.tag),
            s.confidence, int(s.history_sufficient),
            s.direction.value if hasattr(s.direction, "value") else str(s.direction),
            json.dumps(s.inputs, ensure_ascii=False, sort_keys=True, default=str),
            s.note, computed_at,
        )
        for s in signals
    ]
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO signals_daily"
        " (date, signal_key, value, tag, confidence, history_sufficient, direction, inputs, note, computed_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT (date, signal_key) DO UPDATE SET"
        "   value=excluded.value, tag=excluded.tag, confidence=excluded.confidence,"
        "   history_sufficient=excluded.history_sufficient, direction=excluded.direction,"
        "   inputs=excluded.inputs, note=excluded.note, computed_at=excluded.computed_at",
        rows,
    )
    conn.commit()
    return len(rows)


def kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, _iso(datetime.now(timezone.utc))),
    )
    conn.commit()


def replace_quality_issues(conn: sqlite3.Connection, day: date,
                           issues: Iterable[dict[str, Any]]) -> int:
    """Today's issues replace today's previous set; earlier days are history."""
    conn.execute("DELETE FROM quality_issues WHERE date = ?", (_iso(day),))
    rows = [(_iso(day), i["check"], i["subject"], i["severity"],
             json.dumps(i.get("detail") or {}, ensure_ascii=False, sort_keys=True, default=str))
            for i in issues]
    conn.executemany(
        "INSERT OR REPLACE INTO quality_issues (date, check_key, subject, severity, detail)"
        " VALUES (?,?,?,?,?)", rows)
    conn.commit()
    return len(rows)


def quality_issues_on(conn: sqlite3.Connection, day: date) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM quality_issues WHERE date = ?"
        " ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,"
        " check_key, subject", (_iso(day),),
    ).fetchall()


def record_run(conn: sqlite3.Connection, collector: str, started_at: datetime,
               status: str, rows: int = 0, message: str = "") -> None:
    conn.execute(
        "INSERT INTO collector_runs (collector, started_at, finished_at, status, rows, message)"
        " VALUES (?,?,?,?,?,?)",
        (collector, _iso(started_at), _iso(datetime.now(timezone.utc)), status, rows, message[:2000]),
    )
    conn.commit()


def save_state(conn: sqlite3.Connection, day: date, candidate: State, confirmed: State | None,
               days_in_state: int, confidence: float, axes: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO state_daily (date, candidate, confirmed, days_in_state, confidence, axes, computed_at)"
        " VALUES (?,?,?,?,?,?,?)"
        " ON CONFLICT (date) DO UPDATE SET candidate=excluded.candidate, confirmed=excluded.confirmed,"
        "   days_in_state=excluded.days_in_state, confidence=excluded.confidence,"
        "   axes=excluded.axes, computed_at=excluded.computed_at",
        (
            _iso(day), candidate.value, confirmed.value if confirmed else None,
            days_in_state, confidence,
            json.dumps(axes, ensure_ascii=False, sort_keys=True, default=str),
            _iso(datetime.now(timezone.utc)),
        ),
    )
    conn.commit()


def record_transition(conn: sqlite3.Connection, day: date, from_state: State | None,
                      to_state: State, axes: dict[str, Any], note: str = "") -> bool:
    """Log a confirmed state change. Returns True if it was new."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO state_transitions (date, from_state, to_state, axes, note, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (
            _iso(day), from_state.value if from_state else None, to_state.value,
            json.dumps(axes, ensure_ascii=False, sort_keys=True, default=str),
            note, _iso(datetime.now(timezone.utc)),
        ),
    )
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def raw_series(conn: sqlite3.Connection, metric_key: str, *, since: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM raw_observations WHERE metric_key = ? AND value IS NOT NULL"
    params: list[Any] = [metric_key]
    if since:
        sql += " AND ts >= ?"
        params.append(since)
    return conn.execute(sql + " ORDER BY ts", params).fetchall()


def raw_keys_like(conn: sqlite3.Connection, pattern: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT metric_key FROM raw_observations WHERE metric_key LIKE ? ORDER BY metric_key",
        (pattern,),
    ).fetchall()
    return [r["metric_key"] for r in rows]


def raw_on_day(conn: sqlite3.Connection, pattern: str, day: date) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM raw_observations WHERE metric_key LIKE ?"
        " AND substr(ts,1,10) = ? AND value IS NOT NULL ORDER BY metric_key, ts",
        (pattern, day.isoformat()),
    ).fetchall()


def _until(day: date | str | None) -> str:
    """Upper date bound for reads. Recomputing an earlier day must not see the
    days after it, or a rebuilt history quietly uses the future."""
    if day is None:
        return "9999-12-31"
    return day if isinstance(day, str) else day.isoformat()


def daily_series(conn: sqlite3.Connection, metric_key: str,
                 until: date | str | None = None) -> list[tuple[str, float]]:
    rows = conn.execute(
        "SELECT date, value FROM metrics_daily WHERE metric_key = ? AND value IS NOT NULL"
        " AND date <= ? ORDER BY date",
        (metric_key, _until(until)),
    ).fetchall()
    return [(r["date"], r["value"]) for r in rows]


def daily_keys_like(conn: sqlite3.Connection, pattern: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT metric_key FROM metrics_daily WHERE metric_key LIKE ? ORDER BY metric_key",
        (pattern,),
    ).fetchall()
    return [r["metric_key"] for r in rows]


def signal_series(conn: sqlite3.Connection, signal_key: str,
                  until: date | str | None = None) -> list[tuple[str, float]]:
    rows = conn.execute(
        "SELECT date, value FROM signals_daily WHERE signal_key = ? AND value IS NOT NULL"
        " AND date <= ? ORDER BY date",
        (signal_key, _until(until)),
    ).fetchall()
    return [(r["date"], r["value"]) for r in rows]


def latest_signals(conn: sqlite3.Connection, day: date) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM signals_daily WHERE date = ? ORDER BY signal_key", (day.isoformat(),)
    ).fetchall()


def state_on(conn: sqlite3.Connection, day: date) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM state_daily WHERE date = ?", (day.isoformat(),)).fetchone()


def state_history(conn: sqlite3.Connection, limit: int = 30) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM state_daily ORDER BY date DESC LIMIT ?", (limit,)
    ).fetchall()


def last_runs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT r.* FROM collector_runs r"
        " JOIN (SELECT collector, MAX(id) id FROM collector_runs GROUP BY collector) l"
        "   ON r.id = l.id ORDER BY r.collector"
    ).fetchall()


def failed_collectors(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return [r for r in last_runs(conn) if r["status"] in ("failed", "partial")]


def daily_sum_by_date(conn: sqlite3.Connection, pattern: str,
                      until: date | str | None = None) -> list[tuple[str, float]]:
    """Total across every series matching `pattern`, per day, in one query.

    Fetching each series separately meant ~830 round trips per day rendered,
    which made the 60-day archive page take about a minute. The aggregation
    belongs in SQL.
    """
    rows = conn.execute(
        "SELECT date, SUM(value) AS total FROM metrics_daily"
        " WHERE metric_key LIKE ? AND value IS NOT NULL AND date <= ?"
        " GROUP BY date ORDER BY date",
        (pattern, _until(until)),
    ).fetchall()
    return [(r["date"], r["total"]) for r in rows]


def daily_values_by_date(conn: sqlite3.Connection, pattern: str,
                         until: date | str | None = None) -> dict[str, list[float]]:
    """Every value per day for series matching `pattern`, for medians."""
    rows = conn.execute(
        "SELECT date, value FROM metrics_daily"
        " WHERE metric_key LIKE ? AND value IS NOT NULL AND date <= ? ORDER BY date",
        (pattern, _until(until)),
    ).fetchall()
    out: dict[str, list[float]] = {}
    for row in rows:
        out.setdefault(row["date"], []).append(row["value"])
    return out


def daily_values_by_key(conn: sqlite3.Connection, pattern: str,
                        until: date | str | None = None) -> dict[str, list[tuple[str, float]]]:
    """{metric_key: [(date, value)]} for series matching `pattern`, one query."""
    rows = conn.execute(
        "SELECT metric_key, date, value FROM metrics_daily"
        " WHERE metric_key LIKE ? AND value IS NOT NULL AND date <= ? ORDER BY metric_key, date",
        (pattern, _until(until)),
    ).fetchall()
    out: dict[str, list[tuple[str, float]]] = {}
    for row in rows:
        out.setdefault(row["metric_key"], []).append((row["date"], row["value"]))
    return out
