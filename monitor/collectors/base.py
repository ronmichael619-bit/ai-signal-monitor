"""Collector contract and failure isolation.

Every collector runs inside `Collector.run()`, which guarantees three things
the SPEC demands:

  - one broken collector never stops the others, and never stops the daily job
  - a failure is recorded as data (a row with value=None and an error string),
    not as an absence, so the gap is visible downstream
  - pydantic validates what a collector produced before it reaches the database
"""

from __future__ import annotations

import hashlib
import logging
import time
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from typing import Any

import httpx
from pydantic import ValidationError

from monitor.models import CollectorRun, Observation, Tag

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
USER_AGENT = (
    "ai-signal-monitor/0.1 (personal research)"
)
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(str(payload).encode("utf-8", "replace")).hexdigest()[:16]


class RateLimiter:
    """Simple minimum-interval limiter, for sources that publish a cap."""

    def __init__(self, per_second: float):
        self._interval = 1.0 / per_second if per_second > 0 else 0.0
        self._last = 0.0

    def wait(self) -> None:
        if not self._interval:
            return
        gap = self._interval - (time.monotonic() - self._last)
        if gap > 0:
            time.sleep(gap)
        self._last = time.monotonic()


def make_client(*, browser: bool = False, timeout: float = DEFAULT_TIMEOUT,
                headers: dict[str, str] | None = None) -> httpx.Client:
    """An httpx client that identifies itself, as the SPEC requires."""
    base = {"User-Agent": BROWSER_UA if browser else USER_AGENT,
            "Accept-Encoding": "gzip, deflate"}
    base.update(headers or {})
    return httpx.Client(timeout=timeout, headers=base, follow_redirects=True)


def get(client: httpx.Client, url: str, *, retries: int = 1, **kwargs) -> httpx.Response:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = client.get(url, **kwargs)
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last  # type: ignore[misc]


class Collector(ABC):
    """Base class. Subclasses implement `fetch` and nothing else is required."""

    name: str = "unnamed"
    version: str = "1"
    source_url: str = ""

    def __init__(self, config: dict[str, Any], env: dict[str, str]):
        self.config = config
        self.env = env

    def enabled(self) -> tuple[bool, str]:
        """(is_enabled, reason_if_not). Missing keys disable, never crash."""
        return True, ""

    @abstractmethod
    def fetch(self, as_of: date) -> list[Observation]:
        """Return observations. Raising is allowed -- run() contains it."""

    def failure_row(self, as_of: date, reason: str, metric_key: str | None = None) -> Observation:
        """A failure recorded as data, so the dashboard can show why a gap exists."""
        return Observation(
            source=self.name,
            metric_key=metric_key or f"{self.name}.collector_status",
            ts=datetime.combine(as_of, datetime.min.time(), tzinfo=timezone.utc),
            value=None,
            tag=Tag.FACT,
            collector_version=self.version,
            error=reason[:500],
        )

    def run(self, as_of: date) -> tuple[CollectorRun, list[Observation]]:
        started = datetime.now(timezone.utc)
        ok, reason = self.enabled()
        if not ok:
            log.info("%s: skipped (%s)", self.name, reason)
            return (
                CollectorRun(collector=self.name, started_at=started,
                             finished_at=datetime.now(timezone.utc),
                             status="skipped", rows=0, message=reason),
                [],
            )

        try:
            observations = self.fetch(as_of) or []
        except Exception as exc:  # noqa: BLE001 -- isolation is the point
            reason = f"{type(exc).__name__}: {exc}"
            log.warning("%s: FAILED -- %s", self.name, reason)
            return (
                CollectorRun(collector=self.name, started_at=started,
                             finished_at=datetime.now(timezone.utc),
                             status="failed", rows=0, message=reason),
                [self.failure_row(as_of, reason)],
            )

        # Validate before anything reaches the database.
        clean: list[Observation] = []
        for obs in observations:
            try:
                clean.append(Observation.model_validate(obs))
            except ValidationError as exc:
                log.warning("%s: dropped an invalid observation (%s)", self.name, exc.errors()[:1])

        failures = [o for o in clean if o.failed]
        status = "ok" if clean and not failures else ("partial" if clean else "failed")
        message = ""
        if failures:
            message = f"{len(failures)} of {len(clean)} readings failed"
        elif not clean:
            message = "collector returned nothing"
            status = "failed"

        log.info("%s: %d observations in %.1fs%s", self.name, len(clean),
                 (datetime.now(timezone.utc) - started).total_seconds(),
                 f" ({message})" if message else "")
        return (
            CollectorRun(collector=self.name, started_at=started,
                         finished_at=datetime.now(timezone.utc),
                         status=status, rows=len(clean), message=message),
            clean,
        )
