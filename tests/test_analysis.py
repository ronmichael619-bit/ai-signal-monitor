"""The weekly analysis: the fact pack, the number guard, and the page."""

from __future__ import annotations

import json
from datetime import date, timedelta

from conftest import daily_points, seed_daily
from monitor import analysis


def _seed(conn, as_of):
    seed_daily(conn, "price.h100.together.ondemand", daily_points(as_of, 90, 3.99, 0.0))
    seed_daily(conn, "price.h100.runpod.ondemand", daily_points(as_of, 90, 2.79, 0.0))
    seed_daily(conn, "price.h100.runpod.ondemand", [(as_of, 3.49)], source="reprice")
    seed_daily(conn, "tokens.volume.a/b:standard.completion",
               daily_points(as_of, 90, 2e12, 2e10))
    for t, step in (("vrt", 0.0), ("nvda", -1.0)):
        seed_daily(conn, f"market.{t}.close", daily_points(as_of, 90, 200.0, step))


class TestFactPack:
    def test_trends_are_computed_from_the_data(self, conn, cfg, as_of):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"together": {"tier": "neocloud"}, "runpod": {"tier": "neocloud"}}
        cfg["market"] = {"physical": ["VRT"], "reference": ["NVDA"], "neocloud": []}
        _seed(conn, as_of)
        facts = analysis.build_facts(conn, cfg, as_of)
        json.dumps(facts, ensure_ascii=False)  # serialisable
        price = next(m for m in facts["metrics"] if m["key"] == "price_index_h100")["trend"]
        assert price["chg7_pct"] > 0 and price["d84"] is not None
        tokens = next(m for m in facts["metrics"] if m["key"] == "tokens_trillion_per_day")["trend"]
        assert tokens["now"] > tokens["d84"]
        assert facts["repricings_last_28d"][0]["provider"] == "runpod"
        nvda = facts["equities"]["groups"]["reference"]["tickers"]["NVDA"]
        assert nvda["ret20_pct"] < 0
        board = {(r["provider"], r["sku"], r["leg"]): r for r in facts["price_board"]}
        row = board[("runpod", "H100", "ondemand")]
        assert row["tier"] == "neocloud" and row["d28"] == 2.79 and row["now"] > 2.79
        assert facts["legs_he"]["ondemand"]

    def test_a_zero_crossing_metric_reports_points_not_percent(self):
        today = date(2026, 12, 1)
        points = [((today - timedelta(days=28)).isoformat(), -10.7), (today.isoformat(), 19.4)]
        t = analysis.trend(points, today, 1, "abs")
        assert t["chg28"] == 30.1 and "chg28_pct" not in t

    def test_a_stale_value_is_not_current(self):
        today = date(2026, 12, 1)
        assert analysis.trend([((today - timedelta(days=10)).isoformat(), 1.0)], today) is None


FACTS = {"as_of": "2026-12-01", "metrics": [
    {"key": "price_index_h100", "trend": {"now": 4.46, "chg84_pct": 13.0}},
    {"key": "tokens", "trend": {"now": 5.09, "d84": 2.96}},
], "repricings_last_28d": [{"before": 8.6, "after": 14.38, "pct": 67.2}],
    "equities": {"groups": {"reference": {"tickers": {"NVDA": {"ret20_pct": -25.9}}}}}}


class TestNumberGuard:
    def test_numbers_from_the_pack_pass(self):
        text = ("ב-2026-12-01 CoreWeave העלתה את B200 מ-$8.60 ל-$14.38 (+67%). "
                "מדד H100 עלה 13% ל-$4.46. NVDA ירדה 26% ב-20 מסחרים; טוקנים: 5.09 טריליון.")
        assert analysis.check_text(text, FACTS) == []

    def test_an_invented_number_is_caught(self):
        problems = analysis.check_text("הביקוש צפוי לעלות ב-40% ברבעון הבא.", FACTS)
        assert [p["number"] for p in problems] == ["40%"]

    def test_a_derived_number_is_caught_too(self):
        # 5.09 / 2.96 = 1.7: true, but not in the pack -- the rule is "only pack numbers".
        assert analysis.check_text("פי 1.7 בתוך שלושה חודשים", FACTS)


class TestPage:
    def test_rtl_page_isolates_latin_runs(self):
        page = analysis.render_html("# כותרת\n\n- CoreWeave העלתה את H100 ל-$8.07\n\nפסקה **חשובה**.",
                                    FACTS, checked=True)
        assert 'dir="rtl"' in page and "<h1>" in page and "<li>" in page
        assert "<bdi>CoreWeave</bdi>" in page and "<bdi>H100</bdi>" in page
        assert "<strong>חשובה</strong>" in page and "פרשנות של מודל" in page

    def test_publish_refuses_unsupported_numbers(self, tmp_path):
        facts_path = tmp_path / "facts_2026-12-01.json"
        facts_path.write_text(json.dumps(FACTS), encoding="utf-8")
        md = tmp_path / "analysis_2026-12-01.md"
        md.write_text("עלייה של 99% בשבוע.", encoding="utf-8")
        problems, written = analysis.publish(md, facts_path, {"report": {"publish": False}})
        assert problems and written == []
        md.write_text("מדד H100 עלה 13%.", encoding="utf-8")
        problems, written = analysis.publish(md, facts_path, {"report": {"publish": False}})
        assert problems == [] and written[0].suffix == ".html"
