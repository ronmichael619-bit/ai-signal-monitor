"""Two-tier alerting.

  digest  every day, always, even when nothing moved. Its job is to be boring
          and reliable, and to name every collector that failed.
  urgent  only on a confirmed state transition. Rate-limited, because a system
          that cries wolf gets ignored and then it protects nobody.

Both are written in Hebrew, since they are read rather than parsed. Code, logs
and CLI output stay English.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from typing import Any

from monitor import db, notify
from monitor.hebrew import reason as he_reason
from monitor.models import State
from monitor.states import READINGS

log = logging.getLogger(__name__)

STATE_HE: dict[str, str] = {
    "DEMAND_TIGHTENING": "ביקוש מתהדק",
    "TRAINING_SPIKE": "קפיצת אימון",
    "SUPPLY_WAVE": "גל היצע",
    "DEMAND_CRACK": "סדק בביקוש",
    "MARGIN_COMPRESSION": "שחיקת מרווחים",
    "NO_PATTERN": "אין צירוף מובהק",
    "UNDETERMINED": "לא ניתן להכרעה",
}

READING_HE: dict[str, str] = {
    "DEMAND_TIGHTENING": "מחירים עולים, הקיבולת נדירה יותר ונפח הטוקנים עולה — "
                         "האישור החיובי החזק ביותר שאפשר להפיק משלוש הסדרות.",
    "TRAINING_SPIKE": "מחירים עולים והקיבולת נדירה יותר, אך נפח הטוקנים שטוח: "
                      "הצריכה לא גדלה, ולכן זה נראה כמו ריצת אימון ולא כביקוש הסקה. "
                      "צפוי להתהפך.",
    "SUPPLY_WAVE": "מחירים יורדים והקיבולת זמינה יותר בעוד הנפח עולה: קיבולת חדשה נוחתת. "
                   "חיובי למוכרי טוקנים, שלילי למי שמשכיר קיבולת מיידית.",
    "DEMAND_CRACK": "מחירים יורדים, הקיבולת זמינה יותר, והנפח יורד יחד איתם. "
                    "זהו המצב היחיד שמצדיק פעולה בתיק.",
    "MARGIN_COMPRESSION": "מחירים יורדים בעוד הקיבולת נשארת נדירה והנפח עולה: "
                          "ספקים מתחרים במחיר על ביקוש שכבר קיים.",
    "NO_PATTERN": "שלושת הצירים תקפים, אבל הצירוף שלהם אינו אחד מחמשת הדפוסים המוגדרים. "
                  "אין היום מסקנה — וגם לא חסר נתון.",
    "UNDETERMINED": "לפחות ציר אחד חסר, לא עדכני, או ללא היסטוריה מספקת. "
                    "שני צירים אינם מספיקים כדי להבחין בין ירידת ביקוש לבין היצע שנוחת.",
}

AXIS_HE = {"price": "מחיר", "availability": "נדירות קיבולת", "tokens": "נפח טוקנים"}
DIR_HE = {"up": "עולה", "down": "יורד", "flat": "שטוח", "unknown": "לא ידוע"}


def _fmt(value: float | None, decimals: int = 2) -> str:
    if value is None:
        return "—"
    if abs(value) >= 1e9:
        return f"{value / 1e12:,.2f}T" if abs(value) >= 1e12 else f"{value / 1e9:,.2f}B"
    return f"{value:,.{decimals}f}"


def _signal_rows(conn, as_of: date) -> list[Any]:
    return db.latest_signals(conn, as_of)


def _change(conn, signal_key: str, as_of: date, days: int) -> float | None:
    points = db.signal_series(conn, signal_key)
    if len(points) < 2:
        return None
    current = [p for p in points if p[0] <= as_of.isoformat()]
    if not current:
        return None
    target = (as_of - timedelta(days=days)).isoformat()
    prior = [p for p in points if p[0] <= target]
    if not prior:
        return None
    start, end = prior[-1][1], current[-1][1]
    return (end - start) / abs(start) * 100 if start else None


#: Signals worth naming in a brief mail, in the order they matter, with the
#: short Hebrew label used in the one-line summaries.
BRIEF_SIGNALS: list[tuple[str, str]] = [
    ("spread_spot_vs_reserved.h100", "מרווח מיידי/מחויבות H100"),
    ("availability_index.h100", "נדירות קיבולת H100"),
    ("token_volume_normalized", "נפח טוקנים"),
    ("implied_token_revenue", "הכנסת טוקנים גלומה"),
    ("spread_newgen_vs_oldgen.b200_over_h100", "B200 מול H100"),
    ("basket_relative", "סל פיזי מול NVDA"),
]


def _warmup_days_left(conn, cfg: dict, as_of: date) -> int:
    """How many more daily runs before the first rolling signal is valid."""
    need = int((cfg.get("history") or {}).get("min_observations") or 60)
    have = conn.execute(
        "SELECT COUNT(DISTINCT date) c FROM metrics_daily"
        " WHERE metric_key LIKE 'price.%' AND value IS NOT NULL"
    ).fetchone()["c"]
    return max(0, need - have)


ARROW = {"up": "↑", "down": "↓", "flat": "↔", "unknown": "·"}


def _picture_rows(conn, cfg: dict, as_of: date,
                  series: dict[str, list] | None = None) -> list[dict[str, Any]]:
    """The four things worth knowing each morning.

    Deliberately not the internal axes: demand, supply, usage and efficiency
    are what an investor actually reasons with, and each one is a single number
    with a direction rather than a signal key.
    """
    from monitor import signals as sig

    stale = int((cfg.get("history") or {}).get("staleness_days") or 4)
    sku = ((cfg.get("axes") or {}).get("primary_sku") or "h100")
    rows: list[dict[str, Any]] = []

    def add(label, points, *, fmt, meaning_up, meaning_down, invert=False, note=""):
        """`meaning_up` / `meaning_down` describe the CONCEPT, not the series.

        Efficiency is measured by a falling price, so it is inverted: after the
        flip, "up" means efficiency improving. Writing the labels against the
        raw series instead would print the opposite word from the arrow.
        """
        # The history page calls this for past days; the days after must not
        # leak into a past day's direction or its history count.
        points = [p for p in points if p[0] <= as_of.isoformat()]
        current = sig.latest(points, as_of, stale) if points else None
        if current is None:
            rows.append({"label": label, "text": "אין נתון", "arrow": "·",
                         "direction": "unknown", "note": note})
            return
        direction, _detail = sig.direction_from(points, as_of, cfg)
        d = direction.value
        if invert:
            d = {"up": "down", "down": "up"}.get(d, d)
        word = {"up": meaning_up, "down": meaning_down,
                "flat": "יציב", "unknown": "אין עדיין מגמה"}[d]
        rows.append({"label": label, "text": fmt(current[1]), "arrow": ARROW[d],
                     "direction": d, "word": word, "note": note})

    # Every row reads the same series the state machine reads, so the mail can
    # never say "demand weakening" on a day the price axis was flat.

    # 1. Demand -- the chained neocloud index, immune to providers dropping out.
    # `series` lets the history page compute each series once for all 60 days
    # (41s -> 7s a run). The price index is causal, so filtering the full series
    # by date gives exactly the per-day points. The token series judges a spike
    # by the day after it, so a past row shows the settled reading (a jump that
    # held is kept) rather than that morning's provisional one.
    series = series or {}
    add("ביקוש", series.get("price") or sig.price_index_series(conn, cfg, sku, until=as_of),
        fmt=lambda v: f"מדד מחיר {sku.upper()} ${v:,.2f} לשעה",
        meaning_up="עולה", meaning_down="נחלש",
        note="כמה השוק מוכן לשלם על שעת מחשוב (מדד משורשר, פאנל קבוע)")

    # 2. Supply -- idle capacity waiting to be rented (median of the day's reads).
    add("היצע", db.daily_series(conn, f"availability.{sku}.vast.listings", as_of),
        fmt=lambda v: f"{v:,.0f} הצעות פנויות",
        meaning_up="גדל", meaning_down="מצטמצם",
        note="ככל שיש יותר פנוי, הקיבולת זמינה יותר")

    # 3. Usage -- tokens actually served, with one-day anomalies quarantined.
    add("שימוש", series.get("tokens") or sig.token_panel(conn, cfg, until=as_of)["points"],
        fmt=lambda v: f"{v / 1e12:,.2f} טריליון טוקנים ביום",
        meaning_up="עולה", meaning_down="יורד",
        note="כמה בינה מלאכותית באמת נצרכת")

    # 4. Efficiency -- what a served token actually cost, weighted by volume.
    #    The median list price over ~450 models sat at $2.00 almost every day,
    #    because most of those models carry no traffic.
    add("יעילות", db.signal_series(conn, "token_price_weighted", as_of),
        fmt=lambda v: f"${v:,.2f} למיליון טוקנים (משוקלל לפי נפח)",
        meaning_up="משתפרת", meaning_down="מחמירה", invert=True,
        note="מחיר יורד = כל דולר קונה יותר מחשוב")
    return rows


def _picture_meaning(rows: list[dict[str, Any]]) -> str:
    """One sentence joining the four readings."""
    d = {r["label"]: r["direction"] for r in rows}
    demand, supply, usage = d.get("ביקוש"), d.get("היצע"), d.get("שימוש")

    if "unknown" in (demand, supply, usage):
        return ("עדיין אין מספיק היסטוריה כדי לקבוע מגמה. "
                "המספרים נאספים, המסקנה תגיע.")
    if demand == "down" and supply == "up" and usage == "down":
        return ("היצע גדל, ביקוש נחלש והשימוש יורד יחד איתם. "
                "זה הצירוף היחיד שמצדיק בחינה של התיק.")
    if demand == "down" and supply == "up" and usage == "up":
        return ("היצע גדל מהר יותר מהביקוש, אבל השימוש ממשיך לעלות. "
                "קיבולת חדשה נוחתת — לא חולשה בביקוש.")
    if demand == "up" and supply == "down" and usage == "up":
        return ("ביקוש עולה, קיבולת מצטמצמת והשימוש גדל. "
                "זה הצירוף החזק ביותר לטובת התזה.")
    if demand == "up" and supply == "down" and usage == "flat":
        return ("המחיר והמחסור עולים אך השימוש לא — כנראה ריצת אימון גדולה "
                "ולא ביקוש הסקה. צפוי להתהפך.")
    if demand == "down" and supply == "down" and usage == "up":
        return ("המחיר יורד למרות שהקיבולת נשארת מצומצמת והשימוש עולה: "
                "תחרות מחירים על ביקוש קיים.")
    # Partial readings: one axis moved alone. Not one of the five states, but
    # "no distinct combination" on the day CoreWeave raised prices 30-67% said
    # less than the data did. Each reading claims only what its axis shows.
    if demand == "up" and supply != "down" and usage != "down":
        return ("הספקים מעלים מחירון בלי שינוי חריג בזמינות או בשימוש: החלטת תמחור "
                "של הספקים — סימן לכוח תמחור, לא עדות ישירה לביקוש חדש.")
    if demand == "down" and supply != "up" and usage != "up":
        return ("מחירונים יורדים בלי שינוי חריג בזמינות או בשימוש: תחרות מחירים או "
                "מבצע — עדיין לא עדות לחולשת ביקוש.")
    if usage == "up" and demand == "flat" and supply == "flat":
        return ("השימוש עולה בזמן שהמחירים והזמינות יציבים: הביקוש גדל, והקיבולת "
                "עדיין מספיקה לו.")
    if usage == "down" and demand == "flat" and supply == "flat":
        return ("השימוש יורד בזמן שהמחירים והזמינות יציבים: לעקוב — יום בודד אינו מגמה.")
    return "אין צירוף מובהק היום. שום דבר לא דורש פעולה."


def collection_health(conn, as_of: date, tolerance: int = 1) -> dict[str, Any]:
    """Two different problems, told apart.

      stale  -- nothing was collected today, so the numbers shown are old
      gap    -- today's numbers are current, but days are missing behind them,
                which degrades every trend calculation without making any
                single number wrong

    Conflating these is worse than not reporting either. An earlier version
    printed "the numbers below are old" on a day whose data had just been
    collected, because it treated a hole in the history as staleness. A reader
    who is told fresh numbers are stale learns to ignore the warning.
    """
    rows = conn.execute(
        "SELECT DISTINCT substr(ts,1,10) AS day FROM raw_observations"
        " WHERE metric_key LIKE 'price.%' AND value IS NOT NULL"
        " AND substr(ts,1,10) <= ? ORDER BY day DESC LIMIT 2",
        (as_of.isoformat(),),
    ).fetchall()
    days = [r["day"] for r in rows]
    if not days:
        return {"status": "empty", "days": 0, "last": None}

    newest = days[0]
    if newest < as_of.isoformat():
        gap = (as_of - date.fromisoformat(newest)).days
        if gap > tolerance:
            return {"status": "stale", "days": gap, "last": newest}
        return {"status": "ok", "days": gap, "last": newest}

    # Collected today. Any hole is historical, not a staleness problem.
    if len(days) < 2:
        return {"status": "ok", "days": 0, "last": newest}
    previous = days[1]
    gap = (as_of - date.fromisoformat(previous)).days
    if gap > tolerance:
        return {"status": "gap", "days": gap - 1, "last": previous}
    return {"status": "ok", "days": 0, "last": previous}


def quality_notice(conn, as_of: date, limit: int = 4) -> list[str]:
    """Errors from the quality layer, first thing in the mail.

    "gpu_prices: partial, 1 of 57 readings failed" is how a dead Nebius scraper
    was reported for four weeks. A provider that keeps failing, or a page whose
    structure changed, is named in the opening lines instead.
    """
    rows = [r for r in db.quality_issues_on(conn, as_of) if r["severity"] == "error"]
    if not rows:
        return []
    from monitor.quality import describe

    lines = [f"⚠ {describe(r)}" for r in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"⚠ ועוד {len(rows) - limit} — פירוט בדשבורד.")
    return lines + [""]


def health_notice(health: dict[str, Any]) -> list[str]:
    """The warning lines, or nothing when collection is healthy."""
    if health["status"] == "stale":
        return [f"⚠ לא נאספו נתונים {health['days']} ימים. "
                f"האיסוף האחרון: {health['last']}.",
                "המספרים למטה ישנים ואינם משקפים את המצב הנוכחי.", ""]
    if health["status"] == "gap":
        return [f"⚠ המספרים למטה עדכניים ונאספו היום, "
                f"אבל חסרים {health['days']} ימים בהיסטוריה "
                f"(מאז {health['last']}).",
                "חישובי המגמה מבוססים על סדרה חסרה ולכן פחות אמינים.", ""]
    return []


def repricing_lines(conn, cfg: dict, as_of: date) -> list[str]:
    """Published price changes seen today -- the news a price list carries.

    The four arrows say which way things lean; this says who moved and by how
    much. On 2026-12-01 CoreWeave raised every on-demand price by 29-67% and
    Crusoe by 15-26%, and none of it was named anywhere in the mail.
    """
    from monitor.quality import describe_repricing, repricings

    digest_cfg = ((cfg.get("alerts") or {}).get("digest") or {})
    min_pct = float(digest_cfg.get("reprice_min_pct") or 5.0)
    limit = int(digest_cfg.get("reprice_max_lines") or 6)
    moves = [r for r in repricings(conn, cfg, as_of, min_pct)
             if r["leg"] in ("ondemand", "commit_31_90d")]
    if not moves:
        return []
    up = sum(1 for r in moves if r["pct"] > 0)
    head = (f"שינויי מחירון היום ({up} עליות, {len(moves) - up} ירידות)"
            if up and up != len(moves) else
            f"שינויי מחירון היום ({len(moves)} {'עליות' if up else 'ירידות'})")
    lines = [head, "-" * 34] + [f"  {describe_repricing(r)}" for r in moves[:limit]]
    if len(moves) > limit:
        lines.append(f"  ועוד {len(moves) - limit} — פירוט בדשבורד.")
    return lines + [""]


def build_picture_digest(conn, cfg: dict, as_of: date) -> tuple[str, str]:
    """Demand, supply, usage, efficiency. One line each, then what it means."""
    rows = _picture_rows(conn, cfg, as_of)
    meaning = _picture_meaning(rows)
    health = collection_health(conn, as_of)

    lines = [f"תמונת מצב · {as_of.isoformat()}", ""]
    lines += health_notice(health)
    lines += quality_notice(conn, as_of)
    for row in rows:
        word = row.get("word", "")
        lines.append(f"{row['label']:<8}{row['arrow']}  {word}")
        lines.append(f"        {row['text']}")
        lines.append("")

    lines += repricing_lines(conn, cfg, as_of)

    lines.append("מה זה אומר")
    lines.append("-" * 34)
    lines.append(meaning)

    # A collector that failed outright. "partial" is not listed here: which
    # provider is missing, and for how long, is already in the quality lines
    # at the top -- "1 source did not report (gpu_prices)" only added noise.
    failed = [r for r in db.failed_collectors(conn) if r["status"] == "failed"]
    if failed:
        lines += ["", f"שים לב: {len(failed)} אוספים נכשלו לגמרי היום "
                      f"({', '.join(r['collector'] for r in failed)})."]

    warmup = _warmup_days_left(conn, cfg, as_of)
    if warmup:
        lines += ["", f"המערכת עדיין אוספת היסטוריה — עוד {warmup} ימים "
                      "עד שהמגמות יהיו אמינות."]

    headline = " ".join(f"{r['label']}{r['arrow']}" for r in rows)
    return f"[AI] {headline} · {as_of.isoformat()}", "\n".join(lines)


def build_brief_digest(conn, cfg: dict, as_of: date) -> tuple[str, str]:
    """A verdict and what to do about it. Nothing else.

    The dashboard already holds the full detail; a daily mail that reprints it
    stops being read, and a monitor nobody reads protects nobody.
    """
    digest_cfg = ((cfg.get("alerts") or {}).get("digest") or {})
    max_numbers = int(digest_cfg.get("max_numbers") or 4)
    min_move = float(digest_cfg.get("min_move_pct") or 2.0)

    state_row = db.state_on(conn, as_of)
    candidate = state_row["candidate"] if state_row else "UNDETERMINED"
    confirmed = state_row["confirmed"] if state_row else None
    days_in = state_row["days_in_state"] if state_row else 0
    shown = confirmed or candidate

    transitions = conn.execute(
        "SELECT * FROM state_transitions WHERE date = ?", (as_of.isoformat(),)
    ).fetchall()
    warmup_left = _warmup_days_left(conn, cfg, as_of)
    failed = db.failed_collectors(conn)

    # --- the bottom line ---------------------------------------------------
    if transitions:
        to_state = transitions[0]["to_state"]
        verdict = f"שינוי מצב: {STATE_HE.get(to_state, to_state)}."
        action = ("יש לבחון את התיק." if to_state == "DEMAND_CRACK"
                  else "שווה מבט, אין פעולה מתחייבת.")
    elif confirmed:
        verdict = f"{STATE_HE.get(shown, shown)} — ללא שינוי ({days_in} ימים)."
        action = ("המצב היחיד שמצדיק פעולה בתיק." if shown == "DEMAND_CRACK"
                  else "אין צורך לעשות דבר.")
    elif warmup_left:
        verdict = f"אין עדיין מסקנה. המערכת בחימום."
        action = f"עוד {warmup_left} ימי איסוף עד לסיגנל תקף. אין צורך לעשות דבר."
    else:
        verdict = "אין מסקנה — הנתונים לא מספיקים להכרעה."
        action = "אין צורך לעשות דבר."

    lines = [verdict, action, ""] + quality_notice(conn, as_of)

    # --- only what actually moved -----------------------------------------
    moved: list[str] = []
    for key, label in BRIEF_SIGNALS:
        row = conn.execute(
            "SELECT * FROM signals_daily WHERE signal_key = ? AND date = ?",
            (key, as_of.isoformat()),
        ).fetchone()
        if row is None or row["value"] is None:
            continue
        change = _change(conn, key, as_of, 1)
        if change is None or abs(change) < min_move:
            continue
        moved.append(f"{label}: {_fmt(row['value'], 2)} ({change:+.1f}%)")
        if len(moved) >= max_numbers:
            break
    if moved:
        lines.append("מה זז היום")
        lines += [f"  {m}" for m in moved]
        lines.append("")

    # --- only failures that actually cost us something ---------------------
    if failed:
        lines.append(f"שים לב: {len(failed)} מקורות לא דיווחו "
                     f"({', '.join(r['collector'] for r in failed)}).")
        lines.append("")

    lines.append(f"פירוט מלא: output/dashboard.html · {as_of.isoformat()}")

    subject = f"[AI] {verdict}"
    return subject, "\n".join(lines)


def build_digest(conn, cfg: dict, as_of: date) -> tuple[str, str]:
    """The daily note. Plain text, because it has to survive any mail client."""
    state_row = db.state_on(conn, as_of)
    candidate = state_row["candidate"] if state_row else "UNDETERMINED"
    confirmed = state_row["confirmed"] if state_row else None
    days_in = state_row["days_in_state"] if state_row else 0
    axes = json.loads(state_row["axes"]) if state_row and state_row["axes"] else {}

    lines: list[str] = []
    headline = STATE_HE.get(confirmed or candidate, candidate)
    lines.append(f"מצב נוכחי: {headline}"
                 + (f" (מאושר, {days_in} ימים)" if confirmed else f" (מועמד, {days_in} ימים)"))
    lines.append("")
    lines.append(READING_HE.get(confirmed or candidate, ""))
    lines.append("")

    lines.append("שלושת הצירים")
    lines.append("-" * 34)
    for name in ("price", "availability", "tokens"):
        axis = axes.get(name) or {}
        label = AXIS_HE[name]
        if axis.get("usable"):
            lines.append(f"  {label}: {DIR_HE.get(axis.get('direction'), '—')}")
        else:
            lines.append(f"  {label}: לא שמיש — "
                         f"{he_reason(axis.get('reason')) or 'אין נתון'}")
    lines.append("")

    lines.append("סיגנלים")
    lines.append("-" * 34)
    for row in _signal_rows(conn, as_of):
        key = row["signal_key"]
        if row["value"] is None:
            lines.append(f"  {key}: אין נתון — {he_reason(row['note'])}")
            continue
        d1 = _change(conn, key, as_of, 1)
        d7 = _change(conn, key, as_of, 7)
        parts = [f"  {key}: {_fmt(row['value'], 4)}"]
        if d1 is not None:
            parts.append(f"יום {d1:+.1f}%")
        if d7 is not None:
            parts.append(f"שבוע {d7:+.1f}%")
        if not row["history_sufficient"]:
            parts.append("INSUFFICIENT_HISTORY")
        lines.append(" · ".join(parts))
    lines.append("")

    failed = db.failed_collectors(conn)
    lines.append("איסוף נתונים")
    lines.append("-" * 34)
    if failed:
        for row in failed:
            lines.append(f"  נכשל: {row['collector']} — "
                         f"{he_reason(row['message']) or row['status']}")
    else:
        lines.append("  כל האוספים דיווחו כרגיל.")
    for row in db.last_runs(conn):
        if row["status"] == "skipped":
            lines.append(f"  דולג: {row['collector']} — {he_reason(row['message'])}")
    lines.append("")
    lines.append("ערך חסר מוצג כפער מפורש ואינו מוחלף בהשלמה. "
                 "המסמך אינו ייעוץ השקעות.")

    subject = f"[מוניטור AI] {headline} — {as_of.isoformat()}"
    return subject, "\n".join(lines)


def build_urgent(conn, cfg: dict, as_of: date, transition: Any) -> tuple[str, str]:
    to_state = transition["to_state"]
    from_state = transition["from_state"]
    axes = json.loads(transition["axes"] or "{}")

    lines = [
        f"שינוי מצב מאושר: {STATE_HE.get(from_state or '', 'ללא מצב קודם')}"
        f" ← {STATE_HE.get(to_state, to_state)}",
        "",
        READING_HE.get(to_state, ""),
        "",
        "מה הניע את זה",
        "-" * 34,
    ]
    for name in ("price", "availability", "tokens"):
        axis = axes.get(name) or {}
        value = axis.get("value")
        lines.append(f"  {AXIS_HE[name]}: {DIR_HE.get(axis.get('direction'), '—')}"
                     + (f" (ערך {_fmt(value, 4)})" if value is not None else ""))
    lines += [
        "",
        "מה זה לא אומר",
        "-" * 34,
        "  זהו קריאה של שלוש סדרות בלבד. חוזי API ארגוניים, קיבולת שמורה "
        "ועסקאות GPU פרטיות אינם נראים כאן — ראה docs/LIMITATIONS.md.",
        "",
        f"נכון ל-{as_of.isoformat()} · {transition['note'] or ''}",
    ]
    subject = f"[מוניטור AI] דחוף: {STATE_HE.get(to_state, to_state)} — {as_of.isoformat()}"
    return subject, "\n".join(lines)


def _already_sent(conn, day: date, kind: str, body: str) -> bool:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    row = conn.execute(
        "SELECT 1 FROM notifications WHERE date = ? AND kind = ? AND body_hash = ?",
        (day.isoformat(), kind, digest),
    ).fetchone()
    return row is not None


def _digest_sent_on(conn, day: date) -> bool:
    """Whether a digest for `day` was delivered. A failed attempt is retried."""
    return conn.execute(
        "SELECT 1 FROM notifications WHERE date = ? AND kind = 'digest' AND status = 'sent'",
        (day.isoformat(),),
    ).fetchone() is not None


def _record(conn, day: date, kind: str, subject: str, body: str, status: str) -> None:
    from datetime import datetime, timezone

    conn.execute(
        "INSERT OR IGNORE INTO notifications (date, kind, subject, body_hash, sent_at, status)"
        " VALUES (?,?,?,?,?,?)",
        (day.isoformat(), kind, subject,
         hashlib.sha256(body.encode("utf-8")).hexdigest()[:16],
         datetime.now(timezone.utc).isoformat(timespec="seconds"), status),
    )
    conn.commit()


def _urgent_budget_left(conn, cfg: dict, as_of: date) -> bool:
    limit = int(((cfg.get("alerts") or {}).get("urgent") or {}).get("max_per_week") or 3)
    since = (as_of - timedelta(days=7)).isoformat()
    sent = conn.execute(
        "SELECT COUNT(*) c FROM notifications WHERE kind = 'urgent' AND date >= ?"
        " AND status = 'sent'", (since,),
    ).fetchone()["c"]
    if sent >= limit:
        log.info("alerts: urgent budget exhausted (%d sent in the last 7 days)", sent)
        return False
    return True


def dispatch(conn, cfg: dict, env: dict, as_of: date) -> str:
    """Send the digest, and an urgent note if a state was confirmed today."""
    alert_cfg = cfg.get("alerts") or {}
    notifiers = notify.build(env)
    sent: list[str] = []

    digest_cfg = alert_cfg.get("digest") or {}
    if digest_cfg.get("enabled", True):
        builder = {"picture": build_picture_digest,
                   "brief": build_brief_digest,
                   "full": build_digest}.get(
            digest_cfg.get("style", "picture"), build_picture_digest)
        subject, body = builder(conn, cfg, as_of)
        # One digest a day. Deduplicating on the exact body sent two to five
        # notifications a day, because each run's Vast readings shift a number
        # in the text. Later runs still refresh the files; a state change has
        # its own urgent alert below.
        if _already_sent(conn, as_of, "digest", body) or _digest_sent_on(conn, as_of):
            log.info("alerts: today's digest was already sent; files updated, no new notification")
        else:
            delivered = any(n.send(subject, body) for n in notifiers)
            _record(conn, as_of, "digest", subject, body, "sent" if delivered else "failed")
            sent.append(f"digest={'sent' if delivered else 'failed'}")

    urgent_cfg = alert_cfg.get("urgent") or {}
    if urgent_cfg.get("enabled", True):
        watched = set(urgent_cfg.get("states") or [])
        rows = conn.execute(
            "SELECT * FROM state_transitions WHERE date = ?", (as_of.isoformat(),)
        ).fetchall()
        for transition in rows:
            if transition["to_state"] not in watched:
                log.info("alerts: %s is informational; it rides the digest",
                         transition["to_state"])
                continue
            if not _urgent_budget_left(conn, cfg, as_of):
                break
            subject, body = build_urgent(conn, cfg, as_of, transition)
            if _already_sent(conn, as_of, "urgent", body):
                continue
            delivered = any(n.send(subject, body) for n in notifiers)
            _record(conn, as_of, "urgent", subject, body, "sent" if delivered else "failed")
            sent.append(f"urgent[{transition['to_state']}]="
                        f"{'sent' if delivered else 'failed'}")

    return ", ".join(sent) if sent else "nothing to send"
