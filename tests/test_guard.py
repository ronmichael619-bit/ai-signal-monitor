"""Guard tests: the run must not be able to wedge for days.

Three production failures motivate these -- a process suspended by system
sleep, a scheduler that then refused every later trigger, and a watchdog that
never fired because it counted monotonic time.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from monitor import guard


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(guard, "HEARTBEAT_PATH", tmp_path / "heartbeat.json")
    return tmp_path


class TestLock:
    def test_claim_records_this_process(self, paths):
        guard.claim_lock()
        data = json.loads(guard.LOCK_PATH.read_text(encoding="utf-8"))
        assert data["pid"] == os.getpid()

    def test_release_removes_it(self, paths):
        guard.claim_lock()
        guard.release_lock()
        assert not guard.LOCK_PATH.exists()

    def test_a_dead_previous_pid_is_ignored(self, paths):
        guard.LOCK_PATH.write_text(json.dumps(
            {"pid": 999999, "started_at": datetime.now(timezone.utc).isoformat()}),
            encoding="utf-8")
        guard.claim_lock()
        assert json.loads(guard.LOCK_PATH.read_text(encoding="utf-8"))["pid"] == os.getpid()

    def test_an_old_live_process_is_terminated(self, paths, monkeypatch):
        """A run frozen since yesterday must be put down, not waited on."""
        killed = []
        monkeypatch.setattr(guard, "_process_alive", lambda pid: True)
        monkeypatch.setattr(guard, "_terminate", lambda pid: killed.append(pid) or True)
        stale = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        guard.LOCK_PATH.write_text(json.dumps({"pid": 4242, "started_at": stale}),
                                   encoding="utf-8")
        guard.claim_lock(max_age_minutes=40)
        assert killed == [4242]

    def test_a_recent_live_process_is_left_alone(self, paths, monkeypatch):
        killed = []
        monkeypatch.setattr(guard, "_process_alive", lambda pid: True)
        monkeypatch.setattr(guard, "_terminate", lambda pid: killed.append(pid) or True)
        fresh = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        guard.LOCK_PATH.write_text(json.dumps({"pid": 4242, "started_at": fresh}),
                                   encoding="utf-8")
        assert guard.claim_lock(max_age_minutes=40) is False, "a live recent run wins"
        assert killed == []
        assert json.loads(guard.LOCK_PATH.read_text(encoding="utf-8"))["pid"] == 4242

    def test_standing_down_never_removes_the_other_runs_lock(self, paths, monkeypatch):
        monkeypatch.setattr(guard, "_process_alive", lambda pid: True)
        fresh = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        guard.LOCK_PATH.write_text(json.dumps({"pid": 4242, "started_at": fresh}),
                                   encoding="utf-8")
        assert guard.claim_lock() is False
        guard.release_lock()
        assert guard.LOCK_PATH.exists()

    def test_two_claims_in_one_process_cannot_both_win(self, paths, monkeypatch):
        """The second trigger of the same second must find the lock taken."""
        assert guard.claim_lock() is True
        monkeypatch.setattr(guard.os, "getpid", lambda: 31337)
        monkeypatch.setattr(guard, "_process_alive", lambda pid: True)
        assert guard.claim_lock() is False

    def test_a_corrupt_lock_does_not_stop_the_run(self, paths):
        guard.LOCK_PATH.write_text("not json at all", encoding="utf-8")
        guard.claim_lock()
        assert json.loads(guard.LOCK_PATH.read_text(encoding="utf-8"))["pid"] == os.getpid()


class TestHeartbeat:
    def test_records_the_current_stage(self, paths):
        guard.heartbeat("collect")
        assert guard.last_heartbeat()["stage"] == "collect"

    def test_latest_stage_wins(self, paths):
        guard.heartbeat("collect")
        guard.heartbeat("signals")
        assert guard.last_heartbeat()["stage"] == "signals"

    def test_absent_heartbeat_is_not_an_error(self, paths):
        assert guard.last_heartbeat() is None
