"""GPU rental pricing, commitment terms, and availability.

Everything is normalised to USD per GPU-hour before storage. Providers quote
per instance (an AWS p5.48xlarge is eight H100s in one number), so raw list
prices are not comparable.

Three families of reading come out of here, and they must not be conflated:

  price.{sku}.{provider}.ondemand       what you pay for immediacy
  price.{sku}.{provider}.commit_{term}  what you pay to commit for a term
  price.{sku}.{provider}.spot           what unsold capacity clears at

The spot and preemptible legs feed the availability axis rather than the price
axis: spot capacity *is* unsold capacity, so its ratio to on-demand is scarcity
revealed by price. See docs/FEASIBILITY.md 0.1.

Each provider is fetched independently; one broken page costs that provider's
readings for the day and nothing else.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import shutil
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from monitor.collectors.base import BROWSER_UA, Collector, get, make_client, payload_hash
from monitor.collectors.htmltable import extract_tables
from monitor.models import Observation, Tag

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
#: One gzipped copy of every scraped page per day. The raw layer stores parsed
#: values only, so without the page itself a parser bug can be relabelled
#: afterwards but never re-read. See docs/LIMITATIONS.md, "Scrapers rot".
PAGES_DIR = ROOT / "data" / "pages"
PAGES_KEEP_DAYS = 120

VAST_URL = "https://console.vast.ai/api/v0/bundles/"
TOGETHER_URL = "https://www.together.ai/pricing"
COREWEAVE_URL = "https://www.coreweave.com/pricing"
NEBIUS_URL = "https://nebius.com/prices"
CRUSOE_URL = "https://crusoe.ai/cloud/pricing/"
RUNPOD_URL = "https://www.runpod.io/pricing"
LAMBDA_URL = "https://lambda.ai/service/gpu-cloud"
AWS_URL = (
    "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/"
    "ec2-ondemand-without-sec-sel/US%20East%20(N.%20Virginia)/Linux/index.json"
)
AZURE_URL = "https://prices.azure.com/api/retail/prices"

#: GPUs per instance, needed to reach a per-GPU rate.
AWS_INSTANCES: dict[str, tuple[str, int]] = {
    "p5.4xlarge": ("h100", 1),
    "p5.48xlarge": ("h100", 8),
    "p5e.48xlarge": ("h200", 8),
    "p5en.48xlarge": ("h200", 8),
    "p6-b200.48xlarge": ("b200", 8),
    "p6-b300.48xlarge": ("b300", 8),
    "p4d.24xlarge": ("a100", 8),
    "p4de.24xlarge": ("a100", 8),
}

AZURE_SKUS: dict[str, tuple[str, int]] = {
    "Standard_ND96isr_H100_v5": ("h100", 8),
    "Standard_ND96is_H100_v5": ("h100", 8),
    "Standard_ND96is_flex_H100_v5": ("h100", 8),
    "Standard_ND96is_H200_v5": ("h200", 8),
    "Standard_ND96isr_H200_v5": ("h200", 8),
    "Standard_ND96isr_B200_v6": ("b200", 8),
    "Standard_ND96asr_v4": ("a100", 8),
    "Standard_ND96amsr_A100_v4": ("a100", 8),
    "Standard_ND96ams_A100_v4": ("a100", 8),
    "Standard_ND96asr_A100_v4": ("a100", 8),
}

#: Sanity band for a per-GPU hourly rate. Anything outside is a parse error,
#: not a price -- a page redesign otherwise poisons the series silently.
MIN_RATE, MAX_RATE = 0.05, 200.0


def _ts(as_of: date) -> datetime:
    return datetime.combine(as_of, datetime.min.time(), tzinfo=timezone.utc)


def classify(label: str, skus: dict[str, list[str]]) -> str | None:
    """Map a provider's label onto a canonical SKU key.

    Matching is bounded on the left so that "GH200" is not read as "H200" and
    "GB200" is not read as "B200" -- those are different chips at different
    prices, and a substring match silently merges their series.
    """
    upper = (label or "").upper().replace("-", " ")
    # Longest token first, so GB200/GH200 win over B200/H200.
    candidates = sorted(
        ((key, t.upper()) for key, tokens in skus.items() for t in tokens),
        key=lambda kt: len(kt[1]), reverse=True,
    )
    for key, token in candidates:
        if re.search(rf"(?<![A-Z0-9]){re.escape(token)}(?![A-Z0-9])", upper):
            return key
    return None


def _median(values: list[float]) -> float | None:
    clean = [v for v in values if v and MIN_RATE <= v <= MAX_RATE]
    return statistics.median(clean) if clean else None


def _obs(metric_key: str, as_of: date, value: float | None, *, source: str,
         tag: Tag = Tag.FACT, unit: str = "usd_per_gpu_hour",
         meta: dict[str, Any] | None = None, digest: str | None = None) -> Observation:
    return Observation(
        source=source, metric_key=metric_key, ts=_ts(as_of), value=value,
        unit=unit, tag=tag, meta=meta or {}, raw_payload_hash=digest,
        collector_version="1",
    )


def _now_ts(as_of: date) -> datetime:
    """The day's date with the actual time of the reading.

    Used for series that move intraday (the Vast marketplace). With a midnight
    timestamp only the first run of the day survives `INSERT OR IGNORE`, so the
    day's value was whatever the hour the machine happened to wake at; with the
    real time every run is kept and the daily layer takes their median.
    """
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return datetime.combine(as_of, now.time(), tzinfo=timezone.utc)


def layout_obs(provider: str, as_of: date, signature: str) -> Observation:
    """Fingerprint of a page's structure, so a redesign is noticed even when
    the parser still finds plausible numbers in it."""
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()
    return Observation(
        source=provider, metric_key=f"layout.{provider}", ts=_ts(as_of),
        value=float(int(digest[:12], 16)), unit="hash", tag=Tag.FACT,
        meta={"signature": signature[:2000]}, raw_payload_hash=digest[:16],
        collector_version="2",
    )


def archive_page(provider: str, as_of: date, text: str) -> None:
    """Keep the first copy of each page per day, gzipped. Never fails the run."""
    try:
        day_dir = PAGES_DIR / as_of.isoformat()
        path = day_dir / f"{provider}.html.gz"
        if path.exists():
            return
        day_dir.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        log.debug("could not archive the %s page: %s", provider, exc)


def prune_pages(as_of: date, keep_days: int = PAGES_KEEP_DAYS) -> None:
    cutoff = (as_of - timedelta(days=keep_days)).isoformat()
    try:
        for child in PAGES_DIR.iterdir():
            if child.is_dir() and child.name < cutoff:
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass


def _plain_text(html: str) -> str:
    """Flatten HTML into ` | ` separated cells.

    Nested markup produces runs like `| | |` with stray whitespace and
    non-breaking spaces between them. Those runs are collapsed to a single
    separator so a row reads as `Label | $1.23 | $4.56` -- otherwise every
    table regex has to anticipate arbitrary padding, which is how the first
    version of these parsers silently matched nothing.
    """
    t = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<style.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<(td|th|li|h[1-6]|p|div|span|tr)\b[^>]*>", " | ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = (t.replace("&nbsp;", " ").replace("\xa0", " ").replace("&amp;", "&")
          .replace("&ndash;", "-").replace("&#x27;", "'").replace("&mdash;", "-")
          .replace("—", "-").replace("–", "-"))
    t = re.sub(r"\s+", " ", t)
    return re.sub(r"(?:\|\s*)+\|", "|", t).replace("|", " | ")


# ---------------------------------------------------------------------------
# Vast.ai -- price and the only true availability count
# ---------------------------------------------------------------------------


def fetch_vast(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    out: list[Observation] = []
    names = (cfg.get("names") or {})
    limit = int(cfg.get("max_results") or 500)
    for sku in skus:
        wanted = names.get(sku)
        if not wanted:
            continue
        query = {"gpu_name": {"in": list(wanted)}, "rentable": {"eq": True}, "limit": limit}
        resp = get(client, VAST_URL, params={"q": json.dumps(query)}, retries=1)
        offers = resp.json().get("offers") or []
        digest = payload_hash(len(offers))
        ts = _now_ts(as_of)

        rates: list[float] = []
        gpu_count = verified_gpus = 0
        by_name: dict[str, int] = {}
        for offer in offers:
            dph, gpus = offer.get("dph_total"), offer.get("num_gpus") or 1
            if dph and gpus > 0:
                rates.append(float(dph) / int(gpus))
                gpu_count += int(gpus)
                if offer.get("verified"):
                    verified_gpus += int(gpus)
                name = str(offer.get("gpu_name") or "?")
                by_name[name] = by_name.get(name, 0) + int(gpus)

        def obs(key: str, value: float, **kw) -> Observation:
            o = _obs(key, as_of, value, source="vast", digest=digest, **kw)
            return o.model_copy(update={"ts": ts, "collector_version": "2"})

        median = _median(rates)
        if median is not None:
            out.append(obs(f"price.{sku}.vast.ondemand", median,
                           meta={"offers": len(rates), "skus": list(wanted),
                                 "gpus_by_name": by_name,
                                 "basis": "rentable marketplace offers, per GPU"}))
        # Availability: a real count, not a price. This is the only input to the
        # availability axis that is independent of the price axis.
        out.append(obs(f"availability.{sku}.vast.listings", float(len(rates)),
                       unit="offers", tag=Tag.FACT,
                       meta={"note": "rentable offers; rising supply implies falling utilisation",
                             "truncated": len(offers) >= limit}))
        # An 8-GPU machine is eight GPUs of idle capacity, not one. Offers stay
        # stored for continuity; the index moves to GPUs once this series has
        # its own history (see signals.availability_index).
        out.append(obs(f"availability.{sku}.vast.gpus", float(gpu_count),
                       unit="gpus", tag=Tag.FACT,
                       meta={"verified_gpus": verified_gpus, "gpus_by_name": by_name,
                             "truncated": len(offers) >= limit}))
    return out


# ---------------------------------------------------------------------------
# Together AI -- the commitment term structure
# ---------------------------------------------------------------------------

#: Term structure, shortest commitment first. Prices must not rise along it.
TOGETHER_CURVE = ["ondemand", "commit_7_30d", "commit_31_90d", "commit_91_180d", "commit_181d_plus"]


def together_term(labels: tuple[str, ...]) -> str | None:
    """Map a column's stacked header labels onto a storage key.

    The short reserved term was "7-30 days" until September 2026 and is
    "3-30 days" now; both are stored as `commit_7_30d` so the series stays
    continuous, and the printed label travels in `meta`.
    """
    text = " ".join(labels).lower()
    if "preemptible" in text:
        return "preemptible"
    if re.search(r"on[\s-]?demand", text):
        return "ondemand"
    if re.search(r"\b\d+\s*-\s*30\s*days", text):
        return "commit_7_30d"
    if re.search(r"31\s*-\s*90", text):
        return "commit_31_90d"
    if re.search(r"91\s*-\s*180", text):
        return "commit_91_180d"
    if re.search(r"181\s*\+", text):
        return "commit_181d_plus"
    return None


def _money(text: str) -> float | None:
    m = re.fullmatch(r"\$\s*([0-9]+(?:\.[0-9]+)?)", (text or "").strip())
    return float(m.group(1)) if m else None


def term_structure_violation(prices: dict[str, float]) -> str | None:
    """Longer commitments must not cost more; spot-like tiers must not exceed
    on-demand. A violation is a parse error until proven otherwise -- it is
    exactly the shape a one-column slip produces."""
    curve = [(t, prices[t]) for t in TOGETHER_CURVE if t in prices]
    for (t1, p1), (t2, p2) in zip(curve, curve[1:]):
        if p2 > p1 + 1e-9:
            return f"{t2} ({p2:.2f}) is above {t1} ({p1:.2f})"
    if "preemptible" in prices and "ondemand" in prices \
            and prices["preemptible"] > prices["ondemand"] + 1e-9:
        return f"preemptible ({prices['preemptible']:.2f}) is above ondemand ({prices['ondemand']:.2f})"
    return None


def parse_together(html: str, skus: dict, as_of: date) -> list[Observation]:
    """Read the commitment table, column by column header.

    The page carries several price tables (dedicated inference, cluster
    on-demand, the commitment table). The commitment table is the one whose
    headers include both an on-demand column and a 91-180 day column, and each
    price is read from the column whose header names its term -- never from
    its position, which is how a new "Preemptible Compute" column once shifted
    every stored price one term to the left.
    """
    table = None
    for candidate in extract_tables(html):
        terms = [together_term(lab) for lab in candidate.column_labels()]
        if "ondemand" in terms and "commit_91_180d" in terms:
            table = candidate
            break
    if table is None:
        log.info("together: commitment table not found -- layout changed")
        return []

    labels = table.column_labels()
    terms = [together_term(lab) for lab in labels]
    signature = table.signature()
    digest = payload_hash(signature)
    out: list[Observation] = [layout_obs("together", as_of, signature)]
    unknown = [" / ".join(lab) for lab, t in zip(labels[1:], terms[1:]) if t is None]
    if unknown:
        log.info("together: ignoring unrecognised column(s): %s", ", ".join(unknown))

    for row in table.body_rows:
        if not row:
            continue
        sku = classify(row[0].text, skus)
        if not sku:
            continue
        prices: dict[str, float] = {}
        printed: dict[str, str] = {}
        for idx, cell in enumerate(row[1:], start=1):
            term = terms[idx] if idx < len(terms) else None
            price = _money(cell.text)
            if term and price is not None and MIN_RATE <= price <= MAX_RATE:
                prices[term] = price
                printed[term] = " / ".join(labels[idx])
        if not prices:
            continue
        problem = term_structure_violation(prices)
        if problem:
            log.warning("together: %s term structure rejected -- %s", sku, problem)
            out.append(Observation(
                source="together", metric_key=f"price.{sku}.together.term_check",
                ts=_ts(as_of), value=None, tag=Tag.FACT, collector_version="2",
                error=f"term structure not monotonic: {problem}",
            ))
            continue
        for term, price in prices.items():
            out.append(_obs(
                f"price.{sku}.together.{term}", as_of, price, source="together",
                tag=Tag.PROXY if term == "preemptible" else Tag.FACT,
                meta={"basis": "published commitment table, per GPU per hour",
                      "term": term, "column": printed[term]},
                digest=digest,
            ).model_copy(update={"collector_version": "2"}))
    if len(out) == 1:
        log.info("together: commitment table found but no rows parsed")
    return out


def fetch_together(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, TOGETHER_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("together", as_of, html)
    return parse_together(html, skus, as_of)


# ---------------------------------------------------------------------------
# CoreWeave -- on-demand and spot on the same row
# ---------------------------------------------------------------------------


def parse_coreweave(html: str, skus: dict, as_of: date) -> list[Observation]:
    text = _plain_text(html)
    digest = payload_hash(len(text))
    out: list[Observation] = []
    seen: set[tuple[str, str]] = set()

    # "NVIDIA HGX H100 | On-Demand Price: $49.24 / Hour Spot Price: $19.71 / Hour
    #  Inference Single CPU Price: $6.16 / Hour"
    # After flattening the row reads:
    #   NVIDIA HGX H100 | On-Demand Price: | $49.24 / Hour | Spot Price: | $19.71 / Hour
    #   | Inference Single CPU Price: | $6.16 / Hour
    # An empty value (Contact sales) leaves the cell blank, which must parse to None.
    pattern = re.compile(
        r"(HGX\s+[A-Z0-9]+|GB\d+\s*NVL\d*|RTX\s+PRO\s+\d+)"
        r".{0,120}?On-Demand Price:\s*\|?\s*(?P<od>\$[\d.,]+)?\s*/\s*Hour"
        r"\s*\|?\s*Spot Price:\s*\|?\s*(?P<spot>\$[\d.,]+|N/A)?\s*/\s*Hour"
        r"(?:\s*\|?\s*Inference Single (?:CPU|GPU) Price:\s*\|?\s*(?P<single>\$[\d.,]+)?\s*/\s*Hour)?",
        re.I | re.S,
    )
    for m in pattern.finditer(text):
        sku = classify(m.group(1), skus)
        if not sku:
            continue

        # The single-GPU inference rate reveals the divisor when present.
        single = m.group("single")
        single_val = float(single.strip("$").replace(",", "")) if single and "$" in single else None
        od_raw = m.group("od")
        od_val = float(od_raw.strip("$").replace(",", "")) if od_raw and "$" in od_raw else None
        gpus = 8
        if single_val and od_val and single_val > 0:
            ratio = round(od_val / single_val)
            if ratio in (1, 2, 4, 8, 16, 72):
                gpus = ratio

        if od_val and ("ondemand", sku) not in seen:
            per_gpu = od_val / gpus
            if MIN_RATE <= per_gpu <= MAX_RATE:
                seen.add(("ondemand", sku))
                out.append(_obs(f"price.{sku}.coreweave.ondemand", as_of, per_gpu,
                                source="coreweave",
                                meta={"instance_price": od_val, "gpus_per_instance": gpus},
                                digest=digest))

        spot_raw = m.group("spot")
        if spot_raw and "$" in spot_raw and ("spot", sku) not in seen:
            per_gpu = float(spot_raw.strip("$").replace(",", "")) / gpus
            if MIN_RATE <= per_gpu <= MAX_RATE:
                seen.add(("spot", sku))
                out.append(_obs(f"price.{sku}.coreweave.spot", as_of, per_gpu,
                                source="coreweave", tag=Tag.PROXY,
                                meta={"gpus_per_instance": gpus,
                                      "note": "unsold capacity; feeds the availability axis"},
                                digest=digest))
        elif spot_raw and "N/A" in spot_raw.upper() and ("soldout", sku) not in seen:
            # Sold out is a scarcity reading, recorded as a binary proxy.
            seen.add(("soldout", sku))
            out.append(_obs(f"availability.{sku}.coreweave.soldout", as_of, 1.0,
                            source="coreweave", unit="bool", tag=Tag.PROXY,
                            meta={"note": "spot price shown as N/A"}, digest=digest))
    return out


def fetch_coreweave(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, COREWEAVE_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("coreweave", as_of, html)
    return parse_coreweave(html, skus, as_of)


# ---------------------------------------------------------------------------
# Nebius -- preemptible vs on-demand (NOT reserved)
# ---------------------------------------------------------------------------


_NEBIUS_ROW = re.compile(
    r"(HGX\s+[A-Z0-9]+|GB\d+\s*NVL\d*)\s*\|\s*[\d-]+\s*\|\s*[\d-]+\s*\|\s*(from\s+)?\$([0-9]+(?:\.[0-9]+)?)",
    re.I,
)


def parse_nebius(html: str, skus: dict, as_of: date) -> list[Observation]:
    """Two layouts are understood, and anything else is refused.

    Until 2026-09-22 one table carried `Preemptible, GPU-hour` and
    `On-demand, GPU-hour` side by side. Since then the page has two separate
    tables: "NVIDIA GPU Instances" (a single `GPU-hour` column, on-demand) and
    "Preemptible NVIDIA GPU Instances" (`Spot price, GPU-hour*`, quoted as
    "from $X"). The spot figure is a floor, not a clearing price, so it is
    stored under its own key and kept out of the preemptible series.

    Reading a cheaper column as "reserved" would invert the commitment spread,
    so the header is verified before any row is parsed.
    """
    text = _plain_text(html)
    if re.search(r"Preemptible,\s*GPU-hour", text, re.I):
        return _parse_nebius_combined(text, skus, as_of)

    ondemand_at = re.search(r"NVIDIA GPU Instances\s*\|\s*Item\s*\|\s*vCPUs\s*\|\s*RAM,\s*GB\s*\|\s*GPU-hour",
                            text, re.I)
    spot_at = re.search(r"Preemptible NVIDIA GPU Instances\s*\|\s*Item\s*\|\s*vCPUs\s*\|\s*RAM,\s*GB"
                        r"\s*\|\s*Spot price,\s*GPU-hour", text, re.I)
    if not ondemand_at:
        log.info("nebius: no recognised price table header -- layout changed")
        return []

    signature = " || ".join(m.group(0) for m in (ondemand_at, spot_at) if m)
    digest = payload_hash(signature)
    out: list[Observation] = [layout_obs("nebius", as_of, signature)]

    end = spot_at.start() if spot_at and spot_at.start() > ondemand_at.end() else len(text)
    seen: set[str] = set()
    for m in _NEBIUS_ROW.finditer(text[ondemand_at.end():end]):
        sku = classify(m.group(1), skus)
        price = float(m.group(3))
        if not sku or sku in seen or m.group(2) or not (MIN_RATE <= price <= MAX_RATE):
            continue
        seen.add(sku)
        out.append(_obs(f"price.{sku}.nebius.ondemand", as_of, price, source="nebius",
                        meta={"basis": "published on-demand, per GPU-hour", "layout": "split"},
                        digest=digest))

    if spot_at:
        section = text[spot_at.end(): spot_at.end() + 3000]
        stop = re.search(r"CPU-only instances", section, re.I)
        section = section[: stop.start()] if stop else section
        seen_spot: set[str] = set()
        for m in _NEBIUS_ROW.finditer(section):
            sku = classify(m.group(1), skus)
            price = float(m.group(3))
            if not sku or sku in seen_spot or not (MIN_RATE <= price <= MAX_RATE):
                continue
            seen_spot.add(sku)
            out.append(_obs(f"price.{sku}.nebius.spot_from", as_of, price, source="nebius",
                            tag=Tag.PROXY,
                            meta={"note": "advertised spot floor ('from $X'), not a clearing "
                                          "price; not part of the availability composite",
                                  "layout": "split"},
                            digest=digest))
    return out


def _parse_nebius_combined(text: str, skus: dict, as_of: date) -> list[Observation]:
    """The pre-2026-09-22 layout: preemptible and on-demand on one row."""
    digest = payload_hash(len(text))
    out: list[Observation] = []
    seen: set[str] = set()
    # Row: NVIDIA HGX H100 | 16 | 200 | $2.15 | $3.85
    #      (vCPUs and RAM sit between the label and the two price cells)
    for m in re.finditer(
        r"(HGX\s+[A-Z0-9]+|GB\d+\s*NVL\d*)((?:\s*\|\s*[\d.,-]+)*)\s*\|\s*\$([0-9.]+)\s*\|\s*\$([0-9.]+)",
        text, re.I,
    ):
        sku = classify(m.group(1), skus)
        if not sku or sku in seen:
            continue
        preempt, ondemand = float(m.group(3)), float(m.group(4))
        if not (MIN_RATE <= preempt <= MAX_RATE and MIN_RATE <= ondemand <= MAX_RATE):
            continue
        seen.add(sku)
        out.append(_obs(f"price.{sku}.nebius.ondemand", as_of, ondemand, source="nebius",
                        meta={"basis": "published on-demand, per GPU-hour"}, digest=digest))
        out.append(_obs(f"price.{sku}.nebius.preemptible", as_of, preempt, source="nebius",
                        tag=Tag.PROXY,
                        meta={"note": "preemptible, not a term commitment; "
                                      "feeds the availability axis"},
                        digest=digest))
    return out


def fetch_nebius(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, NEBIUS_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("nebius", as_of, html)
    return parse_nebius(html, skus, as_of)


# ---------------------------------------------------------------------------
# Crusoe / RunPod / Lambda -- on-demand only
# ---------------------------------------------------------------------------


def parse_crusoe(html: str, skus: dict, as_of: date) -> list[Observation]:
    text = _plain_text(html)
    digest = payload_hash(len(text))
    out, seen = [], set()
    # Row: NVIDIA H100 | 80GB | HGX | $3.90/GPU-hr | Contact sales
    # Columns are `On-demand` then `Current spot`; spot is usually "Contact sales".
    # Kept as a single bounded quantifier -- a nested one backtracks
    # catastrophically on this page and hangs the run.
    row = re.compile(
        r"NVIDIA\s+([A-Z0-9]+)[^$]{0,80}?\$([0-9]+\.[0-9]{2})\s*/\s*GPU-hr", re.I
    )
    spot_next = re.compile(r"^\s*\|\s*\$([0-9]+\.[0-9]{2})\s*/\s*GPU-hr", re.I)
    for m in row.finditer(text):
        sku = classify(m.group(1), skus)
        price = float(m.group(2))
        if not sku or sku in seen or not (MIN_RATE <= price <= MAX_RATE):
            continue
        seen.add(sku)
        out.append(_obs(f"price.{sku}.crusoe.ondemand", as_of, price, source="crusoe",
                        meta={"basis": "published on-demand, per GPU-hr"}, digest=digest))
        # The spot column, when it carries a number rather than "Contact sales".
        tail = spot_next.match(text[m.end(): m.end() + 40])
        if tail and MIN_RATE <= float(tail.group(1)) <= MAX_RATE:
            out.append(_obs(f"price.{sku}.crusoe.spot", as_of, float(tail.group(1)),
                            source="crusoe", tag=Tag.PROXY,
                            meta={"note": "unsold capacity; feeds the availability axis"},
                            digest=digest))
    return out


def fetch_crusoe(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, CRUSOE_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("crusoe", as_of, html)
    return parse_crusoe(html, skus, as_of)


_RUNPOD_RE = re.compile(
    r'"@id":\s*"https://www\.runpod\.io/pricing/#gpu-([a-z0-9-]+)"[^}]*?"description":\s*"([^"]+)"'
)
_PRICE_HR = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)/hr")


def parse_runpod(html: str, skus: dict, as_of: date) -> list[Observation]:
    """RunPod publishes per-GPU prices inside JSON-LD product blocks."""
    buckets: dict[str, list[float]] = {}
    for m in _RUNPOD_RE.finditer(html):
        sku = classify(m.group(1), skus)
        if sku:
            buckets.setdefault(sku, []).extend(float(p) for p in _PRICE_HR.findall(m.group(2)))
    digest = payload_hash(len(html))
    return [
        _obs(f"price.{sku}.runpod.ondemand", as_of, median, source="runpod",
             meta={"quotes": len(prices),
                   "basis": "median across community and secure tiers"}, digest=digest)
        for sku, prices in buckets.items()
        if (median := _median(prices)) is not None
    ]


def fetch_runpod(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, RUNPOD_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("runpod", as_of, html)
    return parse_runpod(html, skus, as_of)


_LAMBDA_ROW = re.compile(
    r"(?P<gpu>(?:NVIDIA\s+)?(?:H100|H200|B200|A100|GH200)[^|$]{0,40})"
    r"[^$]{0,300}?\$(?P<price>[0-9]+\.[0-9]{2})", re.I | re.S,
)


def parse_lambda(html: str, skus: dict, as_of: date) -> list[Observation]:
    """Spec-table rows end in the price. Fragile by nature -- returning nothing
    is a normal outcome, not an error."""
    text = _plain_text(html)
    buckets: dict[str, list[float]] = {}
    for m in _LAMBDA_ROW.finditer(text):
        sku = classify(m.group("gpu"), skus)
        price = float(m.group("price"))
        if sku and MIN_RATE <= price <= MAX_RATE:
            buckets.setdefault(sku, []).append(price)
    digest = payload_hash(len(text))
    return [
        _obs(f"price.{sku}.lambda.ondemand", as_of, median, source="lambda",
             meta={"quotes": len(prices),
                   "basis": "median across published instance configurations"}, digest=digest)
        for sku, prices in buckets.items()
        if (median := _median(prices)) is not None
    ]


def fetch_lambda(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    html = get(client, LAMBDA_URL, retries=1, headers={"User-Agent": BROWSER_UA}).text
    archive_page("lambda", as_of, html)
    return parse_lambda(html, skus, as_of)


# ---------------------------------------------------------------------------
# Hyperscalers
# ---------------------------------------------------------------------------


def parse_aws(payload: dict, as_of: date) -> list[Observation]:
    buckets: dict[str, list[float]] = {}
    for entries in (payload.get("regions") or {}).values():
        for entry in entries.values():
            mapping = AWS_INSTANCES.get(str(entry.get("Instance Type", "")))
            if not mapping:
                continue
            try:
                price = float(entry.get("price"))
            except (TypeError, ValueError):
                continue
            sku, gpus = mapping
            buckets.setdefault(sku, []).append(price / gpus)
    digest = payload_hash(sorted(buckets))
    return [
        _obs(f"price.{sku}.aws.ondemand", as_of, median, source="aws",
             meta={"region": "us-east-1", "instances": len(prices),
                   "basis": "list price divided by GPUs per instance"}, digest=digest)
        for sku, prices in buckets.items()
        if (median := _median(prices)) is not None
    ]


def fetch_aws(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    payload = get(client, AWS_URL, retries=1, headers={"User-Agent": BROWSER_UA}).json()
    return parse_aws(payload, as_of)


def parse_azure(items: list[dict], as_of: date) -> list[Observation]:
    """Azure publishes Spot and pay-as-you-go for the same SKU.

    Reservation rows quote a whole term (hundreds of thousands of dollars) and
    would destroy the series if they slipped through, so the filter is strict.
    """
    od: dict[str, list[float]] = {}
    spot: dict[str, list[float]] = {}
    for item in items:
        mapping = AZURE_SKUS.get(item.get("armSkuName") or "")
        if not mapping or item.get("type") != "Consumption":
            continue
        if item.get("unitOfMeasure") != "1 Hour" or item.get("reservationTerm"):
            continue
        price = item.get("retailPrice")
        if not price:
            continue
        sku, gpus = mapping
        name = str(item.get("skuName", ""))
        per_gpu = float(price) / gpus
        if "Low Priority" in name:
            continue
        (spot if "Spot" in name else od).setdefault(sku, []).append(per_gpu)

    digest = payload_hash(len(items))
    out: list[Observation] = []
    for sku, prices in od.items():
        if (median := _median(prices)) is not None:
            out.append(_obs(f"price.{sku}.azure.ondemand", as_of, median, source="azure",
                            meta={"region": "eastus", "skus": len(prices),
                                  "basis": "pay-as-you-go, per GPU"}, digest=digest))
    for sku, prices in spot.items():
        if (median := _median(prices)) is not None:
            out.append(_obs(f"price.{sku}.azure.spot", as_of, median, source="azure",
                            tag=Tag.PROXY,
                            meta={"region": "eastus", "skus": len(prices),
                                  "note": "unsold capacity; feeds the availability axis"},
                            digest=digest))
    return out


def fetch_azure(client, cfg: dict, skus: dict, as_of: date) -> list[Observation]:
    items: list[dict] = []
    params = {
        "$filter": ("serviceName eq 'Virtual Machines' and armRegionName eq 'eastus'"
                    " and contains(armSkuName,'ND96')"),
        "currencyCode": "USD",
    }
    url: str | None = AZURE_URL
    page = 0
    while url and page < 5:
        payload = get(client, url, retries=1, params=params if page == 0 else None).json()
        items.extend(payload.get("Items") or [])
        url = payload.get("NextPageLink")
        page += 1
    return parse_azure(items, as_of)


PROVIDERS: dict[str, Callable] = {
    "vast": fetch_vast,
    "together": fetch_together,
    "coreweave": fetch_coreweave,
    "nebius": fetch_nebius,
    "crusoe": fetch_crusoe,
    "runpod": fetch_runpod,
    "lambda": fetch_lambda,
    "aws": fetch_aws,
    "azure": fetch_azure,
}


#: Providers whose output shape is fingerprinted from the keys they produce.
#: Vast is left out: which SKUs have offers changes daily on a marketplace, so
#: its key set is not a statement about page structure.
SHAPE_FINGERPRINTED = {"coreweave", "crusoe", "runpod", "lambda", "aws", "azure"}


class GpuPriceCollector(Collector):
    name = "gpu_prices"
    version = "2"
    source_url = "https://console.vast.ai/"

    def fetch(self, as_of: date) -> list[Observation]:
        gpu_cfg = (self.config.get("gpu") or {})
        skus: dict[str, list[str]] = gpu_cfg.get("skus") or {}
        providers: dict[str, dict] = gpu_cfg.get("providers") or {}
        prune_pages(as_of, int(gpu_cfg.get("pages_keep_days") or PAGES_KEEP_DAYS))

        out: list[Observation] = []
        ok, failed = [], []
        with make_client(browser=False, timeout=45) as client:
            for name, pcfg in providers.items():
                if not pcfg.get("enabled", True):
                    continue
                fn = PROVIDERS.get(name)
                if fn is None:
                    log.warning("gpu_prices: no fetcher for %r", name)
                    continue
                try:
                    rows = fn(client, pcfg, skus, as_of)
                except Exception as exc:  # noqa: BLE001 -- isolate per provider
                    reason = f"{type(exc).__name__}: {exc}"
                    log.warning("gpu_prices/%s: failed (%s)", name, reason)
                    failed.append(name)
                    # The failure is data: it explains tomorrow's gap.
                    out.append(self.failure_row(as_of, reason, f"price.{name}.collector_status"))
                    continue
                layout = [r for r in rows if r.metric_key.startswith("layout.")]
                readings = [r for r in rows if not r.metric_key.startswith("layout.")]
                if not layout and name in SHAPE_FINGERPRINTED and readings:
                    layout = [layout_obs(name, as_of, "keys: " + ",".join(
                        sorted({r.metric_key for r in readings if r.value is not None})))]
                out.extend(layout)
                if any(r.value is not None for r in readings):
                    ok.append(name)
                    out.extend(readings)
                else:
                    out.extend(readings)
                    log.info("gpu_prices/%s: no usable prices", name)
                    failed.append(name)
                    out.append(self.failure_row(
                        as_of, "page parsed but no prices matched", f"price.{name}.collector_status"))

        log.info("gpu_prices: %d providers reported (%s); %d contributed nothing (%s)",
                 len(ok), ", ".join(ok) or "none", len(failed), ", ".join(failed) or "none")
        if not ok:
            raise RuntimeError(f"no GPU provider returned prices ({len(failed)} attempted)")
        return out
