"""Alerting tests.

The brief digest is the thing actually read every morning, so what it must NOT
contain matters as much as what it does: no signal dump, no noise below the
movement floor, and never a verdict the data does not support.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from monitor import alerts, db
from monitor.models import Direction, Signal, State, Tag

AXES = {
    "price": {"direction": "down", "usable": True, "value": 3.41},
    "availability": {"direction": "down", "usable": True, "value": 22.0},
    "tokens": {"direction": "down", "usable": True, "value": 1.6e12},
}


def _signal(conn, day, key, value, direction=Direction.DOWN, sufficient=True):
    db.upsert_signals(conn, [Signal(
        date=day, signal_key=key, value=value, tag=Tag.ESTIMATE,
        history_sufficient=sufficient, direction=direction,
    )])


def _price_history(conn, days: int, as_of: date):
    """Enough daily price rows that the warm-up counter is satisfied."""
    from monitor.models import DailyMetric

    db.upsert_daily_metrics(conn, [
        DailyMetric(date=as_of - timedelta(days=i), metric_key="price.h100.vast.ondemand",
                    value=3.0, tag=Tag.FACT, n_inputs=1)
        for i in range(days)
    ])


class TestPictureDigest:
    """The daily mail: demand, supply, usage, efficiency — and nothing else."""

    def _seed_all_four(self, conn, as_of, *, price_step, listings_step,
                       volume_step, token_price_step, days=70):
        from conftest import daily_points, seed_daily

        seed_daily(conn, "price.h100.vast.ondemand",
                   daily_points(as_of, days, 3.0, price_step))
        seed_daily(conn, "availability.h100.vast.listings",
                   daily_points(as_of, days, 50.0, listings_step))
        seed_daily(conn, "tokens.volume.a/b:standard.completion",
                   daily_points(as_of, days, 1e12, volume_step))
        seed_daily(conn, "tokens.price.a/b.output",
                   daily_points(as_of, days, 8.0, token_price_step))

    def test_shows_exactly_the_four_dimensions(self, conn, cfg, as_of):
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        for label in ("ביקוש", "היצע", "שימוש", "יעילות"):
            assert label in body
        # No internal signal keys leak into the mail.
        assert "spread_spot_vs_reserved" not in body
        assert "availability_index" not in body

    def test_stays_short(self, conn, cfg, as_of):
        self._seed_all_four(conn, as_of, price_step=0.01, listings_step=1.0,
                            volume_step=1e10, token_price_step=-0.01)
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        assert len(body.splitlines()) <= 22

    def test_missing_data_says_so_rather_than_guessing(self, conn, cfg, as_of):
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        assert "אין נתון" in body
        assert "המספרים נאספים" in body

    def test_efficiency_is_inverted(self, conn, cfg, as_of):
        """A falling price per token means efficiency IMPROVING, not falling."""
        from conftest import daily_points

        flat = daily_points(as_of - timedelta(days=7), 63, 8.0, 0.0)
        drop = [((as_of - timedelta(days=6 - i)).isoformat(), 8.0 - 0.5 * (i + 1))
                for i in range(7)]
        # Efficiency reads the volume-weighted price, not a median of list prices.
        for day, value in flat + drop:
            _signal(conn, date.fromisoformat(day), "token_price_weighted", value)
        rows = alerts._picture_rows(conn, cfg, as_of)
        efficiency = next(r for r in rows if r["label"] == "יעילות")
        assert efficiency["direction"] == "up"
        assert efficiency["word"] == "משתפרת"

    def test_supply_up_demand_down_usage_down_is_the_warning(self, conn, cfg):
        rows = [{"label": "ביקוש", "direction": "down"},
                {"label": "היצע", "direction": "up"},
                {"label": "שימוש", "direction": "down"},
                {"label": "יעילות", "direction": "up"}]
        assert "בחינה של התיק" in alerts._picture_meaning(rows)

    def test_supply_up_but_usage_up_is_not_a_warning(self, conn, cfg):
        rows = [{"label": "ביקוש", "direction": "down"},
                {"label": "היצע", "direction": "up"},
                {"label": "שימוש", "direction": "up"},
                {"label": "יעילות", "direction": "flat"}]
        meaning = alerts._picture_meaning(rows)
        assert "קיבולת חדשה נוחתת" in meaning
        assert "בחינה של התיק" not in meaning

    def test_unknown_direction_blocks_any_conclusion(self, conn, cfg):
        rows = [{"label": "ביקוש", "direction": "unknown"},
                {"label": "היצע", "direction": "up"},
                {"label": "שימוש", "direction": "down"},
                {"label": "יעילות", "direction": "up"}]
        assert "אין מספיק היסטוריה" in alerts._picture_meaning(rows)

    def test_subject_carries_the_four_arrows(self, conn, cfg, as_of):
        subject, _body = alerts.build_picture_digest(conn, cfg, as_of)
        assert subject.count("ביקוש") == 1 and "היצע" in subject


def _gap(health):
    """(days, last) from a health dict, so the older assertions still read well."""
    return (health["days"] if health["status"] in ("stale", "gap") else 0, health["last"])


class TestStaleness:
    """A monitor that stopped running must not look like one reporting calm.

    This is not hypothetical: a run hung when the machine slept mid-flight, the
    scheduler's IgnoreNew policy refused every following day, and the picture
    sat unchanged for three days while still appearing current.
    """

    def _seed_prices(self, conn, days_ago: int, as_of):
        from conftest import seed_daily

        day = as_of - timedelta(days=days_ago)
        seed_daily(conn, "price.h100.vast.ondemand", [(day, 3.0)])

    def test_consecutive_days_report_no_gap(self, conn, cfg, as_of):
        self._seed_prices(conn, 1, as_of)
        self._seed_prices(conn, 0, as_of)
        gap, _last = _gap(alerts.collection_health(conn, as_of))
        assert gap == 0, "a single day's spacing is normal, not an outage"

    def test_gap_is_measured_before_todays_collection(self, conn, cfg, as_of):
        """Pins the bug this replaced.

        Collection runs before the mail is built, so comparing today against
        the newest stored day always gave zero -- and the digest reported "no
        outage" straight through a seven-day outage.
        """
        self._seed_prices(conn, 7, as_of)
        self._seed_prices(conn, 0, as_of)   # today's run just landed
        gap, last = _gap(alerts.collection_health(conn, as_of))
        assert gap == 6, "six days are missing between the two collections"
        assert last == (as_of - timedelta(days=7)).isoformat()

    def test_the_first_ever_run_is_not_an_outage(self, conn, cfg, as_of):
        self._seed_prices(conn, 0, as_of)
        gap, _last = _gap(alerts.collection_health(conn, as_of))
        assert gap == 0

    def test_no_collection_today_measures_to_the_newest_day(self, conn, cfg, as_of):
        self._seed_prices(conn, 3, as_of)
        gap, last = _gap(alerts.collection_health(conn, as_of))
        assert gap == 3
        assert last == (as_of - timedelta(days=3)).isoformat()

    def test_stale_data_says_the_numbers_are_old(self, conn, cfg, as_of):
        """Nothing collected today: the numbers really are out of date."""
        self._seed_prices(conn, 3, as_of)
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        assert "לא נאספו נתונים 3 ימים" in body
        assert "ישנים" in body
        assert body.index("לא נאספו") < body.index("ביקוש")

    def test_a_history_gap_does_not_call_fresh_numbers_stale(self, conn, cfg, as_of):
        """The correction this pins.

        Collection ran today, so the numbers are current -- only the history
        behind them has a hole. Telling the reader that fresh numbers are old
        teaches them to ignore the warning entirely.
        """
        self._seed_prices(conn, 7, as_of)
        self._seed_prices(conn, 0, as_of)
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        assert "עדכניים ונאספו היום" in body
        assert "חסרים 6 ימים בהיסטוריה" in body
        assert "ישנים" not in body, "today's data must never be described as old"

    def test_healthy_collection_produces_no_warning(self, conn, cfg, as_of):
        self._seed_prices(conn, 1, as_of)
        self._seed_prices(conn, 0, as_of)
        _subject, body = alerts.build_picture_digest(conn, cfg, as_of)
        assert "⚠" not in body

    def test_an_empty_database_is_not_reported_as_an_outage(self, conn, cfg, as_of):
        gap, last = _gap(alerts.collection_health(conn, as_of))
        assert gap == 0 and last is None


class TestBriefDigestVerdict:
    def test_warmup_says_so_and_asks_for_nothing(self, conn, cfg, as_of):
        subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "בחימום" in body
        assert "אין צורך לעשות דבר" in body
        assert "ימי איסוף" in body

    def test_confirmed_crack_asks_for_action(self, conn, cfg, as_of):
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.DEMAND_CRACK, State.DEMAND_CRACK, 3, 0.9, AXES)
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "סדק בביקוש" in body
        # The wording differs between a fresh transition and a state that has
        # simply persisted; both must point at the portfolio.
        assert "פעולה בתיק" in body

    def test_a_calm_confirmed_state_explicitly_says_do_nothing(self, conn, cfg, as_of):
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.SUPPLY_WAVE, State.SUPPLY_WAVE, 5, 0.9, AXES)
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "אין צורך לעשות דבר" in body

    def test_transition_leads_the_mail(self, conn, cfg, as_of):
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.DEMAND_CRACK, State.DEMAND_CRACK, 3, 0.9, AXES)
        db.record_transition(conn, as_of, State.SUPPLY_WAVE, State.DEMAND_CRACK, AXES)
        subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert body.startswith("שינוי מצב")
        assert "שינוי מצב" in subject


class TestBriefDigestNoise:
    def test_signals_that_did_not_move_are_omitted(self, conn, cfg, as_of):
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.SUPPLY_WAVE, State.SUPPLY_WAVE, 4, 0.9, AXES)
        _signal(conn, as_of - timedelta(days=1), "token_volume_normalized", 1.000e12)
        _signal(conn, as_of, "token_volume_normalized", 1.001e12)  # +0.1%
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "מה זז היום" not in body

    def test_a_real_move_is_reported(self, conn, cfg, as_of):
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.SUPPLY_WAVE, State.SUPPLY_WAVE, 4, 0.9, AXES)
        _signal(conn, as_of - timedelta(days=1), "token_volume_normalized", 1.9e12)
        _signal(conn, as_of, "token_volume_normalized", 1.6e12)  # -15.8%
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "מה זז היום" in body
        assert "-15.8%" in body

    def test_the_mail_is_short(self, conn, cfg, as_of):
        """A digest that reprints the dashboard stops being read."""
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.SUPPLY_WAVE, State.SUPPLY_WAVE, 4, 0.9, AXES)
        for i, (key, _label) in enumerate(alerts.BRIEF_SIGNALS):
            _signal(conn, as_of - timedelta(days=1), key, 100.0)
            _signal(conn, as_of, key, 130.0)
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        numbers = [ln for ln in body.splitlines() if ln.startswith("  ") and "%" in ln]
        assert len(numbers) <= cfg["alerts"]["digest"]["max_numbers"]
        assert len(body.splitlines()) < 16

    def test_failed_collectors_are_surfaced(self, conn, cfg, as_of):
        db.record_run(conn, "gpu_prices", datetime.now(timezone.utc), "failed", 0,
                      "no GPU provider returned prices")
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "לא דיווחו" in body and "gpu_prices" in body

    def test_no_signal_dump(self, conn, cfg, as_of):
        """Signals not on the brief list never appear, however much they moved."""
        _price_history(conn, 60, as_of)
        db.save_state(conn, as_of, State.SUPPLY_WAVE, State.SUPPLY_WAVE, 4, 0.9, AXES)
        _signal(conn, as_of - timedelta(days=1), "availability_index.gb300", 10.0)
        _signal(conn, as_of, "availability_index.gb300", 90.0)
        _subject, body = alerts.build_brief_digest(conn, cfg, as_of)
        assert "gb300" not in body


class TestUrgent:
    def test_urgent_states_a_limit_on_its_own_claim(self, conn, cfg, as_of):
        db.record_transition(conn, as_of, State.SUPPLY_WAVE, State.DEMAND_CRACK, AXES)
        row = conn.execute("SELECT * FROM state_transitions").fetchone()
        _subject, body = alerts.build_urgent(conn, cfg, as_of, row)
        assert "מה זה לא אומר" in body
        assert "LIMITATIONS" in body

    def test_urgent_names_the_axes_that_drove_it(self, conn, cfg, as_of):
        db.record_transition(conn, as_of, None, State.DEMAND_CRACK, AXES)
        row = conn.execute("SELECT * FROM state_transitions").fetchone()
        _subject, body = alerts.build_urgent(conn, cfg, as_of, row)
        for label in ("מחיר", "נדירות קיבולת", "נפח טוקנים"):
            assert label in body


class TestDispatch:
    def test_digest_is_not_sent_twice_for_the_same_content(self, conn, cfg, as_of, tmp_path,
                                                           monkeypatch):
        monkeypatch.setattr(alerts.notify, "OUTBOX", tmp_path)
        first = alerts.dispatch(conn, cfg, {}, as_of)
        second = alerts.dispatch(conn, cfg, {}, as_of)
        assert "digest=sent" in first
        assert "digest" not in second

    def test_informational_states_do_not_trigger_urgent(self, conn, cfg, as_of, tmp_path,
                                                        monkeypatch):
        """SUPPLY_WAVE rides the digest; it must not generate its own mail."""
        monkeypatch.setattr(alerts.notify, "OUTBOX", tmp_path)
        db.record_transition(conn, as_of, None, State.SUPPLY_WAVE, AXES)
        result = alerts.dispatch(conn, cfg, {}, as_of)
        assert "urgent" not in result

    def test_watched_state_does_trigger_urgent(self, conn, cfg, as_of, tmp_path, monkeypatch):
        monkeypatch.setattr(alerts.notify, "OUTBOX", tmp_path)
        db.record_transition(conn, as_of, None, State.DEMAND_CRACK, AXES)
        result = alerts.dispatch(conn, cfg, {}, as_of)
        assert "urgent[DEMAND_CRACK]=sent" in result

    def test_weekly_urgent_budget_is_enforced(self, conn, cfg, as_of, tmp_path, monkeypatch):
        monkeypatch.setattr(alerts.notify, "OUTBOX", tmp_path)
        for i in range(3):
            day = as_of - timedelta(days=i)
            conn.execute(
                "INSERT INTO notifications (date, kind, subject, body_hash, sent_at, status)"
                " VALUES (?,?,?,?,?,?)",
                (day.isoformat(), "urgent", "x", f"h{i}", "now", "sent"),
            )
        conn.commit()
        db.record_transition(conn, as_of, None, State.DEMAND_CRACK, AXES)
        result = alerts.dispatch(conn, cfg, {}, as_of)
        assert "urgent" not in result, "the weekly cap must hold"


class TestNotifier:
    def test_email_reports_why_it_is_unavailable(self):
        from monitor.notify import EmailNotifier

        ok, reason = EmailNotifier({}).available()
        assert ok is False and "SMTP_USER" in reason

    def test_missing_password_points_at_the_secure_setup_script(self):
        """The password must never be requested via .env."""
        from monitor.notify import EmailNotifier

        ok, reason = EmailNotifier({
            "SMTP_USER": "a@b.com", "ALERT_EMAIL_TO": "a@b.com"}).available()
        assert ok is False
        assert "set_password.py" in reason

    def test_credential_store_is_preferred_over_the_environment(self, monkeypatch):
        """A plaintext env value must not shadow the encrypted store."""
        from monitor import notify

        monkeypatch.setattr(notify, "read_stored_password",
                            lambda user: ("from-vault", "OS credential store"))
        n = notify.EmailNotifier({"SMTP_USER": "a@b.com", "ALERT_EMAIL_TO": "a@b.com",
                                  "SMTP_PASSWORD": "from-plaintext"})
        assert n.password == "from-vault"
        assert n.password_source == "OS credential store"

    def test_environment_is_used_only_as_a_fallback(self, monkeypatch):
        """GitHub Actions injects secrets as env vars and has no OS vault."""
        from monitor import notify

        monkeypatch.setattr(notify, "read_stored_password",
                            lambda user: (None, "no entry in credential store"))
        n = notify.EmailNotifier({"SMTP_USER": "a@b.com", "ALERT_EMAIL_TO": "a@b.com",
                                  "SMTP_PASSWORD": "from-env"})
        assert n.password == "from-env"
        assert n.password_source == "environment"

    def test_a_channel_exists_even_with_no_credential_at_all(self):
        """Losing email must not mean losing the update."""
        from monitor import notify

        channels = {n.name for n in notify.build({})}
        assert "email" not in channels
        assert channels, "some channel must always remain"
        assert "file" in channels

    def test_file_fallback_always_writes(self, tmp_path, monkeypatch):
        from monitor import notify

        monkeypatch.setattr(notify, "OUTBOX", tmp_path)
        assert notify.FileNotifier().send("נושא", "גוף ההודעה") is True
        assert list(tmp_path.iterdir())
