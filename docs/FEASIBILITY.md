# Phase 0 — Feasibility Report

**Date:** 2026-08-06 · **Status:** investigation complete, no collector code written
**Method:** live HTTP probes + robots.txt parsing + vendor documentation. Every claim below was
observed today unless marked *(verified in production)*, which means it ran daily for a month in
`neocloud-tracker` and is carried over as known-good.

**Read the two red flags first** (§0). They change what this system can honestly claim.

> **Addendum 2026-12-01 — November, from the page archive.**
> Together: "91-180 days" and "181+ days" became one "91+ days" column showing
> "Request Capacity" (2026-11-11), so the longest published term is now 31-90
> days; "Preemptible Compute" was renamed "Preemptible" (11-13); price cells now
> carry a "Checking…" placeholder; B200 and B300 were repriced up 13% and 15%
> (11-13). Nebius served three more layouts in three days (10-19 split tables,
> 10-20 on-demand only, from 10-21 one table again with the preemptible leg as
> "from $X"). Crusoe moved to a column-by-column layout (10-23) and from 11-03
> shows "Current on-demand" beside "New on-demand starting Dec 1, 2026" (H100
> $3.90 -> $4.50, H200 $4.29 -> $5.40). CoreWeave raised every on-demand price on
> 2026-12-01 (H100 +31%, H200 +29%, B200 +67%, GB200 +31%) and added B300
> on-demand. All parsers read every archived day; see scripts/reread_archive.py.
>
> **Addendum 2026-10-18 — two layout changes observed in production.**
> Together (A.2) now serves a fifth price column, "Preemptible Compute", in front
> of on-demand, and the short reserved term reads "3-30 days" instead of
> "7-30 days". Headers now:
> `Hardware | Preemptible Compute / Pay as you go | ON-Demand / Pay as you go |
> Reserved / 3-30 days | 31-90 | 91-180 | 181+`. Nebius (A.4) split its table
> into "NVIDIA GPU Instances" (on-demand, `GPU-hour`) and "Preemptible NVIDIA GPU
> Instances" (`Spot price, GPU-hour*`, quoted "from $X" — a floor, not a
> clearing price), and raised its on-demand list (H100 $3.85 → $4.50). Both
> parsers now read by header; the affected Together history was relabelled by
> `scripts/fix_together_column_shift.py`.

---

## 0. Two findings that constrain the design

### 0.1 The quantity axis is obtainable — but as revealed scarcity, not a stock count

SPEC §Phase 2 signal 3 says: *"Without it, price movement is unidentified and the system cannot
distinguish demand from supply."* Correct, and it was the main open risk. It is now resolved.

**Only one provider publishes a literal count.** Vast.ai is a marketplace, so offers are
enumerable per SKU. RunPod, Lambda, Together, CoreWeave, Nebius and Crusoe publish price lists and
nothing about stock.

**But counting instances is not the only way to measure scarcity — and probably not the best one.**
Spot/preemptible capacity *is* unsold capacity, so the spot-to-on-demand ratio is scarcity revealed
by price: when a fleet is full, spot bids rise toward the on-demand rate; when it is empty, spot
collapses. Four providers publish both legs for the same SKU, spanning both market tiers:

| Provider | Cheap leg | Reference leg | H100 ratio observed today |
|---|---|---|---|
| Azure *(keyless API, verified)* | Spot `ND96is_flex_H100_v5` $16.35/instance | On-demand `ND96is_H100_v5` $88.49/instance | **≈0.18** |
| CoreWeave | Spot $19.71/instance | On-demand $49.24/instance | **≈0.40** |
| Nebius | Preemptible $2.15/GPU-hr | On-demand $3.85/GPU-hr | **≈0.56** |
| Vast.ai | interruptible bid | on-demand `dph_total` | per-offer |

Azure's H100 spot at ~18% of on-demand is itself a reading: hyperscaler H100 capacity is not tight
today. Tracked daily, that ratio rising is a capacity-tightening signal that arrives without
needing to count anything.

**Composite design for `availability_index`** — five inputs, each stored separately with its own tag:

1. Vast.ai rentable offer count per SKU — direct count, `fact` (low-end marketplace)
2. Azure spot ÷ on-demand per SKU — revealed scarcity, `proxy` (hyperscaler tier)
3. CoreWeave spot ÷ on-demand per SKU — revealed scarcity, `proxy` (neocloud tier)
4. Nebius preemptible ÷ on-demand per SKU — revealed scarcity, `proxy`
5. Count of SKUs showing `Contact us` / `Spot Price: N/A` across all providers — binary sold-out
   indicator, `proxy`

This spans consumer marketplace, neocloud and hyperscaler tiers, so it is not hostage to Vast.ai's
idiosyncrasies. Each input remains individually visible on the dashboard, so a divergence between
tiers is readable rather than averaged away.

**Residual caution:** items 2–4 are prices, so the availability axis is not fully independent of the
price axis. A move driven purely by a spot-market repricing could light up both axes at once. The
state machine should therefore weight input 1 (a true count, independent of price) most heavily
when it is available, and the transition log must record which inputs drove the axis so false
positives are auditable.

### 0.2 Nothing here has history, except one paid source

Every free source is a **snapshot**. There is no backfill for GPU pricing, availability, or token
volume anywhere in the free tier. The system starts at zero and accumulates one point per day, so
the SPEC's 60-observation gate means **roughly two months before the first rolling-statistic
signal is valid**. The dashboard must say this loudly.

The single exception is Silicon Data, whose GPU Index API documents history **from 2024-09-01** —
about two years. That is the only route to a system that is useful on day one rather than in
October. See §A.9.

---

## A. GPU rental pricing and availability

### A.1 Vast.ai — *verified in production*

- **Endpoint:** `GET https://console.vast.ai/api/v0/bundles/?q=<url-encoded JSON>`
- **Auth:** none for search.
- **Query shape:** `{"gpu_name": {"in": ["H100 SXM","H100 NVL","H100 PCIE"]}, "rentable": {"eq": true}, "limit": 500}`.
  `gpu_name` is exact-match, so SKU spellings must be enumerated per model (`eq` on `"H100"` returns nothing).
- **Response:** `{"offers": [...]}`, each with `dph_total` (whole machine), `num_gpus`, `gpu_name`,
  `rentable`, `verified`. **Per-GPU price = `dph_total / num_gpus`** — this normalisation is mandatory.
- **Availability:** offer count per SKU. This is the quantity axis (§0.1).
- **Commitment tiers:** on-demand and interruptible/bid only. No term commitments.
- **robots.txt:** no `Disallow` rules for `*`. Path allowed.
- **Backfill:** none — current offers only.
- **Rate limit:** unpublished; one query per SKU per run has been well tolerated for a month.
- **Confidence: HIGH.** Stable JSON API, ran daily for a month without a shape change.

### A.2 Together AI — the most valuable new find

- **Page:** `https://www.together.ai/pricing` (prices present in served HTML, no JS needed)
- **robots.txt:** no `Disallow` rules for `*`. Allowed.
- **Why it matters:** it publishes a **full commitment term structure per SKU**, not a single
  reserved price. Observed today, headers read verbatim
  `Hardware | ON-Demand | Reserved | Pay as you go | 7-30 days | 31-90 days | 91-180 days | 181+ days`:

  | SKU | on-demand | 7–30d | 31–90d | 91–180d | 181d+ |
  |---|---|---|---|---|---|
  | HGX H100 | $3.99 | $3.69 | $3.45 | $3.19 | Contact us |
  | HGX H200 | $5.99 | $4.99 | $4.15 | $3.99 | Contact us |

  This is `spread_spot_vs_reserved` (SPEC signal 1) directly, and as a **curve** rather than one
  spread. It is also the closest public analogue to the contract-renewal-rate variable that
  motivated the original tracker — a term structure of what compute costs at increasing duration.
- **Caution:** the page contains **three** price tables — "Dedicated Inference" (HGX H100 $5.49),
  "GPU Clusters / On-demand" ($3.99), and the commitment table above. A collector must anchor on
  the commitment table's headers, not on the first `H100` match, or it will silently read the wrong
  market.
- **Backfill:** none.
- **Confidence: MEDIUM-HIGH** for parsing (clean labelled table), **MEDIUM** for stability
  (marketing page, no contract). High enough value to justify a fixture test that fails loudly.

### A.3 CoreWeave

- **Page:** `https://www.coreweave.com/pricing` · **robots.txt:** allowed (2 rules, non-matching)
- **Shape:** each SKU row carries labelled fields, e.g. for HGX H100:
  `On-Demand Price: $49.24 / Hour  Spot Price: $19.71 / Hour  Inference Single CPU Price: $6.16 / Hour`
- **Normalisation:** on-demand/spot are **per 8-GPU instance**; per-GPU H100 = $49.24/8 = **$6.16**,
  spot = $19.71/8 = **$2.46**. The "Inference Single CPU Price" equals the per-GPU on-demand rate,
  which is a useful cross-check on the divisor.
- **Tiers:** on-demand vs **spot** (not term-committed). Useful, but it answers a different question
  than Together's curve — label it as such, never merge the two into one "reserved" series.
- **Availability hint:** `Spot Price: N/A` observed on GB200 NVL72 and `Contact sales` on B300 —
  binary scarcity hint only.
- **Backfill:** none. **Confidence: MEDIUM-HIGH.**

### A.4 Nebius — *would have been mislabelled if assumed*

- **Page:** `https://nebius.com/prices` · **robots.txt:** allowed (8 rules, non-matching)
- **Two price columns per SKU.** The headers read
  `Item | vCPUs | RAM, GB | Preemptible, GPU-hour | On-demand, GPU-hour` — so the cheaper column is
  **preemptible, not reserved**. Observed: H100 $2.15 / $3.85; H200 $2.45 / $4.50; B200 $3.95 / $7.15;
  B300 $4.30 / $7.85.
- Nebius does describe committed pricing in prose ("Pay up to 35% less than on-demand rates by
  reserving large-scale clusters for multiple months") but **does not publish committed rates**.
- **Note:** had I assumed "lower column = reserved", signal 1 would have been inverted for this
  provider. Preemptible-vs-on-demand is its own spread and should be stored under its own key.
- **Backfill:** none. **Confidence: MEDIUM-HIGH.**

### A.5 Crusoe

- **Page:** `https://crusoe.ai/cloud/pricing/` · **robots.txt:** allowed (0 rules)
- On-demand per-GPU prices present and clean (`$3.90/GPU-hr` H100, `$4.29/GPU-hr` H200, A100 $2.30
  SXM / $2.00 PCIe). Reserved column is uniformly `Contact sales`.
- Separate "Tailored Deployments" table shows different numbers (H100 $5.50, H200 $6.00) — same
  multi-table hazard as Together.
- **Backfill:** none. **Confidence: MEDIUM.**

### A.6 RunPod — *verified in production*

- **Page:** `https://www.runpod.io/pricing` · **robots.txt:** allowed (0 rules)
- Prices embedded as JSON-LD `Product` blocks with `"@id": ".../#gpu-h100-sxm"` and a description
  carrying `Community Cloud $2.69/hr, Secure Cloud $2.99/hr`. Structured and per-GPU already.
- Two tiers = trust/isolation levels, **not** commitment terms. Commitment wording appears on the
  page but without published rates.
- **Confidence: MEDIUM-HIGH** (JSON-LD is more stable than visual layout).

### A.7 Lambda Labs — *verified in production*

- **Page:** `https://lambda.ai/service/gpu-cloud` · **robots.txt:** 5 rules for `*`, none matching this path.
- On-demand per-GPU prices in an HTML spec table (H100 SXM $3.99–$4.29 across 1×/2×/4×/8×
  configurations; the median across configurations is the right aggregate). Reserved wording present,
  rates not published.
- **Confidence: MEDIUM** — parsed by row-proximity regex, the most fragile extraction in the set.

### A.8 IREN Cloud — **no public pricing**

- **Page:** `https://iren.com/ai-cloud` · robots allowed · SKUs named (H100/H200/B200/B300/GB300)
  but **zero dollar figures in the page**. Sales-led model.
- **Verdict: unobtainable.** Notable because IREN is a holding: its own rental economics are not
  observable from outside. This belongs in `LIMITATIONS.md`.

### A.9 Silicon Data — paid, and the only source with history

- **Docs:** `https://docs.silicondata.com` (public, no signup needed to read) · robots allowed
- **Auth:** OAuth2 password flow → Bearer token; API keys are Application-bound and valid 1 year.
- **GPU Index API:** `POST /api/gpu-index/index`, **date range supported from 2024-09-01** —
  ~2 years of daily history. `index_version` is `hs` (hyperscaler) or `neo` (neocloud). Negative
  returned values mean "not yet generated", i.e. an explicit null convention we must respect rather
  than store as a price.
- **Forward curve:** `POST /api/gpu-forward/list` then `/download` — a genuine forward curve for GPU
  rental, per GPU type and forward date.
- **Also documented:** Token Index API, Token Price API (Pricebook + Market Pulse), RAM Index.
- **Gating:** GPU Index is **Plus/Professional tiers only**, and the subscription further restricts
  which `index_version` and which date range you may query. **Price is not published** — requires
  contacting them.
- **Confidence: HIGH** on data quality and documentation; **cost unknown**.
- **Recommendation:** this is the one purchase that would change the system's character, because it
  converts "wait two months for a valid signal" into "valid signal on day one" and supplies a
  forward curve no free source has. Worth a quote request before committing to Phase 1's warm-up.

### A.10 AWS / Azure — *verified in production*

- AWS static pricing JSON (`b0.p.awsstatic.com/pricing/2.0/.../ec2-ondemand-without-sec-sel/...`)
  — p5/p5en/p6-b200/p6-b300/p4d, per-instance, divide by GPU count. Cross-check held: p5.4xlarge
  (1 GPU) $6.88 = p5.48xlarge $55.04 / 8.
- Azure retail prices API (`prices.azure.com/api/retail/prices`, keyless, OData filter) — must
  filter `type == Consumption` and `unitOfMeasure == "1 Hour"` and exclude `Low Priority`, or
  reservation totals (~$551k) contaminate the series. Azure **does** expose reservation rows, so a
  genuine hyperscaler committed-vs-on-demand spread is available here.
- **Confidence: HIGH.**

---

### A.11 Nebius live spot — *verified 2026-12-01, collected*

- **Endpoint:** `GET https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series`
  with `filters.startTime`, `aggregation.granularity=GRANULARITY_HOUR_1`,
  `aggregation.method=METHOD_AVG_PRICE`, `pageSize=100`. **No auth.**
- **Shape:** `items[]`, one per (SKU, region): `computeInstance.platform`
  (`gpu-h100-sxm`, `gpu-b200-sxm-a`, ...), `region`, `points[]` of
  `{timestamp, value}` hourly, about a week back. 13 series on 2026-12-01 (H100,
  H200, B200, B300, RTX PRO 6000 across 9 regions).
- **Why it matters:** since 2026-09-22 Nebius no longer prints a preemptible rate
  (A.4); this feed is what replaced it. Hours resting on the floor ($0.79 Hopper,
  $0.99 Blackwell) measure idle capacity.
- **Collector:** `monitor/collectors/nebius_spot.py`, stores complete UTC days, so
  a fresh start has a week of history.

### A.12 Silicon Data and Ornn public pages — readable, deliberately not collected

Both publish their latest index values on public pages, probed 2026-12-01:

- **Ornn (OCPI):** `https://data.ornn.com/index.md` lists the latest settled values
  (H100 SXM, H200, B200, B300, A100, RTX PRO 6000 in $/GPU-hour, settled daily at
  00:00 ET) and the token indices ORNNTOKA/ORNNTOKO, as Markdown, free tier.
- **Silicon Data:** each page under `/products/silicon-index/<gpu>` embeds a
  7-day series (`{"date": ..., "price": ...}`) for the neocloud and hyperscaler
  segments (SDH100RT, SDB200RT, SDA100RT, H200, B300, MI300X).

They are not stored here because this repository and its database release are
public: a growing daily archive of a licensed index would be republished as a
free history. The daily neocloud brief reads both pages directly instead.

## B. Token demand — OpenRouter *(verified in production)*

- **Models pricing:** `GET https://openrouter.ai/api/v1/models` — documented, public, per-model
  `pricing.prompt` / `pricing.completion` per token, `context_length`, `canonical_slug`,
  `hugging_face_id` (the reliable open-weight signal). 340 models today. **Confidence: HIGH.**
- **Model volume:** `GET /api/frontend/v1/rankings/models?view=week|month|day` — per model, per day:
  `total_prompt_tokens`, `total_completion_tokens`, `count` (requests), `total_native_tokens_reasoning`,
  `total_native_tokens_cached`, `total_tool_calls`, and `variant` (`free` / `standard` / `thinking`)
  which gives the SPEC's required **paid/free split**. Undocumented frontend endpoint; robots.txt
  permits it (1 rule for `*`, non-matching).
- **The backfill trap, already paid for once:** a payload appears to carry weeks of dates, but only
  the **most recent completed day** is a full model panel (~429 models). Every other date holds 1–5
  rows, which are model *launch* dates, not daily totals. Summing them produced a "daily total" of
  114,002 tokens against a real 1.77T, and a 1.5-billion-percent rate of change. A completeness
  filter (keep a day only if its panel is ≥50 models and ≥50% of the widest day) is mandatory, and
  it is why **volume accrues one point per run**.
- **Partial-day rule:** rows dated today are half-counted; they must not be stored, or an
  append-only store freezes a partial figure as the day's total.
- **App volume:** `GET /api/frontend/v1/rankings/apps?view=week` → `{data: {day, week, month}}`,
  each a **top-20** list with `app`, `total_tokens`, `total_requests`, `rank`. These are cumulative
  window totals, not a daily series.
- **Concentration risk, measured:** the top app today is Hermes Agent at **1.5T tokens/day** — a
  meaningful share of the whole platform. A single app's churn would look exactly like a demand
  crack. This is the strongest argument for SPEC signal 4's mix-shift flag, and the app feed is what
  makes the flag computable.
- **`view=year`:** returns HTTP 400. No long-window option exists.
- **Backfill:** none. Wayback Machine holds rendered HTML of `/rankings`, but the page is
  client-rendered, so the numbers are not in the archived source. Not a viable backfill route.
- **Confidence: MEDIUM-HIGH** — data quality is excellent, but it is an internal endpoint with no
  stability contract. Must fail soft.

---

## C. Secondary-market hardware pricing — **UNOBTAINABLE**

Both routes are closed, and SPEC rule 4 says to stop rather than work around them.

1. **Scraping sold listings:** `https://www.ebay.com/robots.txt` contains `Disallow: /sch/`, which
   is the search path that serves completed/sold listings. 214 disallow rules for `*`. Automated
   access to that path is refused by the site. **Stop.**
2. **Official API:** the Marketplace Insights API is the only eBay API exposing sold data. It is a
   **Limited Release** API restricted to partners approved by eBay business units; independent
   developers requesting it are routinely declined, per eBay's own developer community threads.
   Realistically unavailable.

**Consequence:** SPEC signal 6 (`residual_gap`) cannot be built from eBay. Since residual value is,
as the SPEC notes, the variable every neocloud model depends on, I am not going to substitute a
weaker proxy silently. Options, for your decision:

- **(a) Drop signal 6.** Honest, and `LIMITATIONS.md` records why.
- **(b) Manual entry, tagged `manual`** — a `config/residual_observations.yaml` where you record
  broker or auction quotes when you encounter them, each with source and date. Low frequency,
  fully auditable, no ToS problem. This is my recommendation: it keeps the variable visible without
  pretending it is a live feed.
- **(c) Paid data.** Specialist hardware brokers sell price benchmarks; cost unknown, and I have
  not verified any specific vendor, so I am not recommending one I have not checked.

*Sources for the access finding:* [Marketplace Insights overview](https://developer.ebay.com/api-docs/buy/marketplace-insights/overview.html) · [community thread on non-partner access](https://community.ebay.com/t5/eBay-APIs-Talk-to-your-fellow/Access-to-sold-completed-listing-data-what-options-do-non/td-p/35398955/jump-to/first-unread-message) · [how to get access](https://forums.developer.ebay.com/questions/33253/marketplace-insights-api-how-do-i-get-access.html)

---

## D. Market context — equities

All 24 SPEC tickers resolve via `yfinance` with live prices and volume (probed today):

- **Neoclouds:** CRWV 89.89 · IREN 38.89 · NBIS 218.99 · APLD 29.87 · WULF 18.07 · CLSK 13.50 ·
  CIFR 18.71 · NUAI 5.18 · GRRR 12.00 · DGXX 3.75
- **Physical layer:** VRT 277.94 · ETN 447.28 · GEV 1017.96 · MOD 194.61 · FIX 1737.00 ·
  IESC 784.03 · CLS 362.76 · FN 522.22 · APH 172.24
- **Reference:** NVDA 219.22 · SMCI 30.32 · TSM 414.00 · MU 893.19

**Liquidity flags:** GRRR (814k shares) and IESC (173k) are thin relative to the rest; single-day
moves there are noisier and should not swing `basket_relative` much. Suggest median-based basket
aggregation rather than mean, which the SPEC's percentile discipline already favours.

**One addition to confirm:** `CORZ` (21.77) is in your holdings but absent from the SPEC list. I
included it in the probe and it resolves. Say whether to keep it.

**Backfill:** full multi-year daily history. **Confidence: HIGH.** This is context, not signal.

---

## E. Connected supply (MW) — design only, no collector

Confirmed as the SPEC frames it: not scrapable daily. Announcements are press releases and 8-K
exhibits with inconsistent wording, and "announced" vs "contracted" vs "energized" are three
different numbers that vendors deliberately blur.

**Design:** `config/connected_mw.yaml`, human-maintained, one entry per (company, site, milestone)
carrying `mw`, `status` ∈ {announced, contracted, energized}, `source_url`, `as_of`, and a verbatim
`quote`. Everything derived from it is tagged `manual`. It is the denominator, never a live feed.

Cheap automated assist available at Phase 1 if wanted: the existing EDGAR 8-K poller already
detects new filings for these tickers and could flag ones whose text contains MW figures, so you
get a prompt to update the file rather than an automatic (and probably wrong) parse.

---

## Summary and what I need from you

| # | Source | Verdict | Backfill | Confidence |
|---|---|---|---|---|
| A1 | Vast.ai price + **availability** | build | none | HIGH |
| A2 | Together AI **commitment curve** | build — highest value | none | MED-HIGH |
| A3 | CoreWeave on-demand vs spot | build | none | MED-HIGH |
| A4 | Nebius preemptible vs on-demand | build (relabelled) | none | MED-HIGH |
| A5 | Crusoe on-demand | build | none | MED |
| A6 | RunPod (JSON-LD) | build | none | MED-HIGH |
| A7 | Lambda | build, fragile | none | MED |
| A8 | IREN Cloud | **drop** — no public prices | — | — |
| A9 | Silicon Data | **your call** — paid, only real history + forward curve | 2024-09-01 | HIGH |
| A10 | AWS / Azure | build | none | HIGH |
| B | OpenRouter models + volume + apps | build | none | MED-HIGH |
| C | eBay secondary market | **blocked** — robots + Limited Release | — | — |
| D | Equities (24 tickers) | build | full | HIGH |
| E | Connected MW | manual YAML | — | `manual` |

### Can the system do what it is meant to do?

Signal by signal, against SPEC Phase 2:

| # | Signal | Buildable? |
|---|---|---|
| 1 | `spread_spot_vs_reserved` | **yes** — Together's full term curve; Azure reservations; CoreWeave/Nebius spot legs |
| 2 | `spread_newgen_vs_oldgen` | **yes** — B200/B300/GB200 and H100/H200 priced across 6+ providers |
| 3 | `availability_index` | **yes**, as the 5-input composite in §0.1 |
| 4 | `token_volume_normalized` | **yes** — incl. free/paid split and the mix-shift flag via the apps feed |
| 5 | `implied_token_revenue` | **yes** — volume × price, both per model, same source |
| 6 | `residual_gap` | **no** — eBay closed both ways; manual entry or drop |
| 7 | `basket_relative` | **yes** — all 24 tickers resolve, full history |

**Verdict: 6 of 7 signals, and all three state-machine axes.** The interpretive core the SPEC cares
about — separating a demand crack from a supply wave — is reachable. The one casualty is residual
value, which is real but is a hardware-resale question rather than a demand/supply-inflection one.

The binding constraint is **time, not access**: the free tier has no history, so rolling-statistic
signals stay `INSUFFICIENT_HISTORY` for ~60 days. Silicon Data is the only lever that shortens that.

**Decisions I need before Phase 1:**

1. **Silicon Data** — request a quote? It is the difference between a system that signals in two
   months and one that signals now, and it is the only forward curve available anywhere.
2. **`residual_gap`** — drop it (a), or manual YAML (b)? I recommend (b).
3. **Availability axis** — accept that it is Vast.ai-only, with the state machine labelling it as
   such? Alternative is to weaken the SPEC's 3-axis requirement, which I do not recommend.
4. **CORZ** — keep in the basket?

No collector code will be written until you confirm.
