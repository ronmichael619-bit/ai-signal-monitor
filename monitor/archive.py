"""Local archive of the daily picture.

Everything this writes lives on the machine and leaves it only if the user
chooses to send it. Two artefacts, for two different needs:

  output/daily/YYYY-MM-DD.txt  what the mail said that day, one file per day
  output/history.html          the last N days side by side, which is where a
                               trend becomes visible

The history page is recomputed from stored data on every run rather than
appended to, so correcting a formula corrects the whole record instead of
leaving old rows frozen at an old definition.
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

from monitor import db
from monitor.alerts import ARROW, _picture_meaning, _picture_rows, build_picture_digest
from monitor.dashboard import CSS, esc, ltr

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DIMENSIONS = ["ביקוש", "היצע", "שימוש", "יעילות"]

DIM_HELP = {
    "ביקוש": "כמה השוק מוכן לשלם על שעת מחשוב",
    "היצע": "כמה קיבולת פנויה ממתינה להשכרה",
    "שימוש": "כמה בינה מלאכותית באמת נצרכת",
    "יעילות": "כמה מחשוב כל דולר קונה",
}


def write_daily_text(conn, cfg: dict, as_of: date) -> Path:
    """One plain file per day, identical to what the notification said."""
    out_dir = ROOT / "output" / "daily"
    out_dir.mkdir(parents=True, exist_ok=True)
    _subject, body = build_picture_digest(conn, cfg, as_of)
    path = out_dir / f"{as_of.isoformat()}.txt"
    path.write_text(body, encoding="utf-8")
    return path


def _history_rows(conn, cfg: dict, as_of: date, days: int) -> list[dict]:
    """Recompute the four dimensions for each of the last `days` days."""
    # Days on which a collection actually ran. Without this, a day the machine
    # was off borrowed the previous day's numbers through the staleness window
    # and appeared as a real row -- 10-09 and 10-10 repeated 10-08 exactly.
    collected = {r["day"] for r in conn.execute(
        "SELECT DISTINCT substr(ts,1,10) AS day FROM raw_observations"
        " WHERE metric_key LIKE 'price.%' AND value IS NOT NULL AND substr(ts,1,10) >= ?",
        ((as_of - timedelta(days=days)).isoformat(),))}
    from monitor import signals as sig

    sku = ((cfg.get("axes") or {}).get("primary_sku") or "h100")
    series = {"price": sig.price_index_series(conn, cfg, sku, until=as_of),
              "tokens": sig.token_panel(conn, cfg, until=as_of)["points"]}
    out = []
    for offset in range(days):
        day = as_of - timedelta(days=offset)
        # A day with nothing collected is skipped rather than shown -- the gap
        # is real, and a row would imply we looked.
        if day.isoformat() not in collected:
            continue
        rows = {r["label"]: r for r in _picture_rows(conn, cfg, day, series)}
        if all(r.get("direction") == "unknown" and r.get("text") == "אין נתון"
               for r in rows.values()):
            continue
        out.append({"date": day, "rows": rows,
                    "meaning": _picture_meaning(list(rows.values()))})
    return out


def write_history(conn, cfg: dict, as_of: date, days: int = 60) -> Path:
    """A single page holding the whole record, newest first."""
    history = _history_rows(conn, cfg, as_of, days)
    out_dir = ROOT / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    header = "".join(
        f'<th>{esc(dim)}<div class="dim-help">{esc(DIM_HELP[dim])}</div></th>'
        for dim in DIMENSIONS
    )

    body_rows = []
    for entry in history:
        cells = []
        for dim in DIMENSIONS:
            row = entry["rows"].get(dim) or {}
            arrow = row.get("arrow", "·")
            word = row.get("word", "")
            text = row.get("text", "אין נתון")
            direction = row.get("direction", "unknown")
            cells.append(
                f'<td class="dim {esc(direction)}">'
                f'<span class="arrow">{esc(arrow)}</span> {esc(word)}'
                f'<div class="val">{esc(text)}</div></td>'
            )
        body_rows.append(
            f'<tr><td class="day">{ltr(entry["date"].isoformat())}</td>{"".join(cells)}</tr>'
            f'<tr class="meaning-row"><td colspan="5">{esc(entry["meaning"])}</td></tr>'
        )

    empty = ('<p class="muted">עדיין אין ימים שנאספו. הקובץ הזה יתמלא '
             'מעצמו בכל הרצה יומית.</p>')

    page = f"""<!DOCTYPE html>
<html dir="rtl" lang="he">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>היסטוריה — מוניטור תשתיות AI</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Frank+Ruhl+Libre:wght@500;800&family=Heebo:wght@400;600;800&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}
.day{{white-space:nowrap; font-family:"IBM Plex Mono",monospace; color:var(--muted); vertical-align:top}}
.dim{{vertical-align:top}}
.dim .arrow{{font-size:1.15rem; font-weight:700}}
.dim.up .arrow{{color:var(--pos)}}
.dim.down .arrow{{color:var(--neg)}}
.dim.unknown{{color:var(--muted)}}
.dim .val{{
  font-size:.8rem; color:var(--muted); margin-block-start:2px;
  direction:ltr; unicode-bidi:isolate; text-align:start;
  font-family:"IBM Plex Mono",monospace; font-variant-numeric:tabular-nums;
}}
.dim-help{{font-size:.72rem; font-weight:400; color:var(--muted); margin-block-start:2px}}
.meaning-row td{{
  border-block-start:none; font-size:.86rem; color:var(--muted);
  padding-block-start:0; padding-block-end:14px;
}}
tbody tr:nth-child(4n+1) td{{background:var(--surface)}}
</style>
</head>
<body>
<div class="wrap">
<h1>היסטוריה יומית</h1>
<p class="muted">כל יום שנאסף, מהחדש לישן. הכול נשמר על המחשב שלך —
{ltr('output/history.html')} ו-{ltr('output/daily/')}.</p>
<p class="muted">חץ מופיע רק כשהתנועה חריגה ביחס להיסטוריה של אותו מדד עצמו.
תנועה קבועה ורציפה אינה חדשות, ולכן מוצגת כיציבה.</p>
{'<div class="table-scroll"><table><thead><tr><th>תאריך</th>' + header + '</tr></thead><tbody>' + "".join(body_rows) + '</tbody></table></div>' if history else empty}
<footer>
הופק ב-{ltr(datetime.now().strftime('%Y-%m-%d %H:%M'))} · {ltr(len(history))} ימים בארכיון.
ערך חסר מוצג כפער ואינו מוחלף בהשלמה. המסמך אינו ייעוץ השקעות.
</footer>
</div>
</body>
</html>
"""
    path = out_dir / "history.html"
    path.write_text(page, encoding="utf-8")
    return path


def publish_copies(cfg: dict) -> list[Path]:
    """Copy the two pages somewhere the user will actually find them.

    A Windows shortcut is the obvious way to do this and it does not work here:
    the project sits under a Hebrew directory name, `.url` files store a
    percent-encoded URL that Explorer decodes with the system codepage (which
    mangles it), and creating a `.lnk` through COM fails on the same path.

    Copying the finished files sidesteps all of it. The destination folder
    lives directly under the Desktop, whose path is ASCII, so only the leaf
    names are Hebrew and Windows handles those correctly.
    """
    report_cfg = cfg.get("report") or {}
    if report_cfg.get("publish", True) is False:
        return []

    destination = report_cfg.get("publish_dir")
    target = Path(destination) if destination else (
        Path(os.path.expanduser("~")) / "Desktop" / "מוניטור AI"
    )

    published: list[Path] = []
    try:
        target.mkdir(parents=True, exist_ok=True)
        for source, name in ((ROOT / "output" / "history.html", "היסטוריה.html"),
                             (ROOT / "output" / "dashboard.html", "היום.html")):
            if source.exists():
                shutil.copy2(source, target / name)
                published.append(target / name)
    except OSError as exc:
        # A locked or missing Desktop must not fail the run; the originals in
        # output/ are already written and are the record of truth.
        log.warning("archive: could not publish copies to %s (%s)", target, exc)
        return []
    return published


def write_all(conn, cfg: dict, as_of: date) -> list[Path]:
    paths = [write_daily_text(conn, cfg, as_of), write_history(conn, cfg, as_of)]
    paths.extend(publish_copies(cfg))
    log.info("archive: %s", ", ".join(p.name for p in paths))
    return paths
