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


def _read_lock() -> dict:
    try:
        return json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def claim_lock(max_age_minutes: int = 40) -> bool:
    """Take ownership of the run. Returns False if another live run owns it.

    Two rules, both learned from the log:

      - A live run younger than `max_age_minutes` wins and this one stands
        down. The previous version logged "continuing anyway" and ran in
        parallel -- fourteen times -- duplicating every log line and toast and
        colliding on the output files (PermissionError, WinError 32).
      - A run older than that is presumed wedged (the machine slept mid-run)
        and is terminated, as before.

    The lock file is created with O_EXCL, so two runs started in the same
    second by two triggers cannot both believe they hold it.
    """
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(),
                          "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    for _attempt in range(3):
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            previous = _read_lock()
            pid = int(previous.get("pid") or 0)
            started = previous.get("started_at")
            age_minutes = None
            if started:
                try:
                    age_minutes = (datetime.now(timezone.utc)
                                   - datetime.fromisoformat(started)).total_seconds() / 60
                except ValueError:
                    age_minutes = None
            if pid and _process_alive(pid):
                if age_minutes is not None and age_minutes <= max_age_minutes:
                    log.info("another run (pid %d) started %.0f minute(s) ago is active -- "
                             "standing down", pid, age_minutes)
                    return False
                killed = _terminate(pid)
                log.warning("a previous run (pid %d, started %s) was still alive after %s "
                            "minutes -- %s it", pid, started or "unknown",
                            f"{age_minutes:.0f}" if age_minutes is not None else "?",
                            "terminated" if killed else "failed to terminate")
            elif not previous and age_minutes is None:
                # Unreadable lock: possibly being written right now by a run
                # that started this same second. Give it a moment.
                time.sleep(1.0)
                if _read_lock():
                    continue
            try:
                LOCK_PATH.unlink()
            except OSError:
                pass
            continue
        except OSError as exc:
            log.debug("could not manage the run lock: %s", exc)
            return True
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        return True
    log.warning("could not take the run lock after three attempts -- standing down")
    return False


def release_lock() -> None:
    """Remove the lock -- only if it is ours, so a run that stood down can
    never delete the lock of the run it deferred to."""
    try:
        owner = int(_read_lock().get("pid") or 0)
        if owner in (0, os.getpid()):
            LOCK_PATH.unlink(missing_ok=True)
    except (OSError, ValueError):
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
