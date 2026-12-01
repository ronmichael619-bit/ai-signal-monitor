# ai-signal-monitor — reports

This branch is written by the `daily-signal-run` workflow after every run.
Nothing here is edited by hand.

ענף זה נכתב אוטומטית אחרי כל ריצה של המוניטור. אין לערוך אותו ידנית.

| File | What it is |
|---|---|
| `latest/facts.json` | The fact pack: every computed number, with trends over 7/28/84 days, the current price board, repricings, equities and data-quality issues. The daily brief reads this file. |
| `latest/snapshot.json` | System state, signals and collector statuses. |
| `latest/daily.txt` | The Hebrew daily summary. |
| `latest/dashboard.html`, `latest/history.html` | The dashboard pages (download to view). |
| `latest/meta.json` | When the run happened, a link to it, and each collector's result. |
| `facts/<date>.json`, `daily/<date>.txt` | One file per day (the day's last run). |

Raw URL of the fact pack:
https://raw.githubusercontent.com/ronmichael619-bit/ai-signal-monitor/reports/latest/facts.json
