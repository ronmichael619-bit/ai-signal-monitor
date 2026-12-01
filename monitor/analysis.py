"""The weekly analysis: a fact pack for a model to read, and a guard on what it writes.

The rules in signals/states answer "is today unusual?". They cannot connect a
three-month trend, or say why prices rise while the stocks that sell them
fall. A language model can -- and can also state a number it never saw.

So the work is split:

  build_facts()   deterministic. Every number the analysis may use, already
                  computed, rounded and tagged, with its trend over 7, 28 and
                  84 days. Written to output/analysis/facts_<date>.json.
  check_text()    every number in the written analysis must appear in the
                  pack (within rounding), or the analysis is not published.
  render_html()   the checked text as an RTL page beside the dashboard.

The model never decides a state and never triggers an alert; its text is
labelled as interpretation. The pack is saved next to each analysis, so a
reading can be audited against what was known when it was written.
"""

from __future__ import annotations

import html
import json
import re
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

from monitor import db

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "output" / "analysis"
WINDOWS = (7, 28, 84)
Point = tuple[str, float]

#: Numbers an analysis may use without the pack: window and term lengths.
STRUCTURAL_NUMBERS = {3, 7, 20, 28, 30, 31, 60, 84, 90, 91, 180}

LIMITATIONS_HE = [
    "מדגם ולא מפקד: מחירונים ציבוריים ושוק חופשי קטן (Vast). חוזים ארגוניים וקיבולת שמורה אינם נראים.",
    "נפח הטוקנים הוא של OpenRouter בלבד — נתב שמשרת בעיקר מפתחים, לא את סך השוק.",
    "ציר המחיר בנוי ממחירונים: הוא זז במדרגות, כשספק מפרסם מחיר חדש, ולא מגיב להידוק יומי.",
    "ההיסטוריה קצרה (מאוגוסט 2026) ואין השלמה לאחור; עד דצמבר 2026 האיסוף רץ על מחשב ביתי, וימים שבהם היה כבוי חסרים.",
    "המניות הן הקשר בלבד, לא חלק מהקביעה של המצב.",
]


def _upto(points: Sequence[Point], day: date) -> list[Point]:
    return [p for p in points if p[0] <= day.isoformat()]


def value_at(points: Sequence[Point], day: date, tolerance_days: int = 4) -> Point | None:
    """The latest reading on or before `day`, if it is at most `tolerance_days` old."""
    usable = _upto(points, day)
    if not usable:
        return None
    d, v = usable[-1]
    return (d, v) if (day - date.fromisoformat(d)).days <= tolerance_days else None


def rolling(points: Sequence[Point], window: int, how: Callable[[list[float]], float]) -> list[Point]:
    """Each day's value replaced by `how` over the readings of the last `window` days."""
    out: list[Point] = []
    for i, (d, _v) in enumerate(points):
        day = date.fromisoformat(d)
        recent = [v for dd, v in points[: i + 1] if (day - date.fromisoformat(dd)).days < window]
        out.append((d, how(recent)))
    return out


def _round(v: float | None, places: int) -> float | None:
    return None if v is None else round(v, places)


def trend(points: Sequence[Point], as_of: date, places: int = 2,
          change: str = "pct") -> dict[str, Any] | None:
    """Now, and 7/28/84 days ago, with changes. None if there is no current value.

    `change="pct"` gives percent changes; `"abs"` gives the difference in the
    metric's own units -- for values that cross zero (a basket minus NVDA, in
    points), where a percent change is meaningless.
    """
    now = value_at(points, as_of)
    if now is None:
        return None
    out: dict[str, Any] = {"now": _round(now[1], places), "date": now[0]}
    for w in WINDOWS:
        then = value_at(points, as_of - timedelta(days=w))
        out[f"d{w}"] = _round(then[1], places) if then else None
        if change == "abs":
            out[f"chg{w}"] = _round(now[1] - then[1], places) if then else None
        else:
            out[f"chg{w}_pct"] = (round((now[1] / then[1] - 1) * 100, 1)
                                  if then and then[1] else None)
    return out


def _metric_specs(conn, cfg: dict, as_of: date) -> list[dict[str, Any]]:
    from monitor import signals as sig

    def sigs(key: str, scale: float = 1.0) -> list[Point]:
        return [(d, v * scale) for d, v in db.signal_series(conn, key, as_of)]

    tokens = sig.token_panel(conn, cfg, until=as_of)["points"]
    specs = []
    for sku in ("h100", "h200", "b200"):
        specs.append({
            "key": f"price_index_{sku}", "label_he": f"מדד מחירון {sku.upper()} (ניאו-קלאוד, משורשר)",
            "unit": "$ לשעת GPU", "tag": "estimate",
            "meaning_he": "עולה = ספקים מפרסמים מחירים גבוהים יותר",
            "points": sig.price_index_series(conn, cfg, sku, until=as_of)})
    specs += [
        {"key": "vast_price_h100", "label_he": "מחיר H100 בשוק החופשי Vast (חציון 7 ימים)",
         "unit": "$ לשעת GPU", "tag": "proxy", "meaning_he": "הקשר בלבד; לא מזין את ציר המחיר",
         "points": sig.marketplace_series(conn, cfg, "h100", until=as_of)},
        {"key": "vast_offers_h100", "label_he": "הצעות H100 פנויות ב-Vast (חציון 7 ימים)",
         "unit": "הצעות", "tag": "fact", "places": 0,
         "meaning_he": "יורד = פחות קיבולת פנויה, כלומר יותר מחסור",
         "points": rolling(db.daily_series(conn, "availability.h100.vast.listings", as_of), 7,
                           statistics.median)},
        {"key": "availability_index_h100", "label_he": "מדד נדירות קיבולת H100 (0 שפע – 100 נדיר)",
         "unit": "נקודות", "tag": "proxy", "places": 1,
         "meaning_he": "עולה = קיבולת נדירה יותר", "points": sigs("availability_index.h100")},
        {"key": "tokens_trillion_per_day", "label_he": "טוקני פלט ביום ב-OpenRouter (ממוצע 7 ימים)",
         "unit": "טריליון", "tag": "fact",
         "meaning_he": "עולה = יותר שימוש בפועל",
         "points": rolling([(d, v / 1e12) for d, v in tokens], 7, statistics.fmean)},
        {"key": "token_price_weighted", "label_he": "מחיר ממוצע לטוקן פלט, משוקלל לפי נפח",
         "unit": "$ למיליון טוקנים", "tag": "estimate",
         "meaning_he": "יורד = כל דולר קונה יותר מחשוב", "points": sigs("token_price_weighted")},
        {"key": "implied_revenue_musd_per_day", "label_he": "הכנסה גלומה מטוקנים ב-OpenRouter",
         "unit": "מיליון $ ביום", "tag": "estimate",
         "meaning_he": "נפח כפול מחירון; נפח עולה וזה יורד = שחיקת מרווחים",
         "points": sigs("implied_token_revenue", 1e-6)},
    ]
    for sku in ("h100", "h200", "b200", "b300"):
        specs.append({
            "key": f"spread_ondemand_over_31_90d_{sku}",
            "label_he": f"פרמיית מיידיות {sku.upper()}: מחיר מיידי חלקי מחויבות 31-90 יום (Together)",
            "unit": "יחס", "tag": "estimate",
            "meaning_he": "מתרחב = משלמים יותר כדי לא להתחייב; סימן לביקוש מתהדק",
            "points": sigs(f"spread_spot_vs_reserved.{sku}")})
    for new, old in (("b200", "h100"), ("b300", "h200")):
        specs.append({
            "key": f"newgen_{new}_over_{old}", "label_he": f"{new.upper()} חלקי {old.upper()} אצל אותם ספקים",
            "unit": "יחס", "tag": "estimate",
            "meaning_he": "יורד = חולשה בדור החדש (שחיקת הישן היא ברירת המחדל)",
            "points": sigs(f"spread_newgen_vs_oldgen.{new}_over_{old}")})
    for sku in ("h100", "h200", "b200", "b300"):
        specs.append({
            "key": f"nebius_spot_{sku}",
            "label_he": f"מחיר spot של {sku.upper()} ב-Nebius (ממוצע האזורים, יום UTC)",
            "unit": "$ לשעת GPU", "tag": "fact",
            "meaning_he": "קיבולת פנויה שניתנת לקטיעה; יורד אל הרצפה = קיבולת עומדת, עולה = פחות עודף",
            "points": db.daily_series(conn, f"spot.{sku}.nebius.avg", as_of)})
        specs.append({
            "key": f"nebius_spot_floor_pct_{sku}",
            "label_he": f"אחוז השעות במחיר הרצפה, {sku.upper()} ב-Nebius (ממוצע 7 ימים)",
            "unit": "אחוז", "tag": "fact", "places": 0, "change": "abs",
            "meaning_he": "עולה = יותר קיבולת עומדת; עלייה שנמשכת חודשיים בכמה אזורים = אזהרת עודף היצע",
            "points": rolling([(d, v * 100) for d, v in
                               db.daily_series(conn, f"spot.{sku}.nebius.floor_share", as_of)],
                              7, statistics.fmean)})
    specs.append({"key": "physical_minus_nvda_20d_pp", "label_he": "סל התשתית הפיזית פחות NVDA, 20 מסחרים",
                  "unit": "נקודות אחוז", "tag": "estimate", "places": 1, "change": "abs",
                  "meaning_he": "שלילי = ספקי התשתית מפגרים אחרי נרטיב השבבים",
                  "points": sigs("basket_relative")})
    return specs


def _equities(conn, cfg: dict, as_of: date) -> dict[str, Any]:
    market = cfg.get("market") or {}
    out: dict[str, Any] = {"sessions": [20, 60], "groups": {}}
    for group in ("neocloud", "physical", "reference"):
        rows = {}
        for ticker in market.get(group) or []:
            closes = [v for _d, v in db.daily_series(
                conn, f"market.{ticker.lower().replace('-', '_')}.close", as_of)]
            rets = {}
            for n in (20, 60):
                if len(closes) > n and closes[-(n + 1)]:
                    rets[f"ret{n}_pct"] = round((closes[-1] / closes[-(n + 1)] - 1) * 100, 1)
            if rets:
                rows[ticker] = rets
        medians = {}
        for n in (20, 60):
            vals = [r[f"ret{n}_pct"] for r in rows.values() if f"ret{n}_pct" in r]
            if vals:
                medians[f"median_ret{n}_pct"] = round(statistics.median(vals), 1)
        out["groups"][group] = {"tickers": rows, **medians}
    last = db.daily_series(conn, "market.nvda.close", as_of)
    out["last_close_date"] = last[-1][0] if last else None
    return out


def _price_board(conn, cfg: dict, as_of: date) -> list[dict[str, Any]]:
    """Each provider's current published price per GPU and leg, and 28 days earlier.

    This is the table a daily brief would otherwise collect by hand from nine
    pricing pages. A price older than 4 days is not current and is left out.
    """
    providers = (cfg.get("gpu") or {}).get("providers") or {}
    keys = [r[0] for r in conn.execute(
        "SELECT DISTINCT metric_key FROM metrics_daily WHERE metric_key LIKE 'price.%.%.%'"
        " AND value IS NOT NULL AND date BETWEEN ? AND ?",
        ((as_of - timedelta(days=4)).isoformat(), as_of.isoformat()))]
    rows = []
    for key in sorted(keys):
        _, sku, provider, leg = key.split(".", 3)
        points = db.daily_series(conn, key, as_of)
        now = value_at(points, as_of)
        if now is None:
            continue
        then = value_at(points, as_of - timedelta(days=28))
        spec = providers.get(provider) or {}
        rows.append({
            "provider": provider, "tier": spec.get("kind") or spec.get("tier"),
            "sku": sku.upper(), "leg": leg, "now": round(now[1], 2), "date": now[0],
            "d28": round(then[1], 2) if then else None,
            "chg28_pct": round((now[1] / then[1] - 1) * 100, 1) if then and then[1] else None,
        })
    return rows


def _nebius_spot_regions(conn, as_of: date) -> list[dict[str, Any]]:
    """The latest complete day of Nebius spot per GPU and region, with floor hours."""
    keys = [r[0] for r in conn.execute(
        "SELECT DISTINCT metric_key FROM metrics_daily WHERE metric_key LIKE 'spot.%.nebius.%'"
        " AND value IS NOT NULL AND date BETWEEN ? AND ?",
        ((as_of - timedelta(days=4)).isoformat(), as_of.isoformat()))]
    rows = []
    for key in sorted(keys):
        parts = key.split(".")
        if len(parts) != 4 or parts[3] in ("avg", "floor_share"):
            continue
        now = value_at(db.daily_series(conn, key, as_of), as_of)
        if now is None:
            continue
        floor = value_at(db.daily_series(conn, key + ".floor_hours", as_of), as_of)
        rows.append({"gpu": parts[1].upper(), "region": parts[3], "date": now[0],
                     "avg": round(now[1], 2),
                     "floor_hours": int(floor[1]) if floor and floor[0] == now[0] else None})
    return rows


def build_facts(conn, cfg: dict, as_of: date) -> dict[str, Any]:
    """Everything the analysis may say, as numbers already checked by code."""
    from monitor import quality
    from monitor.alerts import AXIS_HE, DIR_HE, STATE_HE

    metrics = []
    for spec in _metric_specs(conn, cfg, as_of):
        t = trend(spec["points"], as_of, spec.get("places", 2), spec.get("change", "pct"))
        metrics.append({k: v for k, v in spec.items() if k not in ("points", "places", "change")}
                       | ({"trend": t} if t else {"trend": None, "note": "אין ערך עדכני"}))

    state = db.state_on(conn, as_of)
    state_out = None
    if state:
        axes = json.loads(state["axes"] or "{}")
        state_out = {
            "candidate": state["candidate"], "label_he": STATE_HE.get(state["candidate"]),
            "confirmed": state["confirmed"], "days_in_state": state["days_in_state"],
            "axes": {name: {"label_he": AXIS_HE.get(name), "direction": a.get("direction"),
                            "direction_he": DIR_HE.get(a.get("direction")), "usable": a.get("usable")}
                     for name, a in axes.items()},
        }

    repricings = []
    for back in range(28):
        day = as_of - timedelta(days=back)
        for r in quality.repricings(conn, cfg, day, 5.0):
            if r["leg"] in ("ondemand", "commit_31_90d"):
                repricings.append({"date": day.isoformat(), "provider": r["provider"],
                                   "sku": r["sku"].upper(), "leg": r["leg"],
                                   "before": round(r["before"], 2), "after": round(r["after"], 2),
                                   "pct": round(r["pct"], 1)})
    repricings.sort(key=lambda r: (r["date"], abs(r["pct"])), reverse=True)

    issues = {"error": [], "warning": [], "info": []}
    for row in db.quality_issues_on(conn, as_of):
        issues.setdefault(row["severity"], []).append(quality.describe(row))

    collected = {r["date"] for r in conn.execute(
        "SELECT DISTINCT date FROM metrics_daily WHERE metric_key LIKE 'price.%'"
        " AND value IS NOT NULL AND date BETWEEN ? AND ?",
        ((as_of - timedelta(days=27)).isoformat(), as_of.isoformat()))}
    first = conn.execute("SELECT MIN(date) d FROM metrics_daily WHERE metric_key LIKE 'price.%'"
                         ).fetchone()["d"]
    health = quality.provider_health(conn, cfg, as_of)

    return {
        "as_of": as_of.isoformat(),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "windows_days": list(WINDOWS),
        "coverage": {
            "first_day": first,
            "days_collected_last_7": sum(1 for d in collected
                                         if d > (as_of - timedelta(days=7)).isoformat()),
            "days_collected_last_28": len(collected),
            "providers_reporting_today": sum(1 for h in health if h["days_since_ok"] == 0),
            "providers_configured": len(health),
        },
        "state": state_out,
        "metrics": metrics,
        "repricings_last_28d": repricings[:25],
        "price_board": _price_board(conn, cfg, as_of),
        "nebius_spot_regions": _nebius_spot_regions(conn, as_of),
        "legs_he": quality.LEG_HE,
        "equities": _equities(conn, cfg, as_of),
        "quality": issues,
        "providers": [{"provider": h["provider"], "days_since_ok": h["days_since_ok"],
                       "days_since_price_change": h["days_since_change"]} for h in health],
        "limitations_he": LIMITATIONS_HE,
    }


def write_facts(facts: dict[str, Any], out_dir: Path = OUT_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"facts_{facts['as_of']}.json"
    path.write_text(json.dumps(facts, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The guard: every number in the text must come from the pack.
# ---------------------------------------------------------------------------

_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_ALNUM = re.compile(r"\b[A-Za-z][A-Za-z0-9_.\-]*\d[A-Za-z0-9_\-]*\b")  # H100, GB200, Opus-5
_NUMBER = re.compile(r"(?<![\w.])([-+−]?)(\$?)(\d+(?:,\d{3})*(?:\.\d+)?)(%?)")


def _pack_numbers(obj: Any, out: list[float]) -> list[float]:
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        out.append(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            _pack_numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _pack_numbers(v, out)
    return out


def check_text(text: str, facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Numbers in `text` that the fact pack does not support. Empty means clean.

    A number is supported if a pack value matches it within its written
    precision ("26%" matches -25.9 -- the sign may be carried by a word such
    as "ירידה"), or it is a window or term length. Dates must be written as
    YYYY-MM-DD; model names (H100, B200) are not numbers.
    """
    known = [abs(v) for v in _pack_numbers(facts, [])]
    cleaned = _ALNUM.sub(" ", _ISO_DATE.sub(" ", text))
    bad = []
    for m in _NUMBER.finditer(cleaned):
        sign, dollar, digits, pct = m.groups()
        value = abs(float(digits.replace(",", "")))
        places = len(digits.split(".")[1]) if "." in digits else 0
        tol = 0.5 * 10 ** -places
        if not dollar and not pct and value in STRUCTURAL_NUMBERS:
            continue
        if any(abs(value - k) <= max(tol, 0.006 * k) for k in known):
            continue
        start = max(0, m.start() - 30)
        bad.append({"number": m.group(0), "context": cleaned[start: m.end() + 30].strip()})
    return bad


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_LATIN_RUN = re.compile(r"[A-Za-z0-9$%][A-Za-z0-9$%.,+\-/:()×]*[A-Za-z0-9$%)]|[A-Za-z0-9$%]")


def _inline(text: str) -> str:
    """Escape a line and isolate its Latin and numeric runs, so bidi cannot move them."""
    out, pos = [], 0
    for m in _LATIN_RUN.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        out.append(f"<bdi>{html.escape(m.group(0))}</bdi>")
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", "".join(out))


def render_html(markdown: str, facts: dict[str, Any], checked: bool) -> str:
    from monitor.dashboard import CSS

    blocks: list[str] = []
    bullets: list[str] = []
    para: list[str] = []

    def flush():
        if bullets:
            blocks.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()
        if para:
            blocks.append("<p>" + " ".join(para) + "</p>")
            para.clear()

    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("### "):
            flush(); blocks.append(f"<h3>{_inline(line[4:])}</h3>")
        elif line.startswith("## "):
            flush(); blocks.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("# "):
            flush(); blocks.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line[:2] in ("- ", "* "):
            if para:
                flush()
            bullets.append(_inline(line[2:]))
        else:
            if bullets:
                flush()
            para.append(_inline(line))
    flush()

    badge = ("כל מספר בטקסט נבדק אוטומטית מול חבילת העובדות" if checked
             else "הטקסט לא עבר את בדיקת המספרים")
    return f"""<!DOCTYPE html>
<html dir="rtl" lang="he">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ניתוח שבועי — מוניטור AI — {html.escape(facts['as_of'])}</title>
<link href="https://fonts.googleapis.com/css2?family=Frank+Ruhl+Libre:wght@500;800&family=Heebo:wght@400;600;800&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}
bdi{{unicode-bidi:isolate}} li{{margin-block:.35em}} .wrap{{max-width:820px}}
.interp{{border:1px solid var(--manual); border-radius:8px; padding:10px 12px; margin-block:12px;
  background:color-mix(in srgb,var(--manual) 8%,var(--surface)); font-size:.9rem}}
</style>
</head>
<body>
<div class="wrap">
<div class="interp">פרשנות של מודל שפה (Claude), לא קביעה של המערכת: המצבים וההתראות נקבעים רק בקוד.
מבוסס על חבילת העובדות מ-<bdi>{html.escape(facts['as_of'])}</bdi> · {html.escape(badge)}.
המסמך אינו ייעוץ השקעות.</div>
{"".join(blocks)}
<footer>חבילת העובדות שעליה מבוסס הניתוח: <bdi>output/analysis/facts_{html.escape(facts['as_of'])}.json</bdi></footer>
</div>
</body>
</html>
"""


def publish(markdown_path: Path, facts_path: Path, cfg: dict) -> tuple[list[dict], list[Path]]:
    """Check the analysis; if clean, render it and copy it beside the dashboard."""
    import os
    import shutil

    facts = json.loads(facts_path.read_text(encoding="utf-8"))
    text = markdown_path.read_text(encoding="utf-8")
    problems = check_text(text, facts)
    if problems:
        return problems, []
    page = render_html(text, facts, checked=True)
    out = markdown_path.with_suffix(".html")
    out.write_text(page, encoding="utf-8")
    written = [out]
    report_cfg = cfg.get("report") or {}
    if report_cfg.get("publish", True) is not False:
        target = Path(report_cfg.get("publish_dir") or
                      Path(os.path.expanduser("~")) / "Desktop" / "מוניטור AI")
        try:
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(out, target / "ניתוח שבועי.html")
            written.append(target / "ניתוח שבועי.html")
        except OSError:
            pass
    return [], written
