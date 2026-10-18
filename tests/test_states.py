"""State machine tests.

This is the layer whose output drives portfolio decisions, so it gets the
densest coverage: the SPEC's table, the 3-day confirmation rule, the refusal to
guess from two axes, and the transition audit trail.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from monitor import db, states
from monitor.models import Direction, Signal, State, Tag


def _axis(direction: Direction, usable: bool = True) -> states.Axis:
    return states.Axis("x", direction=direction, usable=usable)


def _axes(price: Direction, scarcity: Direction, tokens: Direction,
          usable: tuple[bool, bool, bool] = (True, True, True)) -> dict:
    return {
        "price": _axis(price, usable[0]),
        "availability": _axis(scarcity, usable[1]),
        "tokens": _axis(tokens, usable[2]),
    }


class TestClassificationTable:
    """The SPEC's table, expressed in scarcity terms (availability inverted)."""

    @pytest.mark.parametrize("price,scarcity,tokens,expected", [
        # SPEC: price up, instances available down (= scarcity up), tokens up
        (Direction.UP, Direction.UP, Direction.UP, State.DEMAND_TIGHTENING),
        (Direction.UP, Direction.UP, Direction.FLAT, State.TRAINING_SPIKE),
        # SPEC: price down, instances up (= scarcity down), tokens up
        (Direction.DOWN, Direction.DOWN, Direction.UP, State.SUPPLY_WAVE),
        (Direction.DOWN, Direction.DOWN, Direction.DOWN, State.DEMAND_CRACK),
        # SPEC: price down, instances down (= scarcity up), tokens up
        (Direction.DOWN, Direction.UP, Direction.UP, State.MARGIN_COMPRESSION),
    ])
    def test_spec_table(self, price, scarcity, tokens, expected):
        assert states.classify(_axes(price, scarcity, tokens)) is expected

    def test_combination_outside_the_table_is_no_pattern(self):
        # Price up, capacity abundant, tokens down is not one of the five
        # readings; inventing a sixth would be worse than saying nothing. But
        # every axis is readable, so it is "nothing to conclude", not "cannot see".
        assert states.classify(
            _axes(Direction.UP, Direction.DOWN, Direction.DOWN)) is State.NO_PATTERN

    def test_no_pattern_with_a_missing_axis_is_still_undetermined(self):
        axes = _axes(Direction.UP, Direction.DOWN, Direction.DOWN, usable=(True, True, False))
        assert states.classify(axes, min_axes=2) is State.UNDETERMINED

    def test_demand_crack_and_supply_wave_are_not_confused(self):
        """Both have falling prices; only the token axis separates them."""
        crack = states.classify(_axes(Direction.DOWN, Direction.DOWN, Direction.DOWN))
        wave = states.classify(_axes(Direction.DOWN, Direction.DOWN, Direction.UP))
        assert crack is State.DEMAND_CRACK and wave is State.SUPPLY_WAVE


class TestMissingAxes:
    def test_two_axes_is_never_enough(self):
        assert states.classify(
            _axes(Direction.DOWN, Direction.DOWN, Direction.DOWN,
                  usable=(True, True, False))) is State.UNDETERMINED

    def test_all_axes_unusable(self):
        assert states.classify(
            _axes(Direction.DOWN, Direction.DOWN, Direction.DOWN,
                  usable=(False, False, False))) is State.UNDETERMINED

    def test_min_axes_is_configurable_but_defaults_to_three(self):
        axes = _axes(Direction.DOWN, Direction.DOWN, Direction.DOWN, usable=(True, True, False))
        assert states.classify(axes, min_axes=2) is State.DEMAND_CRACK


def _put_signal(conn, day: date, key: str, value, direction: Direction,
                sufficient: bool = True, inputs: dict | None = None):
    db.upsert_signals(conn, [Signal(
        date=day, signal_key=key, value=value, tag=Tag.ESTIMATE,
        history_sufficient=sufficient, direction=direction, inputs=inputs or {},
    )])


def _make_day(conn, cfg, day: date, price_dir: Direction, scarcity_dir: Direction,
              token_dir: Direction, monkeypatch, sufficient=True):
    """Drive evaluate() with fixed axis directions."""
    _put_signal(conn, day, "availability_index.h100", 50.0, scarcity_dir, sufficient)
    _put_signal(conn, day, "token_volume_normalized", 1e12, token_dir, sufficient)
    monkeypatch.setattr(
        states, "_price_axis",
        lambda *_a, **_k: states.Axis("price", direction=price_dir, usable=sufficient,
                                      reason="" if sufficient else "INSUFFICIENT_HISTORY"),
    )
    return states.evaluate(conn, cfg, day)


class TestConfirmation:
    def test_state_is_not_confirmed_before_three_days(self, conn, cfg, as_of, monkeypatch):
        for offset in (2, 1):
            v = _make_day(conn, cfg, as_of - timedelta(days=offset),
                          Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
            assert v.candidate is State.DEMAND_CRACK
            assert v.confirmed is None, "two days must not confirm"

    def test_confirms_on_the_third_consecutive_day(self, conn, cfg, as_of, monkeypatch):
        for offset in (2, 1, 0):
            v = _make_day(conn, cfg, as_of - timedelta(days=offset),
                          Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
        assert v.confirmed is State.DEMAND_CRACK
        assert v.days_in_state == 3

    def test_a_flapping_state_never_confirms(self, conn, cfg, as_of, monkeypatch):
        """Alternating readings must not accumulate a streak."""
        sequence = [
            (Direction.DOWN, Direction.DOWN, Direction.DOWN),   # crack
            (Direction.DOWN, Direction.DOWN, Direction.UP),     # wave
            (Direction.DOWN, Direction.DOWN, Direction.DOWN),   # crack
        ]
        verdicts = []
        for offset, dirs in zip((2, 1, 0), sequence):
            verdicts.append(_make_day(conn, cfg, as_of - timedelta(days=offset),
                                      *dirs, monkeypatch))
        assert all(v.confirmed is None for v in verdicts)
        assert verdicts[-1].days_in_state == 1

    def test_streak_keeps_growing_past_confirmation(self, conn, cfg, as_of, monkeypatch):
        for offset in (3, 2, 1, 0):
            v = _make_day(conn, cfg, as_of - timedelta(days=offset),
                          Direction.UP, Direction.UP, Direction.UP, monkeypatch)
        assert v.confirmed is State.DEMAND_TIGHTENING
        assert v.days_in_state == 4


class TestUndetermined:
    def test_insufficient_history_yields_undetermined(self, conn, cfg, as_of, monkeypatch):
        v = _make_day(conn, cfg, as_of, Direction.DOWN, Direction.DOWN, Direction.DOWN,
                      monkeypatch, sufficient=False)
        assert v.candidate is State.UNDETERMINED
        assert v.confidence == 0.0

    def test_undetermined_never_confirms_even_when_persistent(self, conn, cfg, as_of, monkeypatch):
        for offset in (3, 2, 1, 0):
            v = _make_day(conn, cfg, as_of - timedelta(days=offset),
                          Direction.DOWN, Direction.DOWN, Direction.DOWN,
                          monkeypatch, sufficient=False)
        assert v.candidate is State.UNDETERMINED
        assert v.confirmed is None, "a persistent unknown is still unknown"

    def test_mix_shift_disables_the_token_axis(self, conn, cfg, as_of, monkeypatch):
        """A volume move driven by one model is not a demand move."""
        _put_signal(conn, as_of, "availability_index.h100", 50.0, Direction.DOWN)
        _put_signal(conn, as_of, "token_volume_normalized", 1e12, Direction.DOWN,
                    inputs={"mix_shift": True, "leader": "someone/new-model",
                            "share_of_change": 0.8})
        monkeypatch.setattr(states, "_price_axis",
                            lambda *_a, **_k: states.Axis("price", direction=Direction.DOWN,
                                                          usable=True))
        axes = states.read_axes(conn, cfg, as_of)
        assert axes["tokens"].usable is False
        assert states.classify(axes) is State.UNDETERMINED


class TestTransitions:
    def test_transition_is_logged_with_its_axes(self, conn, cfg, as_of, monkeypatch):
        for offset in (2, 1, 0):
            _make_day(conn, cfg, as_of - timedelta(days=offset),
                      Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
        rows = conn.execute("SELECT * FROM state_transitions").fetchall()
        assert len(rows) == 1
        assert rows[0]["to_state"] == "DEMAND_CRACK"
        axes = json.loads(rows[0]["axes"])
        # The values behind the call must be auditable after the fact.
        assert set(axes) == {"price", "availability", "tokens"}

    def test_no_duplicate_transition_on_rerun(self, conn, cfg, as_of, monkeypatch):
        for offset in (2, 1, 0):
            _make_day(conn, cfg, as_of - timedelta(days=offset),
                      Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
        _make_day(conn, cfg, as_of, Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
        assert conn.execute("SELECT COUNT(*) c FROM state_transitions").fetchone()["c"] == 1

    def test_moving_between_confirmed_states_logs_both(self, conn, cfg, as_of, monkeypatch):
        for offset in (5, 4, 3):
            _make_day(conn, cfg, as_of - timedelta(days=offset),
                      Direction.DOWN, Direction.DOWN, Direction.DOWN, monkeypatch)
        for offset in (2, 1, 0):
            _make_day(conn, cfg, as_of - timedelta(days=offset),
                      Direction.UP, Direction.UP, Direction.UP, monkeypatch)
        rows = conn.execute("SELECT * FROM state_transitions ORDER BY date").fetchall()
        assert [r["to_state"] for r in rows] == ["DEMAND_CRACK", "DEMAND_TIGHTENING"]
        assert rows[1]["from_state"] == "DEMAND_CRACK"


class TestIdempotency:
    def test_reevaluating_the_same_day_is_stable(self, conn, cfg, as_of, monkeypatch):
        first = _make_day(conn, cfg, as_of, Direction.UP, Direction.UP, Direction.UP, monkeypatch)
        second = _make_day(conn, cfg, as_of, Direction.UP, Direction.UP, Direction.UP, monkeypatch)
        assert first.candidate is second.candidate
        assert first.days_in_state == second.days_in_state
        assert conn.execute("SELECT COUNT(*) c FROM state_daily").fetchone()["c"] == 1


class TestReadings:
    def test_every_state_has_a_plain_language_reading(self):
        for state in State:
            assert state in states.READINGS
            assert len(states.READINGS[state]) > 40
