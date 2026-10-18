"""Parser tests against captured page shapes.

The network is never used. Each fixture reproduces the structure of a real
page as observed -- including the layouts that broke earlier parsers -- so a
redesign that a parser cannot read fails here instead of in the database.
"""

from __future__ import annotations

from datetime import date

import pytest

from monitor.collectors import gpu_prices as g
from monitor.collectors.htmltable import extract_tables

SKUS = {"h100": ["H100"], "h200": ["H200"], "b200": ["B200"], "b300": ["B300"],
        "gb200": ["GB200"], "gb300": ["GB300"], "a100": ["A100"]}
AS_OF = date(2026, 10, 18)


def _row(label: str, *cells: str) -> str:
    tds = "".join(f"<td><div><p>{c}</p></div></td>" for c in cells)
    return (f'<div role="listitem"><tr><td><p><span>NVIDIA</span><span>�</span>'
            f"<span>{label}</span></p></td>{tds}</tr></div>")


# The commitment table as served since 2026-09-03: a "Preemptible Compute"
# column in front of on-demand, and "3-30 days" where "7-30 days" used to be.
TOGETHER_2026_10 = (
    "<table><thead><tr><th>Hardware</th><th>Price</th></tr></thead><tbody>"
    + _row("HGX H100", "$5.49") +
    "</tbody></table>"
    "<table><thead>"
    '<tr><th rowspan="2"><p>Hardware</p></th><th><p>Preemptible Compute</p></th>'
    '<th><p>ON-Demand</p></th><th colspan="4"><p>Reserved</p></th></tr>'
    "<tr><th><p>Pay as you go</p></th><th><p>Pay as you go</p></th><th><p>3-30 days</p></th>"
    "<th><p>31-90 days</p></th><th><p>91-180 days</p></th><th><p>181+ days</p></th></tr>"
    "</thead><tbody>"
    + _row("HGX H100", "$1.99", "$3.99", "$3.69", "$3.45", "$3.19", "<a>Contact us</a>")
    + _row("HGX B200", "$4.09", "$8.19", "$7.99", "$7.79", "$6.79", "<a>Contact us</a>")
    + _row("GB200 NVL72", "�", "�", "<a>Contact us</a>")
    + _row("HGX B300", "$4.99", "$9.99", "<a>Contact us</a>")
    + "</tbody></table>"
)

# As served in August 2026: no preemptible column.
TOGETHER_2026_08 = (
    "<table><thead>"
    '<tr><th rowspan="2">Hardware</th><th>ON-Demand</th><th colspan="4">Reserved</th></tr>'
    "<tr><th>Pay as you go</th><th>7-30 days</th><th>31-90 days</th><th>91-180 days</th>"
    "<th>181+ days</th></tr></thead><tbody>"
    + _row("HGX H100", "$3.99", "$3.69", "$3.45", "$3.19", "Contact us")
    + "</tbody></table>"
)


def _values(rows):
    return {r.metric_key: r.value for r in rows if not r.metric_key.startswith("layout.")}


class TestHtmlTable:
    def test_group_headers_are_resolved_per_column(self):
        table = [t for t in extract_tables(TOGETHER_2026_10) if "Reserved" in t.signature()][0]
        labels = table.column_labels()
        assert labels[0] == ("Hardware",)
        assert labels[1] == ("Preemptible Compute", "Pay as you go")
        assert labels[2] == ("ON-Demand", "Pay as you go")
        assert labels[5] == ("Reserved", "91-180 days")


class TestTogether:
    def test_each_price_is_read_from_its_own_column(self):
        values = _values(g.parse_together(TOGETHER_2026_10, SKUS, AS_OF))
        assert values["price.h100.together.preemptible"] == 1.99
        assert values["price.h100.together.ondemand"] == 3.99
        assert values["price.h100.together.commit_7_30d"] == 3.69
        assert values["price.h100.together.commit_91_180d"] == 3.19
        assert "price.h100.together.commit_181d_plus" not in values  # "Contact us"

    def test_the_old_layout_still_reads_the_same_curve(self):
        values = _values(g.parse_together(TOGETHER_2026_08, SKUS, AS_OF))
        assert values["price.h100.together.ondemand"] == 3.99
        assert values["price.h100.together.commit_91_180d"] == 3.19
        assert "price.h100.together.preemptible" not in values

    def test_a_short_row_maps_to_the_right_columns(self):
        values = _values(g.parse_together(TOGETHER_2026_10, SKUS, AS_OF))
        assert values["price.b300.together.preemptible"] == 4.99
        assert values["price.b300.together.ondemand"] == 9.99

    def test_the_wrong_table_is_never_read(self):
        """The dedicated-inference table lists H100 at $5.49; it is not on-demand."""
        values = _values(g.parse_together(TOGETHER_2026_10, SKUS, AS_OF))
        assert 5.49 not in values.values()

    def test_a_non_monotonic_curve_is_rejected_not_stored(self):
        html = TOGETHER_2026_08.replace("$3.45", "$4.45")  # 31-90 above 7-30
        rows = g.parse_together(html, SKUS, AS_OF)
        assert not [r for r in rows if r.metric_key.startswith("price.h100.together.")
                    and r.value is not None]
        failure = [r for r in rows if r.metric_key == "price.h100.together.term_check"]
        assert failure and failure[0].value is None and "monotonic" in failure[0].error

    def test_the_layout_fingerprint_changes_with_the_header(self):
        new = [r for r in g.parse_together(TOGETHER_2026_10, SKUS, AS_OF)
               if r.metric_key == "layout.together"][0]
        old = [r for r in g.parse_together(TOGETHER_2026_08, SKUS, AS_OF)
               if r.metric_key == "layout.together"][0]
        assert new.value != old.value
        assert "Preemptible" in new.meta["signature"]

    def test_missing_table_returns_nothing(self):
        assert g.parse_together("<html><p>redesigned</p></html>", SKUS, AS_OF) == []


class TestTermStructure:
    @pytest.mark.parametrize("prices,ok", [
        ({"ondemand": 3.99, "commit_7_30d": 3.69, "commit_91_180d": 3.19}, True),
        ({"ondemand": 1.99, "commit_7_30d": 3.99}, False),   # the September slip
        ({"preemptible": 4.0, "ondemand": 3.99}, False),
        ({"ondemand": 3.99, "commit_7_30d": 3.99}, True),    # flat is allowed
    ])
    def test_violation(self, prices, ok):
        assert (g.term_structure_violation(prices) is None) is ok


def _nebius_block(title: str, price_header: str, rows: list[tuple[str, str]]) -> str:
    def cell(text):
        return f"<div><div><p>{text}</p></div></div>"
    body = "".join(
        "<div>" + cell(f"NVIDIA {label}") + cell("16") + cell("200") + cell(price) + "</div>"
        for label, price in rows)
    return (f"<div><h2><span>{title}</span></h2></div><div>"
            + cell("Item") + cell("vCPUs") + cell("RAM, GB") + cell(price_header)
            + f"</div>{body}")


NEBIUS_SPLIT = (
    _nebius_block("NVIDIA GPU Instances", "GPU-hour",
                  [("GB300 NVL72", "Contact us"), ("HGX B200", "$8.50"), ("HGX H100", "$4.50")])
    + _nebius_block("Preemptible NVIDIA GPU Instances", "Spot price, GPU-hour*",
                    [("HGX B200", "from $0.99"), ("HGX H100", "from $0.79")])
    + "<div><h2>CPU-only instances</h2></div>"
)

NEBIUS_COMBINED = (
    "<table><tr><th>Item</th><th>vCPUs</th><th>RAM, GB</th>"
    "<th>Preemptible, GPU-hour</th><th>On-demand, GPU-hour</th></tr>"
    "<tr><td>NVIDIA HGX H100</td><td>16</td><td>200</td><td>$2.15</td><td>$3.85</td></tr>"
    "</table>"
)


class TestNebius:
    def test_split_layout_reads_on_demand(self):
        values = _values(g.parse_nebius(NEBIUS_SPLIT, SKUS, AS_OF))
        assert values["price.h100.nebius.ondemand"] == 4.50
        assert values["price.b200.nebius.ondemand"] == 8.50

    def test_a_spot_floor_is_not_stored_as_a_preemptible_price(self):
        values = _values(g.parse_nebius(NEBIUS_SPLIT, SKUS, AS_OF))
        assert values["price.h100.nebius.spot_from"] == 0.79
        assert "price.h100.nebius.preemptible" not in values

    def test_combined_layout_is_still_understood(self):
        values = _values(g.parse_nebius(NEBIUS_COMBINED, SKUS, AS_OF))
        assert values["price.h100.nebius.ondemand"] == 3.85
        assert values["price.h100.nebius.preemptible"] == 2.15

    def test_an_unknown_layout_returns_nothing(self):
        assert g.parse_nebius("<div>Prices</div>", SKUS, AS_OF) == []
