"""Regressions from the 2026-12-01 review: what broke in November, pinned.

Layouts below reproduce pages kept in data/pages/ (structure only, prices as
observed), so a parser that cannot read them fails here first.
"""

from __future__ import annotations

import gzip
import json
from datetime import date, timedelta

import httpx
import pytest

from conftest import daily_points, seed_daily
from monitor import alerts, db, quality, signals
from monitor.collectors import base
from monitor.collectors import gpu_prices as g
from monitor.models import Observation, Tag

SKUS = {"h100": ["H100"], "h200": ["H200"], "b200": ["B200"], "b300": ["B300"],
        "gb200": ["GB200"], "gb300": ["GB300"], "a100": ["A100"]}


def _cells(*cells: str) -> str:
    """HTML whose flattened text is exactly these cells, in this order."""
    return "".join(f"<div><p>{c}</p></div>" for c in cells)


def _values(rows):
    return {r.metric_key: r.value for r in rows
            if not r.metric_key.startswith("layout.") and r.value is not None}


# ---------------------------------------------------------------------------
# Together: "91-180 days" became "91+ days" on 2026-11-11 and the parser went
# silent for three weeks; cells gained a "Checking…" placeholder.
# ---------------------------------------------------------------------------

def _row(label: str, *cells: str) -> str:
    tds = "".join(f"<td><div><p>{c}</p></div></td>" for c in cells)
    return f'<div role="listitem"><tr><td><p><span>NVIDIA</span><span>{label}</span></p></td>{tds}</tr></div>'


TOGETHER_2026_11 = (
    "<table><thead>"
    '<tr><th rowspan="2"><p>Hardware</p></th><th><p>Preemptible</p></th>'
    '<th><p>ON-Demand</p></th><th colspan="3"><p>Reserved</p></th></tr>'
    "<tr><th><p>Pay as you go</p></th><th><p>Pay as you go</p></th><th><p>3-30 days</p></th>"
    "<th><p>31-90 days</p></th><th><p>91+ days</p></th></tr></thead><tbody>"
    + _row("HGX H100", "$2.00Checking…", "$3.99Checking…", "$3.69", "$3.45", "<a>Request Capacity</a>")
    + _row("HGX B200", "$4.65Checking…", "$9.29Checking…", "$8.69", "$7.99", "<a>Request Capacity</a>")
    + "</tbody></table>"
    "<table><tbody>" + _row("HGX B200PROMO", "$11.00$9.00") + "</tbody></table>"
)


class TestTogetherNovember:
    def test_the_91_plus_layout_is_read(self):
        v = _values(g.parse_together(TOGETHER_2026_11, SKUS, date(2026, 12, 1)))
        assert v["price.h100.together.preemptible"] == 2.00
        assert v["price.h100.together.ondemand"] == 3.99
        assert v["price.h100.together.commit_7_30d"] == 3.69
        assert v["price.h100.together.commit_31_90d"] == 3.45
        assert v["price.b200.together.ondemand"] == 9.29
        assert not [k for k in v if "91" in k.split(".")[-1]], "Request Capacity is not a price"

    @pytest.mark.parametrize("cell,expected", [
        ("$3.99Checking…", 3.99), ("$3.69", 3.69), ("$11.00$9.00", None),
        ("Request Capacity", None), ("Contact us", None), ("from $1.55", None),
    ])
    def test_money(self, cell, expected):
        assert g._money(cell) == expected

    def test_91_plus_is_its_own_term(self):
        assert g.together_term(("Reserved", "91+ days")) == "commit_91d_plus"
        assert g.together_term(("Reserved", "91-180 days")) == "commit_91_180d"
        assert g.together_term(("Preemptible", "Pay as you go")) == "preemptible"


class TestSpreadUsesAPublishedTerm:
    def test_ratio_is_ondemand_over_31_90(self, conn, cfg):
        day = date(2026, 12, 1)
        seed_daily(conn, "price.h100.together.ondemand", [(day, 3.99)])
        seed_daily(conn, "price.h100.together.commit_31_90d", [(day, 3.45)])
        r = [s for s in signals.spread_spot_vs_reserved(conn, cfg, day)
             if s.signal_key == "spread_spot_vs_reserved.h100"][0]
        assert r.value == pytest.approx(3.99 / 3.45)
        assert r.inputs["commit_term"] == "commit_31_90d"

    def test_a_term_no_longer_published_is_no_source(self, conn, cfg):
        day = date(2026, 12, 1)
        seed_daily(conn, "price.h100.together.ondemand", [(day, 3.99)])
        cfg = json.loads(json.dumps(cfg))
        cfg.setdefault("signals", {})["spread_spot_vs_reserved"] = {"commit_term": "commit_91d_plus"}
        r = [s for s in signals.spread_spot_vs_reserved(conn, cfg, day)
             if s.signal_key == "spread_spot_vs_reserved.h100"][0]
        assert r.value is None and r.inputs["status"] == "NO_SOURCE"
        assert "91+" in r.note


# ---------------------------------------------------------------------------
# Nebius: four layouts, three of them between 2026-10-19 and 10-21.
# ---------------------------------------------------------------------------

NEBIUS_ON_DEMAND_ONLY = _cells(  # 2026-10-20
    "On-demand NVIDIA GPU Instances", "Item", "vCPUs", "RAM, GB", "GPU-hour",
    "NVIDIA GB300 NVL72", "112", "800", "Contact us",
    "NVIDIA HGX H100", "16", "200", "$4.50",
    "On-demand CPU-only instances", "Item", "vCPUs", "RAM, GB", "CPU-hour",
    "AMD EPYC Genoa", "4-64", "16-256", "from $0.13",
)

NEBIUS_COMBINED_FROM = _cells(  # 2026-10-21 onwards
    "NVIDIA GPU Instances", "Item", "vCPUs", "RAM, GB", "Preemptible, GPU-hour *", "On-demand, GPU-hour",
    "NVIDIA GB300 NVL72", "112", "800", "-", "Contact us",
    "NVIDIA HGX B200", "20", "224", "from $0.99", "$8.50",
    "NVIDIA HGX H100", "16", "200", "from $0.79", "$4.50",
    "NVIDIA L40S with Intel CPU", "8-40", "32-160", "from $0.74**", "from $1.55",
    "* Spot prices are dynamic",
)

NEBIUS_LEGACY = _cells(  # to 2026-09-22
    "Item", "vCPUs", "RAM, GB", "Preemptible, GPU-hour", "On-demand, GPU-hour",
    "NVIDIA HGX H100", "16", "200", "$2.15", "$3.85",
)


class TestNebiusLayouts:
    def test_on_demand_only(self):
        v = _values(g.parse_nebius(NEBIUS_ON_DEMAND_ONLY, SKUS, date(2026, 10, 20)))
        assert v == {"price.h100.nebius.ondemand": 4.50}

    def test_combined_with_a_spot_floor(self):
        v = _values(g.parse_nebius(NEBIUS_COMBINED_FROM, SKUS, date(2026, 12, 1)))
        assert v["price.h100.nebius.ondemand"] == 4.50
        assert v["price.h100.nebius.spot_from"] == 0.79
        assert v["price.b200.nebius.ondemand"] == 8.50
        assert "price.h100.nebius.preemptible" not in v, "a 'from' floor is not a preemptible rate"

    def test_legacy_layout_continues_the_preemptible_series(self):
        v = _values(g.parse_nebius(NEBIUS_LEGACY, SKUS, date(2026, 9, 1)))
        assert v == {"price.h100.nebius.ondemand": 3.85, "price.h100.nebius.preemptible": 2.15}

    def test_each_layout_has_a_distinct_fingerprint(self):
        prints = {[r for r in g.parse_nebius(html, SKUS, date(2026, 12, 1))
                   if r.metric_key == "layout.nebius"][0].value
                  for html in (NEBIUS_ON_DEMAND_ONLY, NEBIUS_COMBINED_FROM, NEBIUS_LEGACY)}
        assert len(prints) == 3


# ---------------------------------------------------------------------------
# Crusoe: row layout to 10-22, column layout from 10-23, a dated price change
# announced from 11-03. And the 10-22 misread of B200 at $9.65.
# ---------------------------------------------------------------------------

CRUSOE_ROWS = _cells(  # to 2026-10-22, with the next table close behind
    "GPU model", "On-demand", "Current spot",
    "NVIDIA B200", "180GB", "HGX", "Contact sales", "Contact sales",
    "NVIDIA H100", "80GB", "HGX", "$3.90/GPU-hr", "Contact sales",
    "CPU instances pricing", "CPU Type", "On-demand",
    "Managed inference", "NVIDIA B200", "$9.65", "/", "GPU-hr",
)

CRUSOE_COLUMNS_DATED = _cells(  # 2026-11-03 onwards
    "GPU model", "Current on-demand", "New on-demand", "starting Dec 1, 2026",
    "NVIDIA Vera Rubin", "288GB", "NVL72",
    "NVIDIA B200", "180GB", "HGX",
    "NVIDIA H100", "80GB", "HGX",
    "NVIDIA A100", "80GB", "SXM",
    "NVIDIA A100", "80GB", "PCIe",
    "Contact sales", "Contact sales", "$3.90", "/", "GPU-hr", "$2.30", "/", "GPU-hr", "$2.00", "/", "GPU-hr",
    "No change", "$8.50", "/", "GPU-hr", "$4.50", "/", "GPU-hr", "No change", "No change",
    "CPU instances pricing",
)


class TestCrusoeLayouts:
    def test_rows_never_borrow_a_price_from_another_table(self):
        v = _values(g.parse_crusoe(CRUSOE_ROWS, SKUS, date(2026, 10, 22)))
        assert v == {"price.h100.crusoe.ondemand": 3.90}

    def test_columns_line_up_by_position(self):
        v = _values(g.parse_crusoe(CRUSOE_COLUMNS_DATED, SKUS, date(2026, 11, 30)))
        assert v["price.h100.crusoe.ondemand"] == 3.90
        assert v["price.a100.crusoe.ondemand"] == 2.30, "first A100 row is SXM"
        assert "price.b200.crusoe.ondemand" not in v, "B200 is Contact sales until Dec 1"

    def test_an_announced_price_applies_from_its_date(self):
        before = _values(g.parse_crusoe(CRUSOE_COLUMNS_DATED, SKUS, date(2026, 11, 30)))
        after_rows = g.parse_crusoe(CRUSOE_COLUMNS_DATED, SKUS, date(2026, 12, 1))
        after = _values(after_rows)
        assert before["price.h100.crusoe.ondemand"] == 3.90
        assert after["price.h100.crusoe.ondemand"] == 4.50
        assert after["price.b200.crusoe.ondemand"] == 8.50
        meta = [r.meta for r in after_rows if r.metric_key == "price.h100.crusoe.ondemand"][0]
        assert meta["current"] == 3.90 and meta["announced"] == 4.50
        assert meta["announced_from"] == "2026-12-01"

    def test_columns_that_do_not_line_up_are_refused(self):
        broken = CRUSOE_COLUMNS_DATED.replace("<div><p>No change</p></div>", "", 1)
        assert g.parse_crusoe(broken, SKUS, date(2026, 12, 1)) == []


# ---------------------------------------------------------------------------
# The price axis excludes the marketplace.
# ---------------------------------------------------------------------------

class TestPriceAxisIsListPrices:
    def test_vast_noise_does_not_move_the_index(self, conn, cfg, as_of):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {
            "vast": {"tier": "neocloud", "kind": "marketplace"},
            "together": {"tier": "neocloud"}, "runpod": {"tier": "neocloud"},
        }
        noisy = [(d, 2.5 + (0.6 if i % 2 else -0.5)) for i, (d, _v) in
                 enumerate(daily_points(as_of, 30, 0, 0))]
        seed_daily(conn, "price.h100.vast.ondemand", noisy)
        seed_daily(conn, "price.h100.together.ondemand", daily_points(as_of, 30, 3.99, 0.0))
        seed_daily(conn, "price.h100.runpod.ondemand", daily_points(as_of, 30, 2.79, 0.0))
        levels = {round(v, 9) for _d, v in signals.price_index_series(conn, cfg, "h100")}
        assert len(levels) == 1
        assert signals.marketplace_series(conn, cfg, "h100"), "Vast is still shown, as context"

    def test_a_repricing_seen_after_an_outage_still_counts(self, conn, cfg, as_of):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"nebius": {"tier": "neocloud"}, "runpod": {"tier": "neocloud"}}
        cfg["axes"]["price"] = {"tier": "neocloud", "link_gap_days": 30}
        seed_daily(conn, "price.h100.runpod.ondemand", daily_points(as_of, 40, 2.79, 0.0))
        seed_daily(conn, "price.h100.nebius.ondemand",
                   daily_points(as_of - timedelta(days=26), 14, 3.85, 0.0) + [(as_of, 4.50)])
        points = signals.price_index_series(conn, cfg, "h100")
        assert points[-1][1] > points[-2][1]


# ---------------------------------------------------------------------------
# Archive: a run killed mid-write left an empty (11-18) and a truncated
# (11-30) page that were never rewritten.
# ---------------------------------------------------------------------------

class TestPageArchive:
    def test_a_broken_copy_is_replaced_a_good_one_kept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(g, "PAGES_DIR", tmp_path)
        day = date(2026, 11, 18)
        target = tmp_path / day.isoformat() / "coreweave.html.gz"
        target.parent.mkdir(parents=True)
        with gzip.open(target, "wt", encoding="utf-8") as fh:
            fh.write("")  # what the 11-18 run left behind
        page = "<html>" + "x" * 5000 + "</html>"
        g.archive_page("coreweave", day, page)
        assert gzip.open(target, "rt", encoding="utf-8").read() == page
        g.archive_page("coreweave", day, "<html>second copy of the day</html>" + "y" * 5000)
        assert gzip.open(target, "rt", encoding="utf-8").read() == page, "first good copy wins"
        assert not list(tmp_path.rglob("*.tmp"))


# ---------------------------------------------------------------------------
# Quality: a new series is news, not a layout break.
# ---------------------------------------------------------------------------

class TestKeyFingerprints:
    def _seed(self, conn, before: str, after: str, as_of: date):
        db.insert_observations(conn, [
            g.layout_obs("coreweave", as_of - timedelta(days=1), before),
            g.layout_obs("coreweave", as_of, after),
        ])
        seed_daily(conn, "price.h100.coreweave.ondemand", [(as_of, 6.16)], source="coreweave")

    def _cfg(self, cfg):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"coreweave": {"tier": "neocloud"}}
        return cfg

    def test_an_added_series_is_information(self, conn, cfg, as_of):
        self._seed(conn, "keys: price.h100.coreweave.ondemand",
                   "keys: price.b300.coreweave.ondemand,price.h100.coreweave.ondemand", as_of)
        issues = [i for i in quality.run_checks(conn, self._cfg(cfg), as_of)
                  if i["subject"] == "coreweave"]
        assert not [i for i in issues if i["severity"] == "error"]
        assert [i["check"] for i in issues] == ["series_added"]

    def test_a_lost_series_is_a_warning(self, conn, cfg, as_of):
        self._seed(conn, "keys: price.b300.coreweave.ondemand,price.h100.coreweave.ondemand",
                   "keys: price.h100.coreweave.ondemand", as_of)
        issues = quality.run_checks(conn, self._cfg(cfg), as_of)
        lost = [i for i in issues if i["check"] == "series_lost"]
        assert lost and lost[0]["severity"] == "warning"
        assert lost[0]["detail"]["removed"] == ["price.b300.coreweave.ondemand"]


# ---------------------------------------------------------------------------
# Notifications: one digest a day, not one per run.
# ---------------------------------------------------------------------------

class TestOneDigestADay:
    def test_a_second_run_does_not_notify_again(self, conn, cfg, as_of, monkeypatch):
        sent = []

        class Fake:
            def send(self, subject, body):
                sent.append(body)
                return True

        monkeypatch.setattr(alerts.notify, "build", lambda env: [Fake()])
        cfg = json.loads(json.dumps(cfg))
        cfg["alerts"]["digest"]["style"] = "picture"
        alerts.dispatch(conn, cfg, {}, as_of)
        seed_daily(conn, "availability.h100.vast.listings", [(as_of, 31.0)])  # body changes
        alerts.dispatch(conn, cfg, {}, as_of)
        assert len(sent) == 1


# ---------------------------------------------------------------------------
# HTTP: retry what heals, not what does not.
# ---------------------------------------------------------------------------

class TestRetries:
    def _client(self, statuses):
        calls = []

        def handler(request):
            calls.append(request)
            code = statuses[min(len(calls), len(statuses)) - 1]
            return httpx.Response(code, headers={"Retry-After": "2"} if code == 429 else {})

        return httpx.Client(transport=httpx.MockTransport(handler)), calls

    def test_429_is_retried_after_the_advertised_pause(self, monkeypatch):
        pauses = []
        monkeypatch.setattr(base.time, "sleep", pauses.append)
        client, calls = self._client([429, 200])
        assert base.get(client, "https://example.invalid/").status_code == 200
        assert len(calls) == 2 and pauses == [2.0]

    def test_404_is_not_retried(self, monkeypatch):
        monkeypatch.setattr(base.time, "sleep", lambda s: None)
        client, calls = self._client([404, 200])
        with pytest.raises(httpx.HTTPStatusError):
            base.get(client, "https://example.invalid/")
        assert len(calls) == 1

    def test_connection_errors_are_retried(self, monkeypatch):
        monkeypatch.setattr(base.time, "sleep", lambda s: None)
        calls = []

        def handler(request):
            calls.append(request)
            if len(calls) < 3:
                raise httpx.ConnectError("getaddrinfo failed")
            return httpx.Response(200)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        assert base.get(client, "https://example.invalid/").status_code == 200
        assert len(calls) == 3


# ---------------------------------------------------------------------------
# Re-reading the archive corrects history without deleting it.
# ---------------------------------------------------------------------------

class TestRereadArchive:
    def test_missing_rows_are_inserted_and_a_misread_superseded(self, tmp_path, monkeypatch, capsys):
        import importlib.util
        import sys as _sys
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "reread_archive", Path(__file__).resolve().parent.parent / "scripts" / "reread_archive.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        dbfile = tmp_path / "m.db"
        conn = db.connect(dbfile)
        db.migrate(conn)
        day = date(2026, 10, 22)
        db.insert_observations(conn, [Observation(  # the 10-22 misread
            source="crusoe", metric_key="price.b200.crusoe.ondemand",
            ts=g._ts(day), value=9.65, tag=Tag.FACT)])
        conn.close()
        pages = tmp_path / "pages" / day.isoformat()
        pages.mkdir(parents=True)
        with gzip.open(pages / "crusoe.html.gz", "wt", encoding="utf-8") as fh:
            fh.write(CRUSOE_ROWS + "<!--" + "pad" * 500 + "-->")

        args = ["reread_archive.py", "crusoe", "--apply", "--db", str(dbfile),
                "--pages", str(tmp_path / "pages")]
        monkeypatch.setattr(_sys, "argv", args)
        assert mod.main() == 0
        conn = db.connect(dbfile)
        rows = {r["metric_key"]: r for r in conn.execute(
            "SELECT metric_key, value, error, meta FROM raw_observations WHERE source='crusoe'")}
        assert rows["price.h100.crusoe.ondemand"]["value"] == 3.90
        b200 = rows["price.b200.crusoe.ondemand"]
        assert b200["value"] is None and "superseded" in b200["error"]
        assert json.loads(b200["meta"])["superseded_value"] == 9.65
        conn.close()

        assert mod.main() == 0
        assert "nothing to do" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The mail names who repriced, and says what a lone axis means.
# ---------------------------------------------------------------------------

class TestRepricingInTheMail:
    def test_a_repricing_is_named(self, conn, cfg, as_of):
        cfg = json.loads(json.dumps(cfg))
        cfg["gpu"]["providers"] = {"coreweave": {"tier": "neocloud"},
                                   "vast": {"tier": "neocloud", "kind": "marketplace"}}
        seed_daily(conn, "price.b200.coreweave.ondemand",
                   [(as_of - timedelta(days=1), 8.60), (as_of, 14.38)])
        seed_daily(conn, "price.b200.vast.ondemand",
                   [(as_of - timedelta(days=1), 6.0), (as_of, 9.0)])  # marketplace: not news
        lines = alerts.repricing_lines(conn, cfg, as_of)
        text = "\n".join(lines)
        assert "coreweave B200" in text and "+67%" in text
        assert "vast" not in text
        issues = quality.run_checks(conn, cfg, as_of)
        assert [i["subject"] for i in issues if i["check"] == "sharp_repricing"] == \
            ["price.b200.coreweave.ondemand"]

    def test_no_change_no_section(self, conn, cfg, as_of):
        seed_daily(conn, "price.h100.together.ondemand",
                   [(as_of - timedelta(days=1), 3.99), (as_of, 3.99)])
        assert alerts.repricing_lines(conn, cfg, as_of) == []


class TestPartialReadings:
    @pytest.mark.parametrize("demand,supply,usage,phrase", [
        ("up", "flat", "flat", "כוח תמחור"),
        ("down", "flat", "flat", "תחרות מחירים"),
        ("flat", "flat", "up", "הביקוש גדל"),
    ])
    def test_a_lone_axis_is_read_conservatively(self, demand, supply, usage, phrase):
        rows = [{"label": "ביקוש", "direction": demand}, {"label": "היצע", "direction": supply},
                {"label": "שימוש", "direction": usage}, {"label": "יעילות", "direction": "flat"}]
        assert phrase in alerts._picture_meaning(rows)

    def test_the_five_states_still_win(self):
        rows = [{"label": "ביקוש", "direction": "down"}, {"label": "היצע", "direction": "up"},
                {"label": "שימוש", "direction": "down"}, {"label": "יעילות", "direction": "flat"}]
        assert "בחינה של התיק" in alerts._picture_meaning(rows)
