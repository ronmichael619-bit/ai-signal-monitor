"""Keeping the daily run from wedging.

Three failures were observed in production, and each one silently cost days of
data:

  1. The machine slept mid-run. The process was suspended, not killed, and
     stayed "Running" for 50 hours.
  2. Task Scheduler then refused every later trigger, because a run was
     nominally still active. Switching to StopExisting did not help: the
     triggers themselves were being missed while the machine was off, so
     nothing ever arrived to stop the ghost.
  3. The watchdog did not fire. `threading.Timer` counts monotonic time, which
     on Windows does not advance while the system sleeps, so a suspended
     process never reaches its deadline.

The fixes here do not depend on the scheduler behaving well:

  - a wall-clock watchdog, which notices that days passed even if the process
    was frozen for them
  - a lock file naming the running PID, so a new run can put down a previous
    instance itself rather than waiting for the scheduler to do it
  - a heartbeat, so the next investigation starts from "it stopped here"
    instead of an empty log
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / "data" / "run.lock"
HEARTBEAT_PATH = ROOT / "data" / "heartbeat.json"


def _process_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate(pid: int) -> bool:
    try:
        if sys.platform == "win32":
            import ctypes

            PROCESS_TERMINATE = 0x0001
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if not handle:
                return False
            try:
                return bool(ctypes.windll.kernel32.TerminateProcess(handle, 1))
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        os.kill(pid, 9)
        return True
    except OSError:
        return False


def claim_lock(max_age_minutes: int = 40) -> None:
    """Take ownership of the run, displacing a previous instance if needed.

    Relying on the scheduler to prevent overlap has already failed twice, so a
    run asserts the claim itself: if the recorded PID is still alive and older
    than a plausible run, it is terminated.
    """
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOCK_PATH.exists():
            try:
                previous = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                previous = {}
            pid = int(previous.get("pid") or 0)
            started = previous.get("started_at")
            if pid and _process_alive(pid):
                age_minutes = None
                if started:
                    try:
                        age_minutes = (
                            datetime.now(timezone.utc) - datetime.fromisoformat(started)
                        ).total_seconds() / 60
                    except ValueError:
                        age_minutes = None
                if age_minutes is None or age_minutes > max_age_minutes:
                    killed = _terminate(pid)
                    log.warning(
                        "a previous run (pid %d, started %s) was still alive after "
                        "%s minutes -- %s it and continuing",
                        pid, started or "unknown",
                        f"{age_minutes:.0f}" if age_minutes is not None else "?",
                        "terminated" if killed else "failed to terminate",
                    )
                else:
                    log.warning("another run (pid %d) started %.0f minutes ago is still "
                                "active; continuing anyway", pid, age_minutes)

        LOCK_PATH.write_text(
            json.dumps({"pid": os.getpid(),
                        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
            encoding="utf-8",
        )
    except OSError as exc:
        log.debug("could not manage the run lock: %s", exc)


def release_lock() -> None:
    try:
        LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def heartbeat(stage: str) -> None:
    """Record where the run currently is.

    The 08-11 run consumed two minutes of CPU and wrote nothing to the log, so
    there was no way to tell what it had been doing. This makes the last
    completed stage durable.
    """
    try:
        HEARTBEAT_PATH.write_text(
            json.dumps({"stage": stage, "pid": os.getpid(),
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
            encoding="utf-8",
        )
    except OSError:
        pass


def last_heartbeat() -> dict | None:
    try:
        return json.loads(HEARTBEAT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def start_watchdog(minutes: int) -> None:
    """Abort the run once `minutes` of WALL CLOCK have passed.

    Wall clock, not monotonic: a process suspended by system sleep does not
    advance a monotonic timer, which is precisely why the previous watchdog
    never fired on a run frozen for six days.
    """
    deadline = datetime.now()

    def watch() -> None:
        while True:
            time.sleep(20)
            elapsed = (datetime.now() - deadline).total_seconds() / 60
            if elapsed > minutes:
                stage = (last_heartbeat() or {}).get("stage", "unknown")
                log.error(
                    "watchdog: %.0f minutes of wall clock elapsed (limit %d) while at "
                    "stage %r -- aborting so the next run is not blocked",
                    elapsed, minutes, stage,
                )
                release_lock()
                os._exit(2)

    thread = threading.Thread(target=watch, name="watchdog", daemon=True)
    thread.start()
