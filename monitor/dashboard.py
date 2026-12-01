"""Hebrew RTL dashboard.

Per the SPEC: dir="rtl", logical CSS properties throughout, LTR isolation for
every ticker/number/English term, numeric cells right-aligned with tabular
figures, and a distinct colour per epistemic tag.

The rule that shapes everything here: a missing value renders as a visible gap
carrying its failure reason. Never a flat line, never a filled value.
"""

from __future__ import annotations

import html
import json
import logging
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from monitor import db
from monitor.alerts import AXIS_HE, DIR_HE, READING_HE, STATE_HE
from monitor.hebrew import reason as he_reason

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

TAG_HE = {"fact": "עובדה", "proxy": "פרוקסי", "estimate": "הערכה", "manual": "ידני"}
TAG_DESC = {
    "fact": "מספר שפורסם, נצפה ישירות",
    "proxy": "מודד משהו סמוך למה שרצינו",
    "estimate": "נגזר או חושב על ידי הכלי",
    "manual": "הוזן ידנית ממסמך",
}

SIGNAL_HE = {
    "spread_spot_vs_reserved": "מרווח מיידי מול מחויבות",
    "spread_newgen_vs_oldgen": "מרווח דור חדש מול ישן",
    "availability_index": "מדד נדירות קיבולת",
    "token_volume_normalized": "נפח טוקנים מנורמל",
    "implied_token_revenue": "הכנסת טוקנים גלומה",
    "token_price_weighted": "מחיר טוקן משוקלל",
    "residual_gap": "פער ערך שיורי",
    "basket_relative": "סל פיזי מול NVDA",
}

SIGNAL_NOTE = {
    "spread_spot_vs_reserved": "מעל 1 = מיידיות יקרה ממחויבות. התרחבות מסמנת ביקוש מתהדק.",
    "spread_newgen_vs_oldgen": "שחיקת דור ישן היא ברירת המחדל וחסרת מידע; חולשה בדור חדש היא הסיגנל.",
    "availability_index": "0 = קיבולת בשפע, 100 = נדירה. ספירה אמיתית אחת בתוספת מחסור שנחשף במחיר.",
    "token_volume_normalized": "סך טוקני הפלט שהוגשו. שינוי שנובע ממודל בודד מסומן כהסטת תמהיל.",
    "implied_token_revenue": "נפח כפול מחירון. נפח עולה בעוד זה יורד = שחיקת מרווחים.",
    "token_price_weighted": "הכנסה גלומה חלקי הנפח שהיא מכסה: המחיר הממוצע של טוקן פלט שהוגש בפועל.",
    "residual_gap": "מתחת ל-1 = החומרה נמכרת מתחת לערכה בספרים. הזנה ידנית בלבד.",
    "basket_relative": "שלילי = ספקי התשתית הפיזית מפגרים אחרי נרטיב השבבים.",
}


#: How each signal's value reads: (decimals, prefix, suffix). A bare -6.5554 on
#: a card is a number nobody can interpret; "-6.6 נ״א" is a reading.
SIGNAL_UNITS: dict[str, tuple[int, str, str]] = {
    "spread_spot_vs_reserved": (2, "", "×"),
    "spread_newgen_vs_oldgen": (2, "", "×"),
    "availability_index": (0, "", " / 100"),
    "token_volume_normalized": (2, "", " טוקנים ביום"),
    "implied_token_revenue": (2, "$", " ליום"),
    "token_price_weighted": (2, "$", " למיליון טוקנים"),
    "residual_gap": (2, "", "×"),
    "basket_relative": (1, "", " נ״א"),
}


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def ltr(value: Any) -> str:
    """Isolate a Latin or numeric run so bidi cannot drag it out of place."""
    return f'<span dir="ltr">{esc(value)}</span>'


def _inputs(row) -> dict:
    try:
        return json.loads(row["inputs"] or "{}")
    except (TypeError, json.JSONDecodeError, IndexError, KeyError):
        return {}


def num(value: float | None, decimals: int = 2, suffix: str = "", prefix: str = "") -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return '<span class="gap">—</span>'
    if prefix:
        return num(value, decimals, suffix).replace(
            '<span class="num">', f'<span class="num">{esc(prefix)}', 1)
    if abs(value) >= 1e12:
        text = f"{value / 1e12:,.2f}T"
    elif abs(value) >= 1e9:
        text = f"{value / 1e9:,.2f}B"
    elif abs(value) >= 1e6:
        text = f"{value / 1e6:,.2f}M"
    else:
        text = f"{value:,.{decimals}f}"
    return f'<span class="num">{esc(text)}{esc(suffix)}</span>'


def signed(value: float | None, decimals: int = 1, suffix: str = "%") -> str:
    if value is None:
        return '<span class="gap">—</span>'
    cls = "num pos" if value > 0 else ("num neg" if value < 0 else "num")
    return f'<span class="{cls}">{value:+,.{decimals}f}{esc(suffix)}</span>'


def tag_chip(tag: str) -> str:
    return f'<span class="tag {esc(tag)}" title="{esc(TAG_DESC.get(tag, ""))}">{esc(TAG_HE.get(tag, tag))}</span>'


def gap(reason: str) -> str:
    return f'<span class="gap" title="{esc(he_reason(reason))}">— אין נתון</span>'


def sparkline(points: Sequence[tuple[str, float]], width: int = 150, height: int = 32,
              gap_days: int = 4) -> str:
    """Hand-drawn SVG. Missing periods break the path rather than being bridged,
    because a straight line across a gap asserts data we never had."""
    clean = [(d, v) for d, v in points if v is not None and math.isfinite(v)]
    if len(clean) < 2:
        return '<span class="gap spark-empty" title="אין מספיק היסטוריה">—</span>'

    dates = [date.fromisoformat(d[:10]) for d, _ in clean]
    values = [v for _, v in clean]
    span = max((dates[-1] - dates[0]).days, 1)
    lo, hi = min(values), max(values)
    rng = (hi - lo) or (abs(hi) or 1.0)
    pad = 3

    def x(d: date) -> float:
        return pad + (d - dates[0]).days / span * (width - 2 * pad)

    def y(v: float) -> float:
        return height - pad - (v - lo) / rng * (height - 2 * pad)

    segments: list[list[str]] = [[]]
    breaks: list[tuple[float, float]] = []
    for i, (d, v) in enumerate(zip(dates, values)):
        if i and (d - dates[i - 1]).days > gap_days:
            breaks.append((x(dates[i - 1]), x(d)))
            segments.append([])
        segments[-1].append(f"{x(d):.1f},{y(v):.1f}")

    stroke = "var(--pos)" if values[-1] >= values[0] else "var(--neg)"
    paths = "".join(
        f'<polyline points="{" ".join(s)}" fill="none" stroke="{stroke}" stroke-width="1.6"'
        f' stroke-linejoin="round" stroke-linecap="round"/>'
        for s in segments if len(s) >= 2
    )
    dots = "".join(
        f'<circle cx="{(a + b) / 2:.1f}" cy="{height / 2:.1f}" r="1" fill="var(--muted)"/>'
        for a, b in breaks
    )
    title = f"{clean[0][0]} → {clean[-1][0]} · {len(clean)} תצפיות"
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}"'
            f' height="{height}" role="img" aria-label="{esc(title)}">'
            f"<title>{esc(title)}</title>{paths}{dots}"
            f'<circle cx="{x(dates[-1]):.1f}" cy="{y(values[-1]):.1f}" r="2" fill="{stroke}"/></svg>')


CSS = """
:root {
  --bg:#0d1117; --surface:#161b22; --surface2:#1c2230; --border:#30363d;
  --text:#e6edf3; --muted:#9da7b3; --accent:#58a6ff;
  --fact:#3fb950; --proxy:#58a6ff; --estimate:#d29922; --manual:#a371f7;
  --pos:#3fb950; --neg:#f85149; --warn:#f85149;
}
*{box-sizing:border-box}
body{
  margin:0; direction:rtl; text-align:start; background:var(--bg); color:var(--text);
  font-family:"Heebo","Segoe UI","Arial Hebrew",Arial,system-ui,sans-serif;
  font-size:16px; line-height:1.75;
}
.wrap{max-width:1080px; margin-inline:auto; padding-block:40px; padding-inline:20px}
h1{font-family:"Frank Ruhl Libre",Georgia,serif; font-size:2rem; font-weight:800; margin-block-end:.1em}
h2{
  font-family:"Frank Ruhl Libre",Georgia,serif; font-size:1.35rem; margin-block:2.2em .7em;
  padding-inline-start:12px; border-inline-start:4px solid var(--accent);
}
h3{font-size:1.02rem; color:var(--muted); margin-block:1.6em .5em}
p{margin-block:.7em}
.muted{color:var(--muted); font-size:.92rem}
a{color:var(--accent); text-decoration:none}
a:hover{text-decoration:underline}
[dir="ltr"]{unicode-bidi:isolate}
.num{
  direction:ltr; unicode-bidi:isolate;
  font-family:"IBM Plex Mono",Consolas,ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.num.pos{color:var(--pos)} .num.neg{color:var(--neg)}
.gap{color:var(--muted); font-style:italic; cursor:help}

/* State banner */
.state{
  border:1px solid var(--border); border-radius:12px; padding:18px;
  background:linear-gradient(180deg,var(--surface2),var(--surface)); margin-block:18px;
}
.state.confirmed{border-color:var(--accent)}
.state.warn{border-color:var(--warn)}
.state-name{font-family:"Frank Ruhl Libre",Georgia,serif; font-size:1.8rem; font-weight:800}
.state-meta{color:var(--muted); font-size:.9rem; margin-block-start:4px}
.state-reading{margin-block-start:10px}
.axes{display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:10px; margin-block-start:14px}
.axis{background:var(--bg); border:1px solid var(--border); border-radius:8px; padding-block:10px; padding-inline:12px}
.axis-name{font-size:.82rem; color:var(--muted)}
.axis-dir{font-size:1.15rem; font-weight:700; margin-block-start:2px}
.axis.unusable .axis-dir{color:var(--muted); font-weight:500; font-size:.95rem; font-style:italic}

/* Cards + tables */
.grid{display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px}
.card{background:var(--surface); border:1px solid var(--border); border-radius:10px; padding-block:12px; padding-inline:14px}
.card-head{display:flex; align-items:center; justify-content:space-between; gap:8px}
.card-title{font-size:.88rem; color:var(--muted); font-weight:600}
.card-value{font-size:1.5rem; font-weight:700; margin-block:6px 2px}
.card-foot{display:flex; align-items:center; justify-content:space-between; gap:8px; min-height:32px}
.note{font-size:.79rem; color:var(--muted); margin-block-start:6px}
.src{font-size:.74rem; color:var(--muted)}
.badge{font-size:.68rem; padding-block:1px; padding-inline:7px; border-radius:999px; background:var(--surface2); color:var(--estimate); white-space:nowrap; margin-inline-start:4px}
.badge.nosrc{color:var(--muted)}
.unit{font-size:.8rem; color:var(--muted); font-weight:400; margin-inline-start:4px}
td.stale{color:var(--muted); opacity:.75}
.stale-note{font-size:.68rem; font-family:"Heebo",sans-serif; direction:rtl}
ul.issues{padding-inline-start:1.2em} ul.issues li{margin-block:.35em}

.tag{font-size:.7rem; font-weight:600; padding-block:1px; padding-inline:8px; border-radius:999px; white-space:nowrap}
.tag.fact{color:var(--fact); background:color-mix(in srgb,var(--fact) 16%,transparent)}
.tag.proxy{color:var(--proxy); background:color-mix(in srgb,var(--proxy) 16%,transparent)}
.tag.estimate{color:var(--estimate); background:color-mix(in srgb,var(--estimate) 16%,transparent)}
.tag.manual{color:var(--manual); background:color-mix(in srgb,var(--manual) 16%,transparent)}

.table-scroll{overflow-x:auto}
table{width:100%; border-collapse:collapse; margin-block:1em; font-size:.9rem}
th,td{border:1px solid var(--border); padding-block:8px; padding-inline:10px; text-align:start}
th{background:var(--surface); font-weight:600; font-size:.84rem}
td.n,th.n{
  direction:ltr; unicode-bidi:isolate; text-align:end;
  font-family:"IBM Plex Mono",Consolas,ui-monospace,monospace; font-variant-numeric:tabular-nums;
}
.pill{font-size:.72rem; font-weight:600; padding-block:1px; padding-inline:8px; border-radius:999px; background:var(--surface2)}
.pill.ok{color:var(--fact)} .pill.failed{color:var(--neg)}
.pill.skipped{color:var(--muted)} .pill.partial{color:var(--estimate)}
.legend{display:flex; gap:10px; flex-wrap:wrap; margin-block:14px; font-size:.8rem; color:var(--muted); align-items:center}
.warnbox{border:1px solid var(--estimate); border-radius:8px; padding:12px; background:color-mix(in srgb,var(--estimate) 8%,var(--surface)); margin-block:14px}
footer{margin-block-start:3em; padding-block-start:1em; border-block-start:1px solid var(--border); color:var(--muted); font-size:.8rem}
@media(max-width:640px){body{font-size:15px}.grid,.axes{grid-template-columns:1fr}}
"""


def render_state(conn, cfg: dict, as_of: date) -> str:
    row = db.state_on(conn, as_of)
    if row is None:
        return ('<div class="state"><div class="state-name">אין הערכת מצב</div>'
                '<div class="state-meta">מכונת המצבים לא רצה עבור תאריך זה.</div></div>')

    candidate, confirmed = row["candidate"], row["confirmed"]
    shown = confirmed or candidate
    axes = json.loads(row["axes"] or "{}")
    css = "state confirmed" if confirmed else "state"
    if shown == "DEMAND_CRACK":
        css = "state warn"

    axis_html = []
    for name in ("price", "availability", "tokens"):
        axis = axes.get(name) or {}
        usable = axis.get("usable")
        if usable:
            body = esc(DIR_HE.get(axis.get("direction"), "—"))
        else:
            body = esc(he_reason(axis.get("reason")) or "אין נתון")
        axis_html.append(
            f'<div class="axis{"" if usable else " unusable"}">'
            f'<div class="axis-name">{esc(AXIS_HE[name])}</div>'
            f'<div class="axis-dir">{body}</div></div>'
        )

    status = (f"מאושר · {row['days_in_state']} ימים ברצף" if confirmed
              else f"מועמד · {row['days_in_state']} ימים ברצף · טרם אושר")
    return (
        f'<div class="{css}">'
        f'<div class="state-name">{esc(STATE_HE.get(shown, shown))}</div>'
        f'<div class="state-meta">{esc(status)} · ביטחון {row["confidence"]:.0%}</div>'
        f'<div class="state-reading">{esc(READING_HE.get(shown, ""))}</div>'
        f'<div class="axes">{"".join(axis_html)}</div></div>'
    )


def render_signals(conn, cfg: dict, as_of: date) -> str:
    rows = db.latest_signals(conn, as_of)
    if not rows:
        return "<section><h2>סיגנלים</h2><p class=\"muted\">לא חושבו סיגנלים.</p></section>"

    cards = []
    for row in rows:
        key = row["signal_key"]
        family = key.split(".")[0]
        title = SIGNAL_HE.get(family, family)
        suffix = key.split(".", 1)[1] if "." in key else ""
        if suffix:
            title += f" — {ltr(suffix.upper())}"

        inputs = _inputs(row)
        if row["value"] is None:
            value_html = gap(row["note"] or "אין נתון")
            spark = ""
        else:
            decimals, prefix, suffix = SIGNAL_UNITS.get(family, (2, "", ""))
            if family == "basket_relative":
                value_html = signed(row["value"], decimals, "")
            else:
                value_html = num(row["value"], decimals, "", prefix)
            value_html += f'<span class="unit">{esc(suffix)}</span>'
            spark = sparkline(db.signal_series(conn, key, as_of))

        # Three different situations, three different labels: a value still
        # earning its history, a value with no source at all, and a gap today.
        if row["value"] is not None:
            badge = ("" if row["history_sufficient"]
                     else '<span class="badge">INSUFFICIENT_HISTORY</span>')
        elif inputs.get("status") == "NO_SOURCE":
            badge = '<span class="badge nosrc" title="אף מקור אינו מפרסם נתון זה">אין מקור</span>'
        elif inputs.get("status") == "MANUAL_EMPTY":
            badge = '<span class="badge nosrc">אין רשומה ידנית</span>'
        else:
            badge = '<span class="badge nosrc">אין נתון היום</span>'
        if inputs.get("mix_shift"):
            badge += '<span class="badge" title="השינוי נובע ממודל בודד">הסטת תמהיל</span>'
        if inputs.get("dormant"):
            n = len(inputs["dormant"])
            label = "רכיב רדום אחד" if n == 1 else f"{n} רכיבים רדומים"
            badge += ('<span class="badge nosrc" title="רכיבים שלא זזו 30 יום ולכן הוצאו מהמדד: '
                      f'{esc(", ".join(inputs["dormant"]))}">{esc(label)}</span>')
        cards.append(
            '<div class="card">'
            f'<div class="card-head"><span class="card-title">{title}</span>'
            f'{tag_chip(row["tag"])}</div>'
            f'<div class="card-value">{value_html}</div>'
            f'<div class="card-foot">{spark}{badge}</div>'
            f'<div class="note">{esc(SIGNAL_NOTE.get(family, ""))}</div></div>'
        )
    return f'<section id="signals"><h2>סיגנלים</h2><div class="grid">{"".join(cards)}</div></section>'


def render_prices(conn, cfg: dict, as_of: date) -> str:
    """Per-SKU price table across providers, plus Together's commitment curve."""
    skus = list((cfg.get("gpu") or {}).get("skus") or {})
    providers = list((cfg.get("gpu") or {}).get("providers") or {})

    stale_after = int((cfg.get("history") or {}).get("staleness_days") or 4)

    def cell(key: str, missing: str) -> tuple[str, bool]:
        """A current value, a visibly stale one, or a gap -- never an old
        number dressed as today's. Nebius' September prices were shown as
        current for four weeks before this check existed."""
        series = db.daily_series(conn, key, as_of)
        if not series:
            return f'<td class="n">{gap(missing)}</td>', False
        day, value = series[-1]
        age = (as_of - date.fromisoformat(day)).days
        if age > stale_after:
            return (f'<td class="n stale" title="ערך ישן: נקרא לאחרונה ב-{esc(day)} ({age} ימים)">'
                    f'{num(value, 2)}<div class="stale-note">ישן מאז {ltr(day[5:])}</div></td>'), True
        return f'<td class="n">{num(value, 2)}</td>', True

    header = "".join(f'<th class="n">{ltr(p)}</th>' for p in providers)
    body = []
    for sku in skus:
        cells = [cell(f"price.{sku}.{provider}.ondemand", "לא דווח")[0] for provider in providers]
        body.append(f'<tr><td>{ltr(sku.upper())}</td>{"".join(cells)}</tr>')

    curve_rows = []
    terms = [("preemptible", "ניתן לקטיעה"), ("ondemand", "מיידי"), ("commit_7_30d", "עד 30 יום"),
             ("commit_31_90d", "31-90 יום"), ("commit_91_180d", "91-180 יום"),
             ("commit_91d_plus", "91+ יום")]

    def current(term_key: str) -> bool:
        for sku in skus:
            series = db.daily_series(conn, f"price.{sku}.together.{term_key}", as_of)
            if series and (as_of - date.fromisoformat(series[-1][0])).days <= stale_after:
                return True
        return False

    # A term Together no longer publishes (91-180 days, since 2026-11-11) is
    # dropped from the table rather than shown as a column of stale numbers.
    terms = [t for t in terms if current(t[0])]
    for sku in skus:
        cells, any_value = [], False
        for term_key, _label in terms:
            html_cell, has = cell(f"price.{sku}.together.{term_key}", "לא פורסם")
            cells.append(html_cell)
            any_value = any_value or has
        if any_value:
            curve_rows.append(f'<tr><td>{ltr(sku.upper())}</td>{"".join(cells)}</tr>')

    from monitor import signals as sig

    index_rows = sig.price_index_series(conn, cfg, "h100", until=as_of, with_meta=True)
    index_note = ""
    if index_rows:
        d, level, meta = index_rows[-1]
        index_note = (
            f'<p class="muted">מדד המחיר שמזין את ציר המחיר: {num(level, 2, "", "$")} '
            f'ל-{ltr("H100")} ({ltr(d)}), משורשר דרך {ltr(len(meta.get("linked") or []))} מחירוני '
            "ניאו-קלאוד שדיווחו גם בקריאה הקודמת. ספק שנופל או מצטרף משנה את מי שנכלל בממוצע, "
            "לא את רמת המדד. השוק החופשי של Vast לא נכלל במדד: המחיר שלו קופץ כל יום לפי "
            "ההצעות שבמקרה מוצעות, והוא כבר מזין את ציר הזמינות.</p>"
        )
        market = sig.marketplace_series(conn, cfg, "h100", until=as_of)
        if market:
            index_note += (
                f'<p class="muted">להקשר בלבד — מחיר H100 בשוק החופשי (Vast, חציון 7 ימים): '
                f'{num(market[-1][1], 2, "", "$")} לשעה.</p>'
            )

    curve_html = ""
    if curve_rows:
        curve_header = "".join(f'<th class="n">{esc(label)}</th>' for _k, label in terms)
        curve_html = (
            "<h3>עקום מחויבות — <span dir=\"ltr\">Together AI</span></h3>"
            '<p class="muted">הקירוב הציבורי הקרוב ביותר לתעריף חידוש: מה עולה מחשוב '
            "ככל שמתחייבים לתקופה ארוכה יותר.</p>"
            f'<div class="table-scroll"><table><thead><tr><th>שבב</th>{curve_header}</tr></thead>'
            f'<tbody>{"".join(curve_rows)}</tbody></table></div>'
        )

    return (
        '<section id="prices"><h2>מחירי שכירות</h2>'
        '<p class="muted">דולר לשעת GPU, מנורמל לכל שבב בנפרד. ערך באפור הוא ערך ישן, '
        'עם תאריך הקריאה האחרונה.</p>'
        f'<div class="table-scroll"><table><thead><tr><th>שבב</th>{header}</tr></thead>'
        f'<tbody>{"".join(body)}</tbody></table></div>{index_note}{curve_html}</section>'
    )


SEVERITY_PILL = {"error": "failed", "warning": "partial", "info": "skipped"}


def render_quality(conn, cfg: dict, as_of: date) -> str:
    """Which sources are alive, which pages changed, which invariants broke."""
    from monitor import quality

    issues = db.quality_issues_on(conn, as_of)
    sev_he = {"error": "שגיאה", "warning": "אזהרה", "info": "מידע"}
    items = "".join(
        f'<li><span class="pill {SEVERITY_PILL.get(r["severity"], "partial")}">'
        f'{esc(sev_he.get(r["severity"], r["severity"]))}</span> {esc(quality.describe(r))}</li>'
        for r in issues
    ) or '<li class="muted">אין בעיות איכות פתוחות היום.</li>'

    rows = []
    for h in quality.provider_health(conn, cfg, as_of):
        if h["days_since_ok"] == 0:
            state = '<span class="pill ok">מדווח</span>'
        elif h["days_since_ok"] is None:
            state = '<span class="pill failed">לא דיווח מעולם</span>'
        else:
            state = f'<span class="pill failed">שקט {esc(h["days_since_ok"])} ימים</span>'
        layout = h["layout_changed"]
        unchanged = (num(h["days_since_change"], 0)
                     if h["days_since_change"] is not None else "—")
        rows.append(
            f'<tr><td>{ltr(h["provider"])}</td><td>{state}</td>'
            f'<td class="n">{ltr(h["last_ok"] or "—")}</td>'
            f'<td class="n">{unchanged}</td>'
            f'<td class="n">{ltr(layout["day"]) if layout else "—"}</td>'
            f'<td class="muted">{esc(he_reason(h["last_error"]) if h["last_error"] else "")}</td></tr>'
        )
    return (
        '<section id="quality"><h2>בריאות הנתונים</h2>'
        f'<ul class="issues">{items}</ul>'
        '<p class="muted">"ימים ללא שינוי" הוא מספר הימים מאז שאחד ממחירי הספק זז. מחירון שלא '
        "משתנה אינו שגוי, אבל הוא גם אינו אות יומי.</p>"
        '<div class="table-scroll"><table><thead><tr><th>ספק</th><th>מצב</th><th>דיווח אחרון</th>'
        "<th>ימים ללא שינוי</th><th>שינוי מבנה דף</th><th>שגיאה אחרונה</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table></div></section>'
    )


def render_collectors(conn, statuses: dict[str, str]) -> str:
    rows = []
    status_he = {"ok": "תקין", "failed": "נכשל", "skipped": "דולג", "partial": "חלקי"}
    for row in db.last_runs(conn):
        rows.append(
            f'<tr><td>{ltr(row["collector"])}</td>'
            f'<td><span class="pill {esc(row["status"])}">'
            f'{esc(status_he.get(row["status"], row["status"]))}</span></td>'
            f'<td class="n">{num(row["rows"], 0)}</td>'
            f'<td class="n">{ltr((row["finished_at"] or "")[:16].replace("T", " "))}</td>'
            f'<td class="muted">{esc(he_reason(row["message"]))}</td></tr>'
        )
    return (
        '<section id="collectors"><h2>מצב איסוף הנתונים</h2>'
        '<p class="muted">מקור שנכשל או דולג מוצג כאן במפורש, כדי שערך חסר '
        "לא ייקרא בטעות כאפס.</p>"
        '<table><thead><tr><th>אוסף</th><th>מצב</th><th>שורות</th>'
        "<th>עודכן</th><th>הודעה</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table></section>'
    )


def render(conn, cfg: dict, as_of: date, statuses: dict[str, str] | None = None) -> list[Path]:
    statuses = statuses or {}
    out_dir = ROOT / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    min_obs = int((cfg.get("history") or {}).get("min_observations") or 60)
    signals_now = db.latest_signals(conn, as_of)
    # Only a signal that has a value can be "warming up"; one with no source
    # will never accumulate history and is labelled as such on its card.
    waiting = sum(1 for s in signals_now if s["value"] is not None and not s["history_sufficient"])
    with_value = sum(1 for s in signals_now if s["value"] is not None)

    # A monitor that stopped running looks identical to one reporting no
    # change. Say so at the top, before anything else is read.
    from monitor.alerts import collection_health

    health = collection_health(conn, as_of)
    stale = ""
    if health["status"] == "stale":
        stale = (
            f'<div class="warnbox" style="border-color:var(--warn)">'
            f'<strong>לא נאספו נתונים {ltr(health["days"])} ימים.</strong> '
            f'האיסוף האחרון היה ב-{ltr(health["last"])}. '
            "כל המספרים בדף הזה ישנים ואינם משקפים את המצב הנוכחי.</div>"
        )
    elif health["status"] == "gap":
        stale = (
            f'<div class="warnbox">'
            f'<strong>המספרים בדף הזה נאספו היום ועדכניים</strong>, '
            f'אך חסרים {ltr(health["days"])} ימים בהיסטוריה מאז '
            f'{ltr(health["last"])}. חישובי המגמה מבוססים על סדרה חסרה '
            "ולכן פחות אמינים.</div>"
        )

    warmup = ""
    if waiting:
        warmup = (
            f'<div class="warnbox">המערכת עדיין בתקופת חימום: {ltr(waiting)} מתוך '
            f'{ltr(with_value)} סיגנלים שיש להם ערך טרם צברו {ltr(min_obs)} תצפיות יומיות משלהם '
            "ולכן מסומנים <span dir=\"ltr\">INSUFFICIENT_HISTORY</span>. "
            "לאף מקור חינמי אין היסטוריה לאחור, ולכן הסדרה נבנית תצפית ביום. "
            "סיגנל כזה מוצג לצורך התמצאות בלבד ואינו מפעיל התראה.</div>"
        )

    legend = "".join(
        f"{tag_chip(t)}<span>{esc(TAG_DESC[t])}</span>"
        for t in ("fact", "proxy", "estimate", "manual")
    )

    sections = [
        stale,
        render_state(conn, cfg, as_of),
        warmup,
        render_signals(conn, cfg, as_of),
        render_prices(conn, cfg, as_of),
        render_quality(conn, cfg, as_of),
        render_collectors(conn, statuses),
    ]

    page = f"""<!DOCTYPE html>
<html dir="rtl" lang="he">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>מוניטור תשתיות AI — {esc(as_of.isoformat())}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Frank+Ruhl+Libre:wght@500;800&family=Heebo:wght@400;600;800&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<h1>מוניטור אותות תשתית AI</h1>
<p class="muted">נכון ל-{ltr(as_of.isoformat())} · הופק ב-{ltr(datetime.now().strftime('%Y-%m-%d %H:%M'))}</p>
<div class="legend">{legend}</div>
{"".join(sections)}
<footer>
כלי ניטור מקומי. ערך חסר מוצג כפער מפורש עם סיבת הכישלון, ואינו מוחלף בהשלמה או באפס.
מגבלות המערכת מתועדות ב-<span dir="ltr">docs/LIMITATIONS.md</span>. המסמך אינו ייעוץ השקעות.
</footer>
</div>
</body>
</html>
"""
    html_path = out_dir / "dashboard.html"
    html_path.write_text(page, encoding="utf-8")

    snapshot = {
        "as_of": as_of.isoformat(),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "state": dict(db.state_on(conn, as_of) or {}),
        "signals": [
            {"signal_key": r["signal_key"], "value": r["value"], "tag": r["tag"],
             "history_sufficient": bool(r["history_sufficient"]),
             "direction": r["direction"], "note": r["note"]}
            for r in signals_now
        ],
        "collectors": {r["collector"]: r["status"] for r in db.last_runs(conn)},
    }
    json_path = out_dir / f"snapshot_{as_of.isoformat()}.json"
    json_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str),
                         encoding="utf-8")
    return [html_path, json_path]
