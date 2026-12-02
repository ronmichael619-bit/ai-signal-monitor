# AI Infrastructure Daily Signal Monitor

Detects whether GPU compute demand is genuinely inflecting — and separates that
from supply-side shocks, which look identical if you only watch price.

The whole design follows from one observation: **a falling GPU price is
ambiguous.** It can mean demand is weakening, or that new capacity just landed,
or that providers are competing on price over demand that already exists. Price
alone cannot tell those apart. Price *plus* availability *plus* token volume can.

## Principles

1. **Never fabricate a data point.** A failed collection is stored as a row with
   `value = NULL` and an error string. Nothing is interpolated or carried
   forward. Gaps stay visible all the way to the dashboard.
2. **Never invent an API.** Every endpoint was probed before a collector was
   written. See `docs/FEASIBILITY.md`.
3. **Every value carries an epistemic tag** — `fact`, `proxy`, `estimate`,
   `manual` — and it travels with the value to the screen.
4. **Respect source terms.** Official APIs preferred, `robots.txt` honoured,
   identifying User-Agent, polite rate limits. Where a source forbids automated
   access we stop rather than route around it.
5. **Alert on state changes, not levels.** A high metric is not news.
6. **No secrets in the repo.** Keys live in `.env`, which is git-ignored.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env      # then edit
python run.py
```

### Email

The daily mail is a **verdict and what to do about it** — not a data dump. The
dashboard already holds the detail, and a mail that reprints it stops being
read:

```
אין עדיין מסקנה. המערכת בחימום.
עוד 59 ימי איסוף עד לסיגנל תקף. אין צורך לעשות דבר.

פירוט מלא: output/dashboard.html · 2026-08-06
```

When something actually moves it stays just as short — the state change, the
one instruction, and only the numbers that moved more than
`alerts.digest.min_move_pct`. Set `alerts.digest.style: full` in
`config/thresholds.yaml` if you ever want the long form instead.

### Credentials, and why the password is not in `.env`

A Gmail App Password is not a send-only key. It grants **IMAP read access to
the entire mailbox**. Leaving one in a plaintext file inside a project folder
is a real exposure, well beyond what this tool needs.

So the password lives in the **operating system credential store** — Windows
Credential Manager, encrypted against your logged-in account:

```bash
python scripts/set_password.py
```

You type it into that prompt yourself. It is never echoed, never written into
this repository, and nothing that can read these files can read it. The
environment variable remains supported only as a fallback for GitHub Actions,
where secrets are injected and there is no OS vault.

Verify without sending anything real:

```bash
python run.py --test-email
```

**Lower the stakes further — a dedicated sender account.** Create a throwaway
Gmail whose only job is to send these mails to your real address. Then the
stored credential protects an empty mailbox: no history, no contacts, nothing
to lose if the machine is compromised. This is the recommended setup.

**Or use no credential at all — the default.** A Windows desktop notification
fires on every run with the same four-line picture, and everything is archived
locally. Nothing leaves the machine, so there is nothing to leak. Disable with
`DESKTOP_NOTIFICATIONS=0`.

### The local archive

Every run writes, regardless of which channels are configured:

| Path | What it is |
| --- | --- |
| `output/history.html` | every collected day, newest first — where a trend becomes visible |
| `output/daily/YYYY-MM-DD.txt` | exactly what that day's notification said |
| `output/dashboard.html` | today in full detail |
| `output/outbox/` | a copy of every message, so nothing is silently lost |
| `data/monitor.db` | the complete record, every raw reading |

Copies of both pages are also placed in a **`מוניטור AI` folder on the Desktop**
after every run, so there is nothing to hunt for.

Copies rather than shortcuts, deliberately: this project sits under a Hebrew
directory name, and neither Windows shortcut format survives it. A `.url` file
stores a percent-encoded URL that Explorer decodes with the system codepage,
producing a mangled path and a "cannot find" error; creating a `.lnk` through
COM fails on the same path. Copying the finished HTML sidesteps both. Redirect
with `report.publish_dir`, or turn it off with `report.publish: false`.

`history.html` is **rebuilt from stored data** on every run rather than appended
to, so correcting a formula corrects the whole record instead of leaving old
rows frozen at an old definition. Days where nothing was collected are omitted
rather than shown as empty rows — an empty row would imply we looked.

### Gmail App Password

For Gmail this needs an **App Password**, not your account password:

1. Google Account → Security → 2-Step Verification (must be on)
2. → App passwords → generate one for "Mail"
3. Put the 16-character value in `.env` as `SMTP_PASSWORD`

Until that is set, the digest is written to `output/outbox/` instead of being
sent, and the run logs that it did so. Nothing is ever silently dropped.

```
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=you@gmail.com
SMTP_PASSWORD=<app password>
ALERT_EMAIL_TO=you@gmail.com
```

## Usage

```bash
python run.py                    # collect, derive, evaluate, render, notify
python run.py --list-sources     # which collectors are live, and why not
python run.py --collect-only     # stop after collection
python run.py --no-collect       # recompute and re-render from stored data
python run.py --no-email         # everything except sending
python run.py --as-of 2026-08-01 # recompute an earlier date
python run.py --rebuild          # re-derive every stored day from raw, oldest first
python run.py --force            # run even if a collection finished minutes ago
make test                        # offline test suite, no network
```

`--rebuild` is what to run after a parser fix or a relabelling of raw rows
(for example `scripts/fix_together_column_shift.py`): a full normalisation, then
signals, states and quality day by day. Every read in the signal layer is
bounded by the day being computed, so a rebuilt day never sees its future. On
the current database (110 days) it takes about five minutes; a normal daily
run takes under ten seconds.

### When a site changes its layout

Every scraped page is archived for 120 days (`data/pages/`). After fixing a
parser, re-read the archive so the days it missed are recovered rather than
left as gaps:

```bash
python scripts/reread_archive.py              # dry run: what would change
python scripts/reread_archive.py --apply      # backs up, then writes
python run.py --rebuild --no-collect --no-email
```

Missing readings are inserted; a stored value the archived page contradicts is
corrected (`meta.corrected_from`); one the page does not support at all becomes
a NULL with an explanation. Nothing is deleted. In December this recovered
three weeks of Together, six of Nebius and five of Crusoe, and found one
misread: Crusoe B200 at $9.65 on 2026-10-22, a managed-inference price picked
up from the next table.

Re-running for the same date is a no-op: raw rows are keyed on
`(source, metric_key, ts)` and ignored on conflict, and everything downstream
is recomputed from raw.

## The three layers

```
raw_observations   immutable, append-only. One row per reading OR failure.
metrics_daily      one value per (date, metric_key), median of that day's readings.
signals_daily      derived signals, each with confidence and a history flag.
```

The raw layer is kept even where it looks redundant. Sources change their page
structure, and re-deriving from what was stored is the only way to repair
history afterwards.

## Signals

| Signal | Reads |
| --- | --- |
| `spread_spot_vs_reserved` | On-demand ÷ 31–90 day commitment (Together's published curve; 91–180 days was dropped on 2026-11-11, 31–90 has run unbroken since August). Widening = paying up for immediacy. |
| `spread_newgen_vs_oldgen` | B200 ÷ H100, as the median of per-provider ratios over providers quoting both. Old-generation decay is the base case; new-generation weakness is the signal. |
| `availability_index` | Composite scarcity, 0 = abundant, 100 = scarce. See below. |
| `token_volume_normalized` | Served completion tokens, one-day spikes quarantined, with a mix-shift flag. |
| `implied_token_revenue` | Volume × price. Volume up while this falls = margin compression. |
| `token_price_weighted` | Implied revenue ÷ the volume it covers: what a served output token actually cost. |
| `residual_gap` | Resale vs six-year straight line. Manual entry only. |
| `basket_relative` | Physical-layer basket − NVDA, 20 sessions. |

### How availability is measured

Only Vast.ai publishes a literal count of what is free. But **spot capacity is
unsold capacity**, so the spot-to-on-demand ratio is scarcity revealed through
price: when a fleet is full, spot bids rise toward the on-demand rate.

Five inputs, spanning consumer marketplace through hyperscaler:

| Input | Type | Weight |
| --- | --- | --- |
| Vast.ai rentable offer count | true count (`fact`) | 0.50 |
| Azure spot ÷ on-demand | revealed scarcity (`proxy`) | 0.20 |
| CoreWeave spot ÷ on-demand | revealed scarcity (`proxy`) | 0.20 |
| Nebius preemptible ÷ on-demand | revealed scarcity (`proxy`) | 0.10 |
| `Contact us` / `N/A` counts | binary sold-out (`proxy`) | context |

The count carries the most weight because it is the only input that is not a
price — see the caveat in `docs/LIMITATIONS.md`.

A component that has not moved in `axes.availability.info_window_days` (30) is
**left out**, not averaged in. A series that never changes sits at its own 50th
percentile forever; for the first two months the Azure and CoreWeave spot
ratios did exactly that and held 40% of the H100 index at 50. Dormant
components are listed on the card. The Vast input switches from offers to GPUs
(`availability.{sku}.vast.gpus`) once the GPU count has 60 days of its own,
and Vast readings carry their real timestamp, so the daily value is the median
of every run that day rather than whichever hour the machine woke at.

### How the price axis is measured

Not a cross-provider median. That moved 11% on 2026-09-23 because one scraper
broke, and again when Crusoe started listing a chip the others already had.
The axis is a **chain-linked index** over the neocloud tier
(`signals.chained_index`): each day is linked to the previous one through the
providers quoted on both, and moves by the mean of their log price changes. A
provider leaving or joining changes who is averaged, never the level.

**List prices only.** The Vast marketplace is excluded (`kind: marketplace`,
`axes.price.exclude_kinds`). With three list-price scrapers broken in November,
Vast was the only member that moved, so the price axis was one small market's
daily noise -- and that market's offer count is the availability axis. Two
axes reading one marketplace produced a one-day TRAINING_SPIKE on 2026-11-26.
The index now moves only when a provider publishes a new price; Vast's price is
shown beside it, as a 7-day median, for context. Repricings at least
`alerts.digest.reprice_min_pct` (5%) are listed by name in the daily mail.

## The state machine

| Price | Instances available | Tokens | State |
| --- | --- | --- | --- |
| ↑ | ↓ | ↑ | `DEMAND_TIGHTENING` |
| ↑ | ↓ | flat | `TRAINING_SPIKE` |
| ↓ | ↑ | ↑ | `SUPPLY_WAVE` |
| ↓ | ↑ | ↓ | `DEMAND_CRACK` |
| ↓ | ↓ | ↑ | `MARGIN_COMPRESSION` |
| any other combination, all axes readable | | | `NO_PATTERN` |

Note the sign convention: the table counts *instances available*, while
`availability_index` measures *scarcity*, which is its inverse. The code is
written in scarcity terms.

Rules: a state must hold **3 consecutive days** before it is confirmed and
alertable; one day with no evaluation at all (machine off) is skipped over, a
longer hole resets the streak. If any axis is missing, stale, or short of
history, the state is `UNDETERMINED` — two axes cannot separate falling demand
from arriving supply. If all three are readable but match none of the five
rows, it is `NO_PATTERN`: nothing to conclude, and nothing missing. Neither ever
confirms or alerts. Every transition is logged with the values that caused it.

**Mix shift.** The token axis is disabled for a day when one model accounts for
at least `mix_shift_share` of the *gross* change over the lookback (the sum of
absolute per-model changes) **and** the platform would read a different
direction without that model. The first version divided by the *net* change,
which is near zero on a quiet day, and disabled the axis on 56 of 64 days.

## Interpretation: the fact pack

The rules above answer "is today unusual?"; they cannot connect a slow trend
or say why prices rise while the stocks that sell them fall. That reading is
written by a language model, from numbers computed here:

1. `python scripts/analysis.py facts` -- `monitor/analysis.py` builds a fact
   pack (`output/analysis/facts_<date>.json`, ~25 KB): every metric with its
   trend over 7, 28 and 84 days; the price board (each provider's current
   price per GPU and leg, and the price 28 days earlier); Nebius live spot
   per GPU and region, with the hours spent at the floor; repricings;
   equities; data-quality issues; limitations. Every number is computed and
   rounded by code. GitHub publishes it after every run as
   `latest/facts.json` on the `reports` branch (see Scheduling).
2. The daily neocloud brief, a Claude Cowork routine, reads that file every
   morning and interprets it, with a weekly section on Sundays. It does the
   news, financing and valuation work; the monitor does the numbers.
3. `python scripts/analysis.py check <md>` lists every number in a text that
   the pack does not contain (dates must be YYYY-MM-DD; model names are not
   numbers). `publish <md>` also renders the checked text as an RTL page.

The model never sets a state or triggers an alert. Each dated fact pack stays
on the `reports` branch, so a reading can be checked later against what was
known at the time.

## Data quality

`monitor/quality.py` runs after the state machine and writes `quality_issues`,
which the dashboard shows under "בריאות הנתונים" and the mail puts in its first
lines when anything is an error:

- **A silent provider.** No price for `quality.provider_error_days` (2) days is
  an error that names the provider. Nebius was silent for four weeks as
  "gpu_prices: partial, 1 of 57 failed".
- **A page that changed shape.** Each scraped page leaves a `layout.{provider}`
  fingerprint (its header row, or the set of keys it produced). A change is an
  error even if every number still parses — the failure mode that let a new
  Together column shift every price one term to the left for six weeks.
- **Invariants:** spot or preemptible above on-demand; a commitment curve that
  rises with term; a new generation renting below the old at one provider; a
  thin OpenRouter panel; a quarantined token day.
- **Stale cells** in the price table are greyed with the date of their last
  reading, never shown as current.
- **Sharp repricings** (25% or more in a day) are listed for a glance: usually
  real -- CoreWeave raised B200 67% on 2026-12-01 -- but also the shape a
  misread takes.
- **Retired series** a provider stopped publishing on purpose are listed in
  `quality.retired_series` and no longer reported as dropped every day.
- A **key fingerprint** that only gains series (a provider listing a new chip)
  is information, not a layout error.

One digest is sent per day; later runs refresh the files without a new
notification (before, the changing Vast numbers sent two to five a day).
Collection waits up to 90 seconds for the network after a wake, and HTTP
requests retry connection errors, 429 and 5xx, honouring Retry-After.

Every scraped page is also kept, gzipped, in `data/pages/YYYY-MM-DD/` for
`gpu.pages_keep_days` (120), so a parser fix can be re-applied to history
instead of only relabelled.

## Warm-up: why it says INSUFFICIENT_HISTORY

No free source here offers backfill. The database starts empty and grows one
observation per day, so rolling-statistic signals are suppressed until they
have 60 daily observations of their own — about two months.

That is deliberate. A threshold computed from a five-day sample fires on noise,
and a monitor that cries wolf gets ignored. Equities are the exception; they
carry real history and `basket_relative` works immediately.

## Scheduling

**Where it runs:** GitHub Actions, in the public repository
`ronmichael619-bit/ai-signal-monitor` (`.github/workflows/daily.yml`), four
times a day at 02:17, 08:17, 14:17 and 20:17 UTC (GitHub often starts them up
to two hours late). No home computer needs to be
on. Each run:

1. runs the tests, then restores the database from the `monitor-db` release
   (`monitor.db.gz`; it refuses to start from an empty history) and the page
   archive from the Actions cache;
2. runs `python run.py --no-email` and `python scripts/analysis.py facts`;
3. stores the database back. The copy it replaces stays as
   `monitor-prev.db.gz`; a database that shrank or fails `PRAGMA quick_check`
   is not stored;
4. commits the results to the `reports` branch (`scripts/build_reports.py`):
   `latest/facts.json`, `latest/daily.txt`, `latest/snapshot.json`, the
   dashboard pages, `latest/meta.json` (each collector's last result), and one
   dated fact pack per day under `facts/`.

The daily neocloud brief reads
`https://raw.githubusercontent.com/ronmichael619-bit/ai-signal-monitor/reports/latest/facts.json`
instead of collecting prices itself. Nothing is mailed from GitHub.

The repository is public. The code, the database and the reports hold only
public data (price lists, OpenRouter token counts, stock closes), and no
secrets are needed. The page archive holds copies of third-party pages, so it
lives in the Actions cache, not in the public release.

To run it by hand: Actions, then daily-signal-run, then Run workflow. Tick
"force" to collect within 150 minutes of the previous run.

**Locally:** `python run.py`, `run.bat` or `make run` still work against a
local `data/monitor.db`, for debugging. To get the current database:
`gh release download monitor-db --repo ronmichael619-bit/ai-signal-monitor --pattern monitor.db.gz`,
then gunzip it into `data/`. Keep the old Windows task `AISignalMonitor`
(`scheduling/register_task.py`) disabled: two collectors writing two databases
drift apart.

Two rules hold wherever it runs:

- **One run at a time.** The lock in `data/run.lock` is created atomically; a
  run that finds a live run younger than 40 minutes stands down and exits 0.
  An older one is presumed wedged and is terminated. On GitHub the workflow's
  concurrency group does the same.
- **No pointless re-collection.** A run that finds a GPU collection newer than
  `collect.min_interval_minutes` (150) exits at once; `--force` overrides.

## Adding a collector

1. Subclass `Collector` in `monitor/collectors/`, implement `fetch(as_of)`
   returning `Observation` objects, and `enabled()` if it needs a key.
2. Register it in `monitor/collectors/__init__.py`.
3. Return `self.failure_row(...)` for partial failures so the gap explains itself.
4. Add a parser test against a captured payload — the network is never used in
   tests.

Failures are contained by the base class: a raising collector is logged, marked
`failed`, and the run continues.

## Tuning thresholds

Everything lives in `config/thresholds.yaml`, with the reasoning next to each
value. There are no absolute thresholds in the code — a level is judged against
each metric's own rolling history as a percentile or z-score, because what is
extreme for H100 is ordinary for B200.

The two you are most likely to touch:

- `history.min_observations` — lower it to get signals sooner, at the cost of
  firing on noise.
- `alerts.urgent.max_per_week` — the hard cap on urgent mail.

## Layout

```
run.py                     entry point
config/                    thresholds, sources, manual inputs
monitor/db.py              schema and the three layers
monitor/models.py          pydantic records; the epistemic tag lives here
monitor/collectors/        one module per source, all optional
monitor/signals.py         derivations, percentile/z-score machinery
monitor/states.py          the interpretation layer
monitor/quality.py         provider health, layout fingerprints, invariants
monitor/collectors/htmltable.py  header-aware HTML table reader
monitor/collectors/nebius_spot.py  Nebius live spot per GPU and region (public API)
monitor/alerts.py          digest and urgent, in Hebrew
monitor/notify.py          Notifier interface; email + file fallback
monitor/dashboard.py       Hebrew RTL dashboard
monitor/analysis.py        the fact pack and the number check
scripts/analysis.py        facts / check / publish
scripts/build_reports.py   assembles the reports branch after each run
.github/workflows/daily.yml  the scheduled run on GitHub
docs/FEASIBILITY.md        what each source actually offers, probed
docs/LIMITATIONS.md        what this system cannot see — read it
```

## Read this before acting on anything here

`docs/LIMITATIONS.md`. In particular: enterprise API contracts are invisible,
reserved capacity is invisible to spot pricing, and everything here is a sample
with a selection bias rather than a census.
