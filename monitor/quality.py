"""Monitoring the monitor.

Every failure that cost this system real data was silent at the time:

  - Nebius stopped parsing on 2026-09-22. The digest said "gpu_prices: partial,
    1 of 57 readings failed" for four weeks, and the dashboard kept printing
    its September prices as current.
  - Together added a column on 2026-09-03 and every price slid one term to the
    left. All readings parsed, all were plausible, nothing failed.

The first is a provider that stopped reporting; the second is a page that
changed shape while still yielding numbers. This module looks for both, plus a
handful of structural invariants a real price list never violates, and writes
what it finds to `quality_issues` for the dashboard and the mail.

Severity:  error    -- data is wrong or missing and a human should look
           warning  -- worth knowing, nothing is wrong yet
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from datetime import date, timedelta
from typing import Any

from monitor import db

log = logging.getLogger(__name__)

CHEAP_LEGS = ("spot", "preemptible")
#: (newer, older) pairs where the newer chip should not rent for less.
GENERATIONS = [("h200", "h100"), ("b200", "h200"), ("b300", "b200")]
TERM_CURVE = ["ondemand", "commit_7_30d", "commit_31_90d", "commit_91_180d", "commit_91d_plus",
              "commit_181d_plus"]


def _qcfg(cfg: dict) -> dict:
    return cfg.get("quality") or {}


def provider_health(conn, cfg: dict, as_of: date) -> list[dict[str, Any]]:
    """One row per configured GPU provider: is it reporting, and is it moving?"""
    providers = ((cfg.get("gpu") or {}).get("providers") or {})
    since = (as_of - timedelta(days=120)).isoformat()
    out: list[dict[str, Any]] = []
    for name, pcfg in providers.items():
        if not (pcfg or {}).get("enabled", True):
            continue
        rows = conn.execute(
            "SELECT metric_key, substr(ts,1,10) AS day, value FROM raw_observations"
            " WHERE source = ? AND substr(ts,1,10) BETWEEN ? AND ? AND value IS NOT NULL"
            " AND (metric_key LIKE 'price.%' OR metric_key LIKE 'availability.%')"
            " ORDER BY ts",
            (name, since, as_of.isoformat()),
        ).fetchall()
        last_ok = max((r["day"] for r in rows), default=None)
        failure = conn.execute(
            "SELECT substr(ts,1,10) AS day, error FROM raw_observations"
            " WHERE metric_key = ? AND substr(ts,1,10) <= ? ORDER BY ts DESC LIMIT 1",
            (f"price.{name}.collector_status", as_of.isoformat()),
        ).fetchone()

        # Days since any of the provider's series last changed value: a list
        # price that never moves is honest, but it is not a daily signal.
        series: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            series.setdefault(r["metric_key"], []).append((r["day"], r["value"]))
        last_change: str | None = None
        for points in series.values():
            for (d1, v1), (d2, v2) in zip(points, points[1:]):
                if abs(v2 - v1) > 1e-9 and (last_change is None or d2 > last_change):
                    last_change = d2
        first_day = min((r["day"] for r in rows), default=None)

        out.append({
            "provider": name,
            "tier": (pcfg or {}).get("tier"),
            "last_ok": last_ok,
            "days_since_ok": (as_of - date.fromisoformat(last_ok)).days if last_ok else None,
            # Only a failure after the last success is current; a morning
            # failure followed by a good afternoon read is history.
            "last_error": failure["error"] if failure and (not last_ok or failure["day"] > last_ok) else None,
            "series_today": len({r["metric_key"] for r in rows if r["day"] == as_of.isoformat()}),
            "last_change": last_change,
            "days_since_change": ((as_of - date.fromisoformat(last_change or first_day)).days
                                  if (last_change or first_day) else None),
            "layout_changed": _layout_change(conn, name, as_of),
        })
    return out


def _layout_change(conn, provider: str, as_of: date) -> dict[str, Any] | None:
    """The most recent day this provider's page fingerprint changed, if any.

    Two kinds of fingerprint, judged differently:

      header  the table's column headings (Together, Nebius, Crusoe). Any
              change is a real layout change -- an error until a human looks.
      keys    the set of series a page yielded ("keys: ..."). A series that
              disappears is a warning; one that appears is news, not a fault.
              CoreWeave starting to list B300 on-demand (2026-12-01) was raised
              as an error before this distinction.
    """
    rows = conn.execute(
        "SELECT substr(ts,1,10) AS day, value, meta FROM raw_observations"
        " WHERE metric_key = ? AND substr(ts,1,10) <= ? ORDER BY ts",
        (f"layout.{provider}", as_of.isoformat()),
    ).fetchall()
    change = None
    for prev, cur in zip(rows, rows[1:]):
        if prev["value"] == cur["value"]:
            continue
        before, after = _sig(prev["meta"]), _sig(cur["meta"])
        change = {"day": cur["day"], "before": before[:300], "after": after[:300]}
        if before.startswith("keys: ") and after.startswith("keys: "):
            old = set(before[6:].split(",")) - {""}
            new = set(after[6:].split(",")) - {""}
            lost = sorted(k for k in old - new if k.startswith("price."))
            change.update({"kind": "keys", "removed": lost, "added": sorted(new - old),
                           "before": "", "after": ""})
        else:
            change["kind"] = "header"
    return change


def _sig(meta: str | None) -> str:
    try:
        return json.loads(meta or "{}").get("signature") or ""
    except json.JSONDecodeError:
        return ""


def repricings(conn, cfg: dict, as_of: date, min_pct: float,
               lookback_days: int = 30) -> list[dict[str, Any]]:
    """List-price changes observed on `as_of` against each series' previous reading.

    Marketplace series (Vast) are left out -- their price moves every day by
    construction. Sorted by the size of the move, largest first.
    """
    providers = ((cfg.get("gpu") or {}).get("providers") or {})
    market = {n for n, p in providers.items() if (p or {}).get("kind") == "marketplace"}
    since = (as_of - timedelta(days=lookback_days)).isoformat()
    out: list[dict[str, Any]] = []
    for key, value in _day_values(conn, "price.%", as_of).items():
        parts = key.split(".")
        if len(parts) != 4 or parts[2] in market or parts[3] == "spot_from":
            continue
        prev = conn.execute(
            "SELECT date, value FROM metrics_daily WHERE metric_key = ? AND value IS NOT NULL"
            " AND date < ? AND date >= ? ORDER BY date DESC LIMIT 1",
            (key, as_of.isoformat(), since),
        ).fetchone()
        if not prev or not prev["value"]:
            continue
        pct = (value / prev["value"] - 1) * 100
        if abs(pct) >= min_pct:
            out.append({"key": key, "sku": parts[1], "provider": parts[2], "leg": parts[3],
                        "before": prev["value"], "after": value, "pct": pct,
                        "since": prev["date"]})
    return sorted(out, key=lambda r: -abs(r["pct"]))


def _day_values(conn, pattern: str, day: date) -> dict[str, float]:
    return {r["metric_key"]: r["value"] for r in conn.execute(
        "SELECT metric_key, value FROM metrics_daily WHERE metric_key LIKE ? AND date = ?"
        " AND value IS NOT NULL", (pattern, day.isoformat()))}


def run_checks(conn, cfg: dict, as_of: date) -> list[dict[str, Any]]:
    qcfg = _qcfg(cfg)
    stale_after = int(qcfg.get("provider_error_days") or 2)
    issues: list[dict[str, Any]] = []

    def add(check: str, subject: str, severity: str, **detail: Any) -> None:
        issues.append({"check": check, "subject": subject, "severity": severity, "detail": detail})

    # 1. Providers that stopped reporting, and pages that changed shape.
    health = provider_health(conn, cfg, as_of)
    for h in health:
        if h["days_since_ok"] is None:
            add("provider_silent", h["provider"], "error", since=None, reason=h["last_error"])
        elif h["days_since_ok"] >= stale_after:
            add("provider_silent", h["provider"], "error", since=h["last_ok"],
                days=h["days_since_ok"], reason=h["last_error"])
        elif h["days_since_ok"] == 1:
            add("provider_silent", h["provider"], "warning", since=h["last_ok"],
                days=1, reason=h["last_error"])
        change = h["layout_changed"]
        if change and (as_of - date.fromisoformat(change["day"])).days <= int(
                qcfg.get("layout_alert_days") or 3):
            if change.get("kind") != "keys":
                add("layout_changed", h["provider"], "error", **change)
            elif change.get("removed"):
                add("series_lost", h["provider"], "warning", **change)
            elif change.get("added"):
                add("series_added", h["provider"], "info", **change)

    # 2. Series that dropped out while their provider kept reporting -- unless
    #    the provider retired it on purpose (quality.retired_series), which is
    #    a fact to document once, not a fault to repeat every day for a month.
    recent = (as_of - timedelta(days=30)).isoformat()
    stale_days = int((cfg.get("history") or {}).get("staleness_days") or 4)
    healthy = {h["provider"] for h in health if h["days_since_ok"] == 0}
    retired = [re.compile(fnmatch.translate(p)) for p in qcfg.get("retired_series") or []]
    for row in conn.execute(
        "SELECT metric_key, MAX(date) AS last FROM metrics_daily"
        " WHERE metric_key LIKE 'price.%' AND value IS NOT NULL AND date BETWEEN ? AND ?"
        " GROUP BY metric_key", (recent, as_of.isoformat()),
    ):
        parts = row["metric_key"].split(".")
        if len(parts) != 4 or parts[2] not in healthy:
            continue
        if any(p.match(row["metric_key"]) for p in retired):
            continue
        gap = (as_of - date.fromisoformat(row["last"])).days
        if gap > stale_days:
            add("series_dropped", row["metric_key"], "warning", last=row["last"], days=gap)

    # 2b. Sharp one-day repricings. Usually real (CoreWeave raised B200 67% on
    #     2026-12-01) but also exactly what a misread looks like (Crusoe's B200
    #     at $9.65 on 2026-10-22), so each is listed for a human to glance at.
    jump = float(qcfg.get("reprice_alert_pct") or 25.0)
    for r in repricings(conn, cfg, as_of, jump):
        add("sharp_repricing", r["key"], "info", **r)

    # 3. Structural invariants on today's prices.
    today = _day_values(conn, "price.%", as_of)
    by_provider: dict[tuple[str, str], dict[str, float]] = {}
    for key, value in today.items():
        parts = key.split(".")
        if len(parts) == 4:
            by_provider.setdefault((parts[1], parts[2]), {})[parts[3]] = value

    for (sku, provider), legs in sorted(by_provider.items()):
        od = legs.get("ondemand")
        for leg in CHEAP_LEGS:
            if od and leg in legs and legs[leg] > od + 1e-9:
                add("cheap_leg_above_ondemand", f"price.{sku}.{provider}.{leg}", "error",
                    cheap=legs[leg], ondemand=od)
        curve = [(t, legs[t]) for t in TERM_CURVE if t in legs]
        for (t1, p1), (t2, p2) in zip(curve, curve[1:]):
            if p2 > p1 + 1e-9:
                add("term_structure", f"{provider}.{sku}", "error", shorter=t1, longer=t2,
                    shorter_price=p1, longer_price=p2)
                break

    for newer, older in GENERATIONS:
        for (sku, provider), legs in by_provider.items():
            if sku != newer or "ondemand" not in legs:
                continue
            base = by_provider.get((older, provider), {}).get("ondemand")
            if base and legs["ondemand"] < base - 1e-9:
                add("newgen_below_oldgen", f"{provider}.{newer}", "warning",
                    newer=legs["ondemand"], older_sku=older, older=base)

    for row in conn.execute(
        "SELECT metric_key, error FROM raw_observations WHERE metric_key LIKE 'price.%.term_check'"
        " AND substr(ts,1,10) = ? AND error IS NOT NULL", (as_of.isoformat(),),
    ):
        add("term_structure_rejected", row["metric_key"], "error", reason=row["error"])

    # 4. Token volume: is the panel whole, and is today plausible?
    from monitor import signals

    panel = signals.token_panel(conn, cfg, until=as_of)
    days = sorted(panel["per_model"])
    if not days:
        add("token_volume_missing", "openrouter", "error", last=None)
    else:
        last = days[-1]
        lag = (as_of - date.fromisoformat(last)).days
        if lag > int(qcfg.get("token_lag_days") or 2):
            add("token_volume_missing", "openrouter", "error", last=last, days=lag)
        models = len(panel["per_model"][last])
        floor = int(qcfg.get("min_openrouter_models") or 400)
        if models < floor:
            add("token_panel_thin", "openrouter", "warning", day=last, models=models, floor=floor)
    for day, q in sorted(panel["quarantined"].items()):
        if (as_of - date.fromisoformat(day)).days <= 7:
            add("token_quarantined", day, "warning", **q)

    log.info("quality: %d issue(s) -- %d error, %d warning", len(issues),
             sum(1 for i in issues if i["severity"] == "error"),
             sum(1 for i in issues if i["severity"] == "warning"))
    return issues


def evaluate(conn, cfg: dict, as_of: date) -> list[dict[str, Any]]:
    issues = run_checks(conn, cfg, as_of)
    db.replace_quality_issues(conn, as_of, issues)
    return issues


def describe(row) -> str:
    """One Hebrew sentence per issue, for the mail and the dashboard."""
    check = row["check_key"]
    subject = row["subject"]
    try:
        d = json.loads(row["detail"] or "{}")
    except (TypeError, json.JSONDecodeError):
        d = {}
    from monitor.hebrew import reason as he_reason

    if d.get("reason"):
        d["reason"] = he_reason(d["reason"])
    if check == "provider_silent":
        if not d.get("since"):
            return f"{subject}: לא החזיר אף מחיר בחודשים האחרונים."
        return (f"{subject}: לא החזיר מחירים {d.get('days')} ימים (האחרון ב-{d.get('since')})"
                + (f" — {d['reason']}" if d.get("reason") else "") + ".")
    if check == "layout_changed":
        return f"{subject}: מבנה הדף השתנה ב-{d.get('day')}. יש לוודא שהפרסר עדיין קורא את העמודות הנכונות."
    if check == "series_lost":
        lost = ", ".join(k.split(".")[1].upper() + " " + k.split(".")[-1] for k in d.get("removed") or [])
        return f"{subject}: הדף הפסיק לפרסם {lost} ב-{d.get('day')}."
    if check == "series_added":
        added = ", ".join(k.split(".")[1].upper() + " " + k.split(".")[-1]
                          for k in d.get("added") or [] if k.startswith("price."))
        return (f"{subject}: מפרסם מחיר חדש ב-{d.get('day')}: {added}." if added
                else f"{subject}: שינוי קטן ברשימת השבבים ב-{d.get('day')}.")
    if check == "series_dropped":
        return f"{subject}: אין קריאה מאז {d.get('last')} ({d.get('days')} ימים), אף שהספק עצמו מדווח."
    if check == "cheap_leg_above_ondemand":
        return (f"{subject}: מחיר ה-spot/preemptible ({d.get('cheap'):.2f}) גבוה מהמיידי "
                f"({d.get('ondemand'):.2f}) — כנראה שגיאת פענוח.")
    if check in ("term_structure", "term_structure_rejected"):
        return f"{subject}: עקום המחויבות אינו מונוטוני — כנראה עמודות מוסטות. {d.get('reason', '')}".strip()
    if check == "newgen_below_oldgen":
        return (f"{subject}: הדור החדש ({d.get('newer'):.2f}) זול מ-{str(d.get('older_sku')).upper()} "
                f"({d.get('older'):.2f}) אצל אותו ספק.")
    if check == "token_volume_missing":
        return "OpenRouter: אין נפח טוקנים עדכני" + (f" מאז {d['last']}." if d.get("last") else ".")
    if check == "token_panel_thin":
        return f"OpenRouter: רק {d.get('models')} מודלים ביום {d.get('day')} (סף {d.get('floor')})."
    if check == "token_quarantined":
        tail = (" ההסגר זמני: ייבחן שוב כשיגיע היום הבא." if d.get("provisional")
                else " הערך נשמר אך אינו נכנס לחישובים.")
        return (f"נפח טוקנים ב-{subject} הוסגר: {d.get('change_pct', 0):+.0f}% מול חציון השבוע "
                "שקדם לו." + tail)
    if check == "sharp_repricing":
        return (f"{describe_repricing(d)} — שינוי חד ביום אחד: כנראה תמחור מחדש אמיתי, "
                "אבל כדאי לוודא מול הדף.")
    return f"{check}: {subject}"


LEG_HE = {"ondemand": "מיידי", "preemptible": "ניתן לקטיעה", "spot": "spot",
          "commit_7_30d": "מחויבות עד 30 יום", "commit_31_90d": "מחויבות 31-90 יום",
          "commit_91_180d": "מחויבות 91-180 יום", "commit_91d_plus": "מחויבות 91+ יום"}


def describe_repricing(r: dict[str, Any]) -> str:
    """'coreweave B200 מיידי: $8.60 ← $14.38 (+67%)', for the mail and the dashboard."""
    return (f"{r['provider']} {str(r['sku']).upper()} {LEG_HE.get(r['leg'], r['leg'])}: "
            f"${r['before']:.2f} ← ${r['after']:.2f} ({r['pct']:+.0f}%)")
