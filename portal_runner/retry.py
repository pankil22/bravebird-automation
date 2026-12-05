"""Bounded retries with exponential backoff; retryable vs final failures."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

log = logging.getLogger("retry")


class RetryableError(Exception):
    """Transient: a slow page, a 5xx, a flaky network, an element still rendering."""


class FinalError(Exception):
    """Retrying cannot help: bad credentials, 2FA rejected twice, an input that
    does not exist on the portal (unknown account, period, release tag), 4xx."""


class AuthError(FinalError):
    pass


_TRANSIENT_MARKERS = ("net::ERR_", "Navigation failed", "Target page, context or browser has been closed",
                      "frame was detached", "Execution context was destroyed", "NS_ERROR", "ECONNRESET")


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, FinalError):
        return False
    if isinstance(exc, (RetryableError, PlaywrightTimeout, asyncio.TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, PlaywrightError):
        return any(m in str(exc) for m in _TRANSIENT_MARKERS)
    return False


@dataclass
class AttemptRecord:
    attempt: int
    error_type: str
    message: str
    retryable: bool
    waited_s: float = 0.0


@dataclass
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 8.0
    jitter: float = 0.3

    def delay(self, n: int) -> float:
        d = min(self.max_delay, self.base_delay * (2 ** (n - 1)))
        return d * (1 + random.uniform(-self.jitter, self.jitter))


@dataclass
class RetryOutcome:
    history: list[AttemptRecord] = field(default_factory=list)


async def with_retry(fn: Callable[[int], Awaitable], policy: RetryPolicy, outcome: RetryOutcome, label: str = ""):
    """Call ``fn(attempt)`` until it succeeds, a final error is raised, or the
    attempt budget is used up. Raises the last exception."""
    for attempt in range(1, policy.attempts + 1):
        try:
            return await fn(attempt)
        except Exception as exc:  # noqa: BLE001 - classified below
            retryable = is_retryable(exc)
            rec = AttemptRecord(attempt, type(exc).__name__, str(exc).splitlines()[0][:300] if str(exc) else "", retryable)
            outcome.history.append(rec)
            if not retryable or attempt == policy.attempts:
                log.warning("%s: attempt %d failed (%s, %s) - giving up", label, attempt, rec.error_type,
                            "retryable but budget exhausted" if retryable else "final")
                raise
            wait = policy.delay(attempt)
            rec.waited_s = round(wait, 2)
            log.warning("%s: attempt %d failed (%s: %s) - retrying in %.1fs", label, attempt, rec.error_type, rec.message[:120], wait)
            await asyncio.sleep(wait)


def now_ms() -> float:
    return time.perf_counter() * 1000
