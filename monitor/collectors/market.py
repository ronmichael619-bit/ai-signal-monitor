"""Equity context.

This is context, not signal. Its job is to say whether the physical layer —
the companies that sell transformers, switchgear and cooling into these builds —
is diverging from NVDA. Those order books are short-cycle and tend to crack
before the narrative does.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timezone

from monitor.collectors.base import Collector
from monitor.models import Observation, Tag

log = logging.getLogger(__name__)

DEFAULT_PERIOD = "1y"


class MarketCollector(Collector):
    name = "market"
    version = "1"
    source_url = "https://finance.yahoo.com/"

    def enabled(self) -> tuple[bool, str]:
        cfg = self.config.get("market") or {}
        if not cfg.get("enabled", True):
            return False, "disabled in config"
        try:
            import yfinance  # noqa: F401
        except ImportError:
            return False, "yfinance is not installed"
        return True, ""

    def _tickers(self) -> dict[str, str]:
        cfg = self.config.get("market") or {}
        out: dict[str, str] = {}
        for group in ("neocloud", "physical", "reference"):
            for ticker in cfg.get(group) or []:
                out[ticker] = group
        return out

    def fetch(self, as_of: date) -> list[Observation]:
        import yfinance as yf

        tickers = self._tickers()
        out: list[Observation] = []
        failed: list[str] = []

        # One at a time: a single delisted or renamed symbol must not take the
        # whole batch down with it.
        for ticker, group in tickers.items():
            try:
                frame = yf.Ticker(ticker).history(period=DEFAULT_PERIOD, auto_adjust=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("market/%s: failed (%s)", ticker, type(exc).__name__)
                failed.append(ticker)
                continue
            if frame is None or frame.empty or "Close" not in frame.columns:
                failed.append(ticker)
                continue

            key = ticker.lower().replace("-", "_")
            for stamp, row in frame.iterrows():
                close = row.get("Close")
                if close is None or close != close:
                    continue
                day = stamp.date() if hasattr(stamp, "date") else date.fromisoformat(str(stamp)[:10])
                out.append(Observation(
                    source="yfinance", metric_key=f"market.{key}.close",
                    ts=datetime.combine(day, time.min, tzinfo=timezone.utc),
                    value=float(close), unit="usd", tag=Tag.FACT,
                    meta={"ticker": ticker, "group": group, "adjusted": True},
                    collector_version="1",
                ))

        if failed:
            log.warning("market: %d ticker(s) returned nothing: %s", len(failed), ", ".join(failed))
            for ticker in failed:
                out.append(self.failure_row(
                    as_of, "no price history returned",
                    f"market.{ticker.lower().replace('-', '_')}.close"))

        log.info("market: %d observations for %d/%d tickers",
                 len([o for o in out if not o.failed]), len(tickers) - len(failed), len(tickers))
        if len(failed) == len(tickers):
            raise RuntimeError("no ticker returned data")
        return out
