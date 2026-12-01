#!/usr/bin/env python
"""AI Infrastructure Daily Signal Monitor — entry point.

    python run.py                  collect, normalize, derive, evaluate, report
    python run.py --collect-only   stop after collection
    python run.py --no-collect     recompute and re-render from stored raw data
    python run.py --list-sources   which collectors are live, and why not
    python run.py --as-of DATE     recompute for an earlier date
    python run.py --no-email       do everything except send
    python run.py --rebuild        recompute every stored day from raw, oldest
                                   first (after a parser fix or a relabelling)
    python run.py --force          run even if a run finished minutes ago

Exit code is 0 when the run completed, even if individual collectors failed --
their status is recorded and surfaced. A non-zero exit means the run itself
broke (config, database, renderer).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from monitor import collect, db, guard  # noqa: E402
from monitor.collectors import build_all  # noqa: E402

log = logging.getLogger("run")


class KeepAwake:
    """Stop Windows sleeping while a run is in progress.

    Without this a run that starts near bedtime is suspended mid-flight and
    resumes days later, still holding the scheduler's "already running" slot —
    which is how two consecutive daily runs were skipped by one stuck process.
    """

    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001

    def __enter__(self):
        self._held = False
        if sys.platform == "win32":
            try:
                import ctypes

                ok = ctypes.windll.kernel32.SetThreadExecutionState(
                    self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED)
                self._held = bool(ok)
            except Exception as exc:  # noqa: BLE001 -- never block the run
                log.debug("could not request wake lock: %s", exc)
        return self

    def __exit__(self, *_exc):
        if self._held:
            try:
                import ctypes

                ctypes.windll.kernel32.SetThreadExecutionState(self.ES_CONTINUOUS)
            except Exception:  # noqa: BLE001
                pass
        return False


def setup_logging(verbose: bool = False) -> None:
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    # The project path can contain Hebrew and the Windows console defaults to a
    # codepage that cannot encode it; without this every path log raises.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    handlers: list[logging.Handler] = []
    # Under pythonw.exe there is no console and sys.stdout is None; attaching a
    # StreamHandler to it makes every log call raise inside logging.
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    try:
        handlers.append(logging.FileHandler(ROOT / "data" / "run.log", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-26s %(message)s",
        handlers=handlers, force=True,
    )
    for noisy in ("httpx", "httpcore", "urllib3", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def load_config() -> dict[str, Any]:
    config: dict[str, Any] = {}
    for name in ("sources.yaml", "thresholds.yaml"):
        path = ROOT / "config" / name
        if path.exists():
            config.update(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
        else:
            log.warning("config/%s not found", name)
    return config


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    path = ROOT / ".env"
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip().strip('"').strip("'")
    env.update({k: v for k, v in os.environ.items()
                if k.startswith(("SMTP_", "ALERT_", "SILICONDATA_", "MONITOR_")) and v})
    return {k: v for k, v in env.items() if v}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Infrastructure Daily Signal Monitor")
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--no-collect", action="store_true")
    parser.add_argument("--no-email", action="store_true")
    parser.add_argument("--list-sources", action="store_true")
    parser.add_argument("--test-email", action="store_true",
                        help="send today's mail now and report what happened")
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD")
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--timeout-minutes", type=int, default=25,
                        help="abort the run after this long (0 disables)")
    parser.add_argument("--rebuild", action="store_true",
                        help="re-derive every stored day: full normalisation, then "
                             "signals, states and quality day by day")
    parser.add_argument("--force", action="store_true",
                        help="run even if the last collection was moments ago")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    config = load_config()
    env = load_env()
    as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()

    collectors = build_all(config, env)
    if args.source:
        wanted = {s.lower() for s in args.source}
        unknown = wanted - {c.name for c in collectors}
        if unknown:
            log.error("unknown source(s): %s", ", ".join(sorted(unknown)))
            return 2
        collectors = [c for c in collectors if c.name in wanted]

    if args.list_sources:
        print(f"{'collector':<16} {'state':<9} reason")
        print("-" * 72)
        for c in collectors:
            ok, reason = c.enabled()
            print(f"{c.name:<16} {'enabled' if ok else 'disabled':<9} {reason}")
        return 0

    if args.test_email:
        from monitor.notify import EmailNotifier

        notifier = EmailNotifier(env)
        ok, reason = notifier.available()
        print(f"recipient  : {', '.join(notifier.to) or '(not set)'}")
        print(f"sender     : {notifier.sender or '(not set)'}")
        print(f"server     : {notifier.host}:{notifier.port}")
        print(f"credential : {notifier.password_source}")
        if not ok:
            print(f"\nNOT READY: {reason}")
            return 1
        with db.session(Path(env.get("MONITOR_DB_PATH") or (ROOT / "data" / "monitor.db"))) as conn:
            from monitor import alerts

            subject, body = alerts.build_picture_digest(conn, config, as_of)
        print("\nsending...")
        sent = notifier.send(subject, body)
        print("SENT" if sent else "FAILED -- see the warning above")
        return 0 if sent else 1

    log.info("run start: as_of=%s", as_of)
    if not guard.claim_lock():
        # Another run is mid-flight. It will write everything this one would.
        return 0
    try:
        return _run(args, config, env, collectors, as_of)
    finally:
        guard.release_lock()


def _recent_collection(conn, minutes: int) -> str | None:
    """Finish time of a GPU collection within the last `minutes`, if any.

    Three triggers (22:00, every four hours, and logon) mean a fresh boot an
    hour after a run starts another. The scrapers are polite by design; a page
    fetched an hour ago has nothing new to say.
    """
    row = conn.execute(
        "SELECT MAX(finished_at) AS last FROM collector_runs"
        " WHERE collector = 'gpu_prices' AND status IN ('ok', 'partial')"
    ).fetchone()
    if not row or not row["last"]:
        return None
    from datetime import timezone

    last = datetime.fromisoformat(row["last"])
    age = (datetime.now(timezone.utc) - last).total_seconds() / 60
    return row["last"] if age < minutes else None


def rebuild(conn, config: dict[str, Any], as_of: date) -> int:
    """Recompute the derived layers for every stored day, oldest first.

    Order matters: a state's streak reads the days before it, so each day is
    evaluated only after all earlier days are. Every read in the signal layer
    is bounded by the day being computed, so no day sees its future.
    """
    from monitor import quality, signals, states

    collect.normalize_daily(conn, as_of, full=True)
    days = [r["date"] for r in conn.execute(
        "SELECT DISTINCT date FROM metrics_daily WHERE (metric_key LIKE 'price.%'"
        " OR metric_key LIKE 'tokens.volume.%') AND value IS NOT NULL AND date <= ?"
        " ORDER BY date", (as_of.isoformat(),))]
    for table in ("signals_daily", "state_daily", "state_transitions", "quality_issues"):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    for i, day_iso in enumerate(days, 1):
        day = date.fromisoformat(day_iso)
        guard.heartbeat(f"rebuild {day_iso}")
        signals.compute_all(conn, config, day)
        states.evaluate(conn, config, day)
        quality.evaluate(conn, config, day)
        if i % 10 == 0 or i == len(days):
            log.info("rebuild: %d/%d days (%s)", i, len(days), day_iso)
    return len(days)


def _run(args, config, env, collectors, as_of: date) -> int:
    if args.timeout_minutes:
        guard.start_watchdog(args.timeout_minutes if not args.rebuild
                             else max(args.timeout_minutes, 90))
    db_path = Path(env.get("MONITOR_DB_PATH") or (ROOT / "data" / "monitor.db"))
    statuses: dict[str, str] = {}

    try:
        with KeepAwake(), db.session(db_path) as conn:
            log.info("database %s (schema v%s)", db_path,
                     conn.execute("SELECT MAX(version) v FROM schema_version").fetchone()["v"])

            min_gap = int(((config.get("collect") or {}).get("min_interval_minutes")) or 0)
            if (not args.no_collect and not args.force and not args.rebuild
                    and as_of == date.today() and min_gap):
                last = _recent_collection(conn, min_gap)
                if last:
                    log.info("collection finished at %s, under %d minutes ago -- nothing new "
                             "to fetch; use --force to run anyway", last, min_gap)
                    return 0

            if not args.no_collect:
                from monitor.collectors.base import wait_for_network

                guard.heartbeat("network")
                if not wait_for_network():
                    log.warning("network did not come up within 90s -- collecting anyway, "
                                "failures will be recorded")
                guard.heartbeat("collect")
                statuses = collect.collect_all(conn, collectors, as_of)
            guard.heartbeat("normalize")
            if args.rebuild:
                n = rebuild(conn, config, as_of)
                log.info("rebuild: %d day(s) re-derived from raw", n)
            else:
                collect.normalize_daily(conn, as_of)

            if args.collect_only:
                log.info("collect-only: stopping before the signal layer")
                return 0

            try:
                from monitor import signals

                guard.heartbeat("signals")
                n = signals.compute_all(conn, config, as_of)
                log.info("signals: %d computed", n)
            except ImportError:
                log.warning("signals module not available yet -- skipping")

            try:
                from monitor import states

                guard.heartbeat("states")
                verdict = states.evaluate(conn, config, as_of)
                log.info("state: candidate=%s confirmed=%s (%d day(s))",
                         verdict.candidate.value,
                         verdict.confirmed.value if verdict.confirmed else "none",
                         verdict.days_in_state)
            except ImportError:
                log.warning("states module not available yet -- skipping")

            try:
                from monitor import quality

                guard.heartbeat("quality")
                quality.evaluate(conn, config, as_of)
            except Exception as exc:  # noqa: BLE001 -- the checks must never stop the run
                log.warning("quality checks failed: %s: %s", type(exc).__name__, exc)

            try:
                from monitor import dashboard

                guard.heartbeat("dashboard")
                for path in dashboard.render(conn, config, as_of, statuses):
                    log.info("wrote %s", path)
            except ImportError:
                log.warning("dashboard module not available yet -- skipping")

            # The local record: one file per day, plus the accumulating
            # history page. Written before notifying, so the archive is on
            # disk even if a channel fails.
            try:
                from monitor import archive

                for path in archive.write_all(conn, config, as_of):
                    log.info("wrote %s", path)
            except Exception as exc:  # noqa: BLE001
                log.warning("archive failed: %s: %s", type(exc).__name__, exc)

            if not args.no_email:
                try:
                    from monitor import alerts

                    guard.heartbeat("notify")
                    sent = alerts.dispatch(conn, config, env, as_of)
                    log.info("alerts: %s", sent)
                except ImportError:
                    log.warning("alerts module not available yet -- skipping")
    except Exception as exc:  # noqa: BLE001
        log.error("run aborted: %s: %s", type(exc).__name__, exc)
        return 1

    if statuses:
        log.info("collector summary: %s",
                 ", ".join(f"{k}={v}" for k, v in sorted(statuses.items())))
    guard.heartbeat("complete")
    log.info("run complete at %s", datetime.now().isoformat(timespec="seconds"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
