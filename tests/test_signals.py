"""Signal derivation tests.

Collectors rot as pages change; these pin the arithmetic and, more importantly,
the honesty rules — that a short series never claims sufficiency, that a stale
reading is not presented as current, and that a gap stays a gap.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from monitor import signals
from monitor.models import Direction, Tag
from conftest import daily_points, seed_daily


def _one(results, key):
    return next((s for s in results if s.signal_key == key), None)


class TestPercentileAndZScore:
    def test_percentile_places_a_value_in_its_own_past(self):
        history = [1.0, 2.0, 3.0, 4.0]
        assert signals.percentile_of(3.5, history) == pytest.approx(75.0)

    def test_percentile_needs_at_least_two_points(self):
        assert signals.percentile_of(1.0, [1.0]) is None

    def test_zscore_on_a_flat_series_is_none(self):
        assert signals.zscore_of(1.0, [1.0, 1.0, 1.0]) is None

    def test_zscore_detects_an_outlier(self):
        z = signals.zscore_of(10.0, [1.0, 1.1, 0.9, 1.0, 1.05])
        assert z is not None and z > 5


class TestStaleness:
    def test_a_stale_reading_is_not_returned_as_current(self, as_of):
        points = [((as_of - timedelta(days=20)).isoformat(), 5.0)]
        assert signals.latest(points, as_of, staleness_days=4) is None

    def test_a_recent_reading_is_returned(self, as_of):
        points = [((as_of - timedelta(days=2)).isoformat(), 5.0)]
        assert signals.latest(points, as_of, staleness_days=4) == \
            ((as_of - timedelta(days=2)).isoformat(), 5.0)

    def test_future_readings_are_ignored(self, as_of):
        points = [((as_of + timedelta(days=3)).isoformat(), 9.0)]
        assert signals.latest(points, as_of, staleness_days=4) is None


class TestDirection:
    def test_short_history_is_marked_provisional(self, as_of, cfg):
        points = daily_points(as_of, 10, 100.0, 2.0)
        direction, detail = signals.direction_from(points, as_of, cfg)
        assert direction is Direction.UP
        assert detail["provisional"] is True, "a 10-day series is not signal-grade"

    def test_long_history_uses_the_zscore_and_is_not_provisional(self, as_of, cfg):
        points = daily_points(as_of, 120, 100.0, 1.0)
        _direction, detail = signals.direction_from(points, as_of, cfg)
        assert "provisional" not in detail

    def test_no_older_reading_yields_unknown(self, as_of, cfg):
        points = [(as_of.isoformat(), 1.0)]
        direction, _ = signals.direction_from(points, as_of, cfg)
        assert direction is Direction.UNKNOWN


class TestCommitmentSpread:
    def test_ratio_of_ondemand_to_committed(self, conn, cfg, as_of):
        seed_daily(conn, "price.h100.together.ondemand", [(as_of, 3.99)])
        seed_daily(conn, "price.h100.together.commit_91_180d", [(as_of, 3.19)])
        result = _one(signals.spread_spot_vs_reserved(conn, cfg, as_of),
                      "spread_spot_vs_reserved.h100")
        assert result.value == pytest.approx(3.99 / 3.19)

    def test_gap_when_the_committed_leg_is_missing(self, conn, cfg, as_of):
        seed_daily(conn, "price.h100.together.ondemand", [(as_of, 3.99)])
        result = _one(signals.spread_spot_vs_reserved(conn, cfg, as_of),
                      "spread_spot_vs_reserved.h100")
        assert result.value is None
        assert result.history_sufficient is False

    def test_one_day_of_data_is_never_sufficient(self, conn, cfg, as_of):
        seed_daily(conn, "price.h100.together.ondemand", [(as_of, 3.99)])
        seed_daily(conn, "price.h100.together.commit_91_180d", [(as_of, 3.19)])
        result = _one(signals.spread_spot_vs_reserved(conn, cfg, as_of),
                      "spread_spot_vs_reserved.h100")
        assert result.value is not None
        assert result.history_sufficient is False
        assert result.confidence < 0.5


class TestGenerationalSpread:
    def test_median_of_per_provider_ratios(self, conn, cfg, as_of):
        seed_daily(conn, "price.b200.vast.ondemand", [(as_of, 6.0)])
        seed_daily(conn, "price.b200.azure.ondemand", [(as_of, 10.0)])
        seed_daily(conn, "price.h100.vast.ondemand", [(as_of, 2.0)])
        seed_daily(conn, "price.h100.azure.ondemand", [(as_of, 6.0)])
        result = _one(signals.spread_newgen_vs_oldgen(conn, cfg, as_of),
                      "spread_newgen_vs_oldgen.b200_over_h100")
        # like for like: vast 6/2 = 3.0, azure 10/6 = 1.667, median 2.333
        assert result.value == pytest.approx((3.0 + 10 / 6) / 2)
        assert result.inputs["providers_matched"] == 2

    def test_a_provider_quoting_only_the_new_chip_does_not_move_it(self, conn, cfg, as_of):
        """Crusoe listed B200 alone on 2026-10-16; a ratio of medians moved."""
        seed_daily(conn, "price.b200.vast.ondemand", [(as_of, 8.0)])
        seed_daily(conn, "price.h100.vast.ondemand", [(as_of, 4.0)])
        before = _one(signals.spread_newgen_vs_oldgen(conn, cfg, as_of),
                      "spread_newgen_vs_oldgen.b200_over_h100").value
        seed_daily(conn, "price.b200.crusoe.ondemand", [(as_of, 20.0)])
        after = _one(signals.spread_newgen_vs_oldgen(conn, cfg, as_of),
                     "spread_newgen_vs_oldgen.b200_over_h100").value
        assert before == after == pytest.approx(2.0)

    def test_no_single_provider_dominates(self, conn, cfg, as_of):
        """Four cheap quotes from one provider must not outvote the median."""
        for provider in ("vast", "together", "azure"):
            seed_daily(conn, f"price.b200.{provider}.ondemand", [(as_of, 8.0)])
        seed_daily(conn, "price.b200.crusoe.ondemand", [(as_of, 1.0)])
        seed_daily(conn, "price.h100.vast.ondemand", [(as_of, 4.0)])
        result = _one(signals.spread_newgen_vs_oldgen(conn, cfg, as_of),
                      "spread_newgen_vs_oldgen.b200_over_h100")
        assert result.value == pytest.approx(2.0)  # median 8.0 / 4.0


class TestAvailabilityIndex:
    def _seed_history(self, conn, as_of, listings_step: float):
        seed_daily(conn, "availability.h100.vast.listings",
                   daily_points(as_of, 70, 100.0, listings_step))

    def test_more_listings_reads_as_less_scarcity(self, conn, cfg, as_of):
        self._seed_history(conn, as_of, listings_step=2.0)  # supply growing
        result = _one(signals.availability_index(conn, cfg, as_of), "availability_index.h100")
        assert result.value is not None
        # Today is the highest listing count in its own history, so scarcity is low.
        assert result.value < 20

    def test_scarcity_axis_inverts_the_listing_direction(self, conn, cfg, as_of):
        """A surge in idle listings must read as scarcity FALLING.

        The move has to be unusual against the series' own history, not merely
        upward: a constant-slope ramp is correctly read as flat, because a
        steady trend contains no news.
        """
        flat = daily_points(as_of - timedelta(days=7), 63, 100.0, 0.0)
        surge = [((as_of - timedelta(days=6 - i)).isoformat(), 100.0 + 15 * (i + 1))
                 for i in range(7)]
        seed_daily(conn, "availability.h100.vast.listings", flat + surge)
        result = _one(signals.availability_index(conn, cfg, as_of), "availability_index.h100")
        assert result.direction is Direction.DOWN

    def test_a_steady_trend_is_not_treated_as_news(self, conn, cfg, as_of):
        self._seed_history(conn, as_of, listings_step=2.0)
        result = _one(signals.availability_index(conn, cfg, as_of), "availability_index.h100")
        assert result.direction is Direction.FLAT

    def test_spot_ratio_contributes(self, conn, cfg, as_of):
        self._seed_history(conn, as_of, listings_step=1.0)
        seed_daily(conn, "price.h100.azure.spot", daily_points(as_of, 70, 2.0, 0.01))
        seed_daily(conn, "price.h100.azure.ondemand", daily_points(as_of, 70, 10.0, 0.0))
        result = _one(signals.availability_index(conn, cfg, as_of), "availability_index.h100")
        assert "spot_ratio_azure" in result.inputs["components"]

    def test_no_inputs_is_a_gap(self, conn, cfg, as_of):
        result = _one(signals.availability_index(conn, cfg, as_of), "availability_index.h100")
        assert result.value is None
        assert result.history_sufficient is False


class TestTokenVolume:
    def test_sums_across_models(self, conn, cfg, as_of):
        seed_daily(conn, "tokens.volume.a/b:standard.completion", [(as_of, 600.0)])
        seed_daily(conn, "tokens.volume.c/d:standard.completion", [(as_of, 400.0)])
        result = _one(signals.token_volume_normalized(conn, cfg, as_of),
                      "token_volume_normalized")
        assert result.value == pytest.approx(1000.0)

    def test_mix_shift_flagged_when_one_model_drives_the_change(self, conn, cfg, as_of):
        """A launch that adds volume is not the market buying more inference."""
        yesterday = as_of - timedelta(days=1)
        seed_daily(conn, "tokens.volume.steady/model:standard.completion",
                   [(yesterday, 1000.0), (as_of, 1010.0)])
        seed_daily(conn, "tokens.volume.brand/new:standard.completion", [(as_of, 900.0)])
        result = _one(signals.token_volume_normalized(conn, cfg, as_of),
                      "token_volume_normalized")
        assert result.inputs["mix_shift"] is True
        assert result.inputs["leader"] == "brand/new:standard"
        assert result.inputs["new_model"] is True

    def test_broad_growth_is_not_flagged(self, conn, cfg, as_of):
        yesterday = as_of - timedelta(days=1)
        for name in ("a/one", "b/two", "c/three"):
            seed_daily(conn, f"tokens.volume.{name}:standard.completion",
                       [(yesterday, 1000.0), (as_of, 1100.0)])
        result = _one(signals.token_volume_normalized(conn, cfg, as_of),
                      "token_volume_normalized")
        assert result.inputs["mix_shift"] is False

    def test_no_volume_is_a_gap(self, conn, cfg, as_of):
        result = _one(signals.token_volume_normalized(conn, cfg, as_of),
                      "token_volume_normalized")
        assert result.value is None


class TestImpliedRevenue:
    def test_volume_times_price(self, conn, cfg, as_of):
        seed_daily(conn, "tokens.volume.vendor/model:standard.completion", [(as_of, 2_000_000.0)])
        seed_daily(conn, "tokens.price.vendor/model.output", [(as_of, 5.0)])
        result = _one(signals.implied_token_revenue(conn, cfg, as_of), "implied_token_revenue")
        assert result.value == pytest.approx(10.0)  # 2M tokens at $5/M

    def test_price_from_a_nearby_day_is_used_and_recorded(self, conn, cfg, as_of):
        """Volume closes a day behind the price snapshot; an exact join finds nothing."""
        yesterday = as_of - timedelta(days=1)
        seed_daily(conn, "tokens.volume.vendor/model:standard.completion",
                   [(yesterday, 1_000_000.0)])
        seed_daily(conn, "tokens.price.vendor/model.output", [(as_of, 4.0)])
        result = _one(signals.implied_token_revenue(conn, cfg, as_of), "implied_token_revenue")
        assert result.value == pytest.approx(4.0)
        assert result.inputs["price_dates_used"] == [as_of.isoformat()]

    def test_dated_permaslug_matches_a_plain_price_id(self, conn, cfg, as_of):
        seed_daily(conn, "tokens.volume.vendor/model-20260805:standard.completion",
                   [(as_of, 1_000_000.0)])
        seed_daily(conn, "tokens.price.vendor/model.output", [(as_of, 3.0)])
        result = _one(signals.implied_token_revenue(conn, cfg, as_of), "implied_token_revenue")
        assert result.value == pytest.approx(3.0)


class TestResidualGap:
    def test_absent_manual_data_is_a_gap_not_a_guess(self, conn, cfg, as_of):
        result = _one(signals.residual_gap(conn, cfg, as_of), "residual_gap")
        assert result.value is None
        assert result.tag is Tag.MANUAL

    def test_manual_entries_are_never_marked_history_sufficient(self, conn, cfg, as_of):
        result = _one(signals.residual_gap(conn, cfg, as_of), "residual_gap")
        assert result.history_sufficient is False


class TestBasketRelative:
    def test_basket_median_minus_nvda(self, conn, cfg, as_of):
        # Basket flat, NVDA up 10% over the window.
        for ticker in ("vrt", "etn"):
            seed_daily(conn, f"market.{ticker}.close", daily_points(as_of, 40, 100.0, 0.0))
        seed_daily(conn, "market.nvda.close", daily_points(as_of, 40, 100.0, 1.0))
        result = _one(signals.basket_relative(conn, cfg, as_of), "basket_relative")
        assert result.value is not None and result.value < 0
        assert result.direction is Direction.DOWN

    def test_gap_when_the_window_is_too_short(self, conn, cfg, as_of):
        for ticker in ("vrt", "etn", "nvda"):
            seed_daily(conn, f"market.{ticker}.close", daily_points(as_of, 5, 100.0, 1.0))
        result = _one(signals.basket_relative(conn, cfg, as_of), "basket_relative")
        assert result.value is None


class TestComputeAll:
    def test_runs_on_an_empty_database(self, conn, cfg, as_of):
        assert signals.compute_all(conn, cfg, as_of) > 0

    def test_recomputation_does_not_duplicate(self, conn, cfg, as_of):
        signals.compute_all(conn, cfg, as_of)
        first = conn.execute("SELECT COUNT(*) c FROM signals_daily").fetchone()["c"]
        signals.compute_all(conn, cfg, as_of)
        second = conn.execute("SELECT COUNT(*) c FROM signals_daily").fetchone()["c"]
        assert first == second

    def test_a_failing_block_does_not_stop_the_others(self, conn, cfg, as_of, monkeypatch):
        def explode(*_a, **_k):
            raise RuntimeError("simulated block failure")

        monkeypatch.setattr(signals, "BLOCKS",
                            [("broken", explode),
                             ("tokens", signals.token_volume_normalized)])
        assert signals.compute_all(conn, cfg, as_of) > 0
