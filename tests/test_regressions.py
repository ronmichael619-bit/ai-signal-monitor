"""Regression tests, one class per failure seen in production data.

Each reproduces the shape of the real incident (dates and magnitudes from the
2026-10-18 review of data/monitor.db) and pins the fix.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from conftest import daily_points, seed_daily
from monitor import collect, db, quality, signals, states
from monitor.models import Direction, Signal, State, Tag


def _neo_cfg(cfg):
    cfg = json.loads(json.dumps(cfg))
    cfg["gpu"]["providers"] = {p: {"tier": "neocloud"} for p in
                               ("vast", "together", "nebius", "crusoe", "runpod")}
    cfg["gpu"]["providers"]["aws"] = {"tier": "hyperscaler"}
    return cfg


class TestPriceAxisIgnoresPanelChanges:
    """2026-09-23: Nebius stopped parsing and the H100 median fell 11%."""

    def _seed(self, conn, as_of, drop_nebius_after: int | None):
        start = as_of - timedelta(days=69)
        for provider, price in (("together", 3.99), ("nebius", 3.85), ("crusoe", 3.90),
                                ("runpod", 2.79)):
            pts = daily_points(as_of, 70, price, 0.0)
            if provider == "nebius" and drop_nebius_after is not None:
                pts = pts[:drop_nebius_after]
            seed_daily(conn, f"price.h100.{provider}.ondemand", pts)
        seed_daily(conn, "price.h100.aws.ondemand", daily_points(as_of, 70, 6.88, 0.0))
        return start

    def test_a_provider_dropping_out_does_not_move_the_index(self, conn, cfg, as_of):
        cfg = _neo_cfg(cfg)
        self._seed(conn, as_of, drop_nebius_after=40)
        levels = {round(v, 9) for _d, v in signals.price_index_series(conn, cfg, "h100")}
        assert len(levels) == 1, "no price changed, so the index must not either"

    def test_a_real_repricing_moves_it(self, conn, cfg, as_of):
        cfg = _neo_cfg(cfg)
        self._seed(conn, as_of, drop_nebius_after=None)
        # A second reading for the same day, from a separate source row, so the
        # unique (source, key, ts) constraint does not swallow it.
        seed_daily(conn, "price.h100.crusoe.ondemand", [(as_of, 5.10)], source="reprice")
        points = signals.price_index_series(conn, cfg, "h100")
        assert points[-1][1] > points[-2][1]

    def test_hyperscalers_are_not_in_the_neocloud_index(self, conn, cfg, as_of):
        cfg = _neo_cfg(cfg)
        self._seed(conn, as_of, drop_nebius_after=None)
        seed_daily(conn, "price.h100.aws.ondemand", [(as_of, 13.76)], source="reprice")
        assert db.daily_series(conn, "price.h100.aws.ondemand")[-1][1] > 6.88
        points = signals.price_index_series(conn, cfg, "h100")
        assert points[-1][1] == pytest.approx(points[-2][1])

    def test_the_state_machine_reads_the_index(self, conn, cfg, as_of):
        cfg = _neo_cfg(cfg)
        self._seed(conn, as_of, drop_nebius_after=40)
        axis = states._price_axis(conn, cfg, as_of, "h100")
        assert axis.direction is Direction.FLAT
        assert axis.detail["basis"].startswith("chained")


class TestMixShiftIsNotPermanent:
    """56 of 64 days were flagged: the leader was divided by a near-zero net."""

    def _two_models(self, conn, as_of, a_step, b_step, days=70):
        seed_daily(conn, "tokens.volume.a/one:standard.completion",
                   daily_points(as_of, days, 1e12, a_step))
        seed_daily(conn, "tokens.volume.b/two:standard.completion",
                   daily_points(as_of, days, 1e12, b_step))

    def test_offsetting_churn_on_a_flat_day_is_not_a_mix_shift(self, conn, cfg, as_of):
        # One model up, another down by almost the same: net ~0, gross large.
        self._two_models(conn, as_of, a_step=1e10, b_step=-0.9e10)
        result = signals.token_volume_normalized(conn, cfg, as_of)[0]
        assert 0 <= result.inputs["share_of_change"] <= 1
        assert result.inputs["share_basis"] == "gross"

    def test_one_model_carrying_the_move_is_still_flagged(self, conn, cfg, as_of):
        flat = daily_points(as_of - timedelta(days=7), 63, 1e12, 0.0)
        seed_daily(conn, "tokens.volume.a/one:standard.completion",
                   flat + [((as_of - timedelta(days=6 - i)).isoformat(), 1e12) for i in range(7)])
        seed_daily(conn, "tokens.volume.b/two:standard.completion",
                   [(d, 1e10) for d, _v in flat]
                   + [((as_of - timedelta(days=6 - i)).isoformat(), 1e10 + 5e10 * (i + 1))
                      for i in range(7)])
        result = signals.token_volume_normalized(conn, cfg, as_of)[0]
        assert result.inputs["leader"] == "b/two:standard"
        assert result.inputs["mix_shift"] is True
        assert result.inputs["direction_without_leader"] != result.inputs["direction_with_leader"]


class TestTokenOutlierQuarantine:
    """2026-08-31 read 9.6T between 2.6T and 2.8T."""

    def test_a_one_day_spike_is_quarantined(self, conn, cfg, as_of):
        points = daily_points(as_of, 20, 2.6e12, 1e10)
        spike_day = (as_of - timedelta(days=5)).isoformat()
        points = [(d, 9.6e12 if d == spike_day else v) for d, v in points]
        seed_daily(conn, "tokens.volume.a/b:standard.completion", points)
        panel = signals.token_panel(conn, cfg, until=as_of)
        assert spike_day in panel["quarantined"]
        assert spike_day not in dict(panel["points"])
        assert len(panel["points"]) == 19

    def test_a_jump_that_holds_is_a_level_shift_not_a_spike(self, conn, cfg, as_of):
        points = daily_points(as_of, 20, 2.6e12, 0.0)
        shift = (as_of - timedelta(days=5)).isoformat()
        points = [(d, v * 2 if d >= shift else v) for d, v in points]
        seed_daily(conn, "tokens.volume.a/b:standard.completion", points)
        panel = signals.token_panel(conn, cfg, until=as_of)
        assert shift not in panel["quarantined"]
        assert panel["points"][-1][1] == pytest.approx(5.2e12)

    def test_steady_growth_is_not_quarantined(self, conn, cfg, as_of):
        seed_daily(conn, "tokens.volume.a/b:standard.completion",
                   daily_points(as_of, 70, 1.8e12, 3.5e10))
        assert signals.token_panel(conn, cfg, until=as_of)["quarantined"] == {}


class TestDormantComponentsLeaveTheIndex:
    """Azure and CoreWeave spot never moved and pinned 40% of the weight at 50."""

    def test_a_flat_spot_ratio_is_excluded(self, conn, cfg, as_of):
        seed_daily(conn, "availability.h100.vast.listings", daily_points(as_of, 70, 30.0, 0.5))
        seed_daily(conn, "price.h100.azure.spot", daily_points(as_of, 70, 2.15, 0.0))
        seed_daily(conn, "price.h100.azure.ondemand", daily_points(as_of, 70, 11.61, 0.0))
        result = [s for s in signals.availability_index(conn, cfg, as_of)
                  if s.signal_key == "availability_index.h100"][0]
        assert "spot_ratio_azure" not in result.inputs["components"]
        assert result.inputs["dormant"] == ["spot_ratio_azure"]
        # With only the count left, the index is the count's own reading.
        assert result.value == pytest.approx(
            result.inputs["components"]["listings_vast"]["scarcity_percentile"])


class TestNoFutureLeaks:
    """--rebuild recomputes past days; none may see the days after it."""

    def test_signals_for_a_past_day_ignore_later_data(self, conn, cfg, as_of):
        past = as_of - timedelta(days=10)
        seed_daily(conn, "price.h100.together.ondemand", daily_points(as_of, 30, 3.99, 0.0))
        seed_daily(conn, "price.h100.together.commit_91_180d",
                   daily_points(past, 20, 3.19, 0.0) + [(as_of, 1.0)])
        result = [s for s in signals.spread_spot_vs_reserved(conn, cfg, past)
                  if s.signal_key == "spread_spot_vs_reserved.h100"][0]
        assert result.value == pytest.approx(3.99 / 3.19)
        assert result.inputs["n_history"] == 20

    def test_axes_read_the_signal_of_their_own_day(self, conn, cfg, as_of, monkeypatch):
        yesterday = as_of - timedelta(days=1)
        for day, direction in ((yesterday, Direction.DOWN), (as_of, Direction.UP)):
            db.upsert_signals(conn, [Signal(date=day, signal_key="availability_index.h100",
                                            value=50.0, tag=Tag.PROXY, history_sufficient=True,
                                            direction=direction)])
        monkeypatch.setattr(states, "_price_axis", lambda *a, **k: states.Axis("price"))
        assert states.read_axes(conn, cfg, yesterday)["availability"].direction is Direction.DOWN


class TestStates:
    def _day(self, conn, cfg, day, monkeypatch, dirs=(Direction.DOWN,) * 3):
        for key, d in (("availability_index.h100", dirs[1]), ("token_volume_normalized", dirs[2])):
            db.upsert_signals(conn, [Signal(date=day, signal_key=key, value=1.0, tag=Tag.ESTIMATE,
                                            history_sufficient=True, direction=d)])
        monkeypatch.setattr(states, "_price_axis", lambda *a, **k: states.Axis(
            "price", direction=dirs[0], usable=True))
        return states.evaluate(conn, cfg, day)

    def test_one_missed_day_does_not_reset_the_streak(self, conn, cfg, as_of, monkeypatch):
        for offset in (3, 2, 0):  # day -1 missing: machine was off
            v = self._day(conn, cfg, as_of - timedelta(days=offset), monkeypatch)
        assert v.days_in_state == 3
        assert v.confirmed is State.DEMAND_CRACK

    def test_a_longer_hole_still_resets_it(self, conn, cfg, as_of, monkeypatch):
        for offset in (4, 3, 0):  # days -2 and -1 missing
            v = self._day(conn, cfg, as_of - timedelta(days=offset), monkeypatch)
        assert v.days_in_state == 1

    def test_no_pattern_never_confirms(self, conn, cfg, as_of, monkeypatch):
        dirs = (Direction.UP, Direction.DOWN, Direction.DOWN)
        for offset in (3, 2, 1, 0):
            v = self._day(conn, cfg, as_of - timedelta(days=offset), monkeypatch, dirs)
        assert v.candidate is State.NO_PATTERN
        assert v.confirmed is None and v.confidence == 0.0


class TestQualityLayer:
    """Nebius was silent for four weeks under 'partial, 1 of 57 failed'."""

    def _cfg(self, cfg):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"nebius": {"tier": "neocloud"}, "vast": {"tier": "neocloud"}}
        return cfg

    def test_a_silent_provider_is_an_error(self, conn, cfg, as_of):
        cfg = self._cfg(cfg)
        seed_daily(conn, "price.h100.nebius.ondemand",
                   daily_points(as_of - timedelta(days=26), 20, 3.85, 0.0), source="nebius")
        seed_daily(conn, "price.h100.vast.ondemand", daily_points(as_of, 20, 2.4, 0.01),
                   source="vast")
        issues = quality.run_checks(conn, cfg, as_of)
        silent = [i for i in issues if i["check"] == "provider_silent"]
        assert [i["subject"] for i in silent] == ["nebius"]
        assert silent[0]["severity"] == "error" and silent[0]["detail"]["days"] == 26

    def test_a_layout_change_is_an_error_even_when_prices_parse(self, conn, cfg, as_of):
        from monitor.collectors.gpu_prices import layout_obs

        cfg = self._cfg(cfg)
        db.insert_observations(conn, [
            layout_obs("nebius", as_of - timedelta(days=1), "Preemptible, GPU-hour | On-demand"),
            layout_obs("nebius", as_of, "GPU-hour || Spot price, GPU-hour"),
        ])
        seed_daily(conn, "price.h100.nebius.ondemand", [(as_of, 4.5)], source="nebius")
        issues = quality.run_checks(conn, cfg, as_of)
        assert any(i["check"] == "layout_changed" and i["subject"] == "nebius" for i in issues)

    def test_spot_above_on_demand_is_an_error(self, conn, cfg, as_of):
        seed_daily(conn, "price.h100.coreweave.ondemand", [(as_of, 6.16)], source="coreweave")
        seed_daily(conn, "price.h100.coreweave.spot", [(as_of, 9.0)], source="coreweave")
        issues = quality.run_checks(conn, cfg, as_of)
        assert any(i["check"] == "cheap_leg_above_ondemand" for i in issues)

    def test_issues_are_stored_and_described_in_hebrew(self, conn, cfg, as_of):
        cfg = self._cfg(cfg)
        quality.evaluate(conn, cfg, as_of)
        rows = db.quality_issues_on(conn, as_of)
        assert rows and all(quality.describe(r) for r in rows)


class TestStalePricesAreShownAsStale:
    def test_an_old_price_is_marked_not_printed_as_current(self, conn, cfg, as_of):
        from monitor import dashboard

        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"nebius": {"tier": "neocloud"}}
        seed_daily(conn, "price.h100.nebius.ondemand",
                   [(as_of - timedelta(days=26), 3.85)], source="nebius")
        html = dashboard.render_prices(conn, cfg, as_of)
        assert 'class="n stale"' in html and "ישן מאז" in html


class TestIncrementalNormalisation:
    def test_incremental_equals_full(self, conn, as_of):
        seed_daily(conn, "price.h100.vast.ondemand", daily_points(as_of, 10, 2.0, 0.1))
        seed_daily(conn, "price.h100.vast.ondemand", [(as_of, 9.0)])  # same day, second read
        incremental = db.daily_series(conn, "price.h100.vast.ondemand")
        collect.normalize_daily(conn, as_of, full=True)
        assert db.daily_series(conn, "price.h100.vast.ondemand") == incremental

    def test_full_pass_drops_rows_with_no_raw_behind_them(self, conn, as_of):
        seed_daily(conn, "price.h100.together.ondemand", [(as_of, 1.99)])
        conn.execute("UPDATE raw_observations SET metric_key = 'price.h100.together.preemptible'")
        collect.normalize_daily(conn, as_of, full=True)
        assert db.daily_series(conn, "price.h100.together.ondemand") == []
        assert db.daily_series(conn, "price.h100.together.preemptible") == [(as_of.isoformat(), 1.99)]
