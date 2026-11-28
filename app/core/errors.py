"""Error taxonomy + retry-with-backoff helper + human-readable notifications.

Retry policy lives in config (`runtime.retry`). Any connector call wrapped in
`call()` gets bounded exponential backoff with jitter, and raises a typed
`RetryableError`/`PermanentError` so flows can decide to retry or dead-letter.
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

log = logging.getLogger("jpa.retry")
T = TypeVar("T")


class FlowError(Exception):
    """Base class for all agent errors."""

    retryable = False

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.context = context or {}


class RetryableError(FlowError):
    """Transient — network blip, rate limit, 5xx. Safe to retry."""

    retryable = True


class PermanentError(FlowError):
    """Bad input or a hard 4xx. Retrying will not help; needs a human."""


class ValidationError(PermanentError):
    """Intake payload failed schema validation."""


class ConsentError(PermanentError):
    """Attempted to share a CV without consent on file — hard stop."""


class Blocked(FlowError):
    """A hard gate refused the action (no approval, no consent).

    Not an error in the retry sense and NOT a success: the flow runtime releases
    the idempotency key so the action can legitimately run once the gate is
    satisfied (e.g. after the specialist approves).
    """

    def __init__(self, reason: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(reason, context=detail)
        self.reason = reason


class DuplicateRecord(FlowError):
    """Idempotency guard fired: the work was already done."""

    def __init__(self, existing_ref: str, *, what: str = "record") -> None:
        super().__init__(f"{what} already exists: {existing_ref}")
        self.existing_ref = existing_ref


class ConfigError(FlowError):
    pass


class NotFound(FlowError):
    pass


@dataclass
class RetryPolicy:
    attempts: int = 4
    base_delay_ms: int = 400
    backoff_factor: float = 2.0
    max_delay_ms: int = 15_000
    jitter: float = 0.2
    retry_on_status: tuple[int, ...] = (408, 425, 429, 500, 502, 503, 504)
    sleeper: Callable[[float], None] = field(default=time.sleep)

    @classmethod
    def from_config(cls, cfg: dict[str, Any], *, sleeper: Callable[[float], None] | None = None) -> "RetryPolicy":
        cfg = cfg or {}
        return cls(
            attempts=int(cfg.get("attempts", 4)),
            base_delay_ms=int(cfg.get("base_delay_ms", 400)),
            backoff_factor=float(cfg.get("backoff_factor", 2.0)),
            max_delay_ms=int(cfg.get("max_delay_ms", 15000)),
            jitter=float(cfg.get("jitter", 0.2)),
            retry_on_status=tuple(cfg.get("retry_on_status", (408, 425, 429, 500, 502, 503, 504))),
            sleeper=sleeper or time.sleep,
        )

    def delay_for(self, attempt: int) -> float:
        raw = min(self.base_delay_ms * (self.backoff_factor ** (attempt - 1)), self.max_delay_ms)
        if self.jitter:
            raw *= 1 + random.uniform(-self.jitter, self.jitter)
        return max(0.0, raw / 1000.0)


def call(operation: str, fn: Callable[[], T], *, policy: RetryPolicy,
         on_attempt: Callable[[int, Exception], None] | None = None) -> T:
    """Run fn with bounded exponential backoff. Only retries RetryableErrors."""
    last: Exception | None = None
    for attempt in range(1, policy.attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - narrowed below
            last = exc
            retryable = isinstance(exc, RetryableError) or (
                isinstance(exc, FlowError) and exc.retryable
            )
            if not retryable or attempt >= policy.attempts:
                if on_attempt:
                    on_attempt(attempt, exc)
                log.warning("%s failed after %d attempt(s): %s", operation, attempt, exc)
                raise
            if on_attempt:
                on_attempt(attempt, exc)
            wait = policy.delay_for(attempt)
            log.info("%s attempt %d/%d failed (%s) — retrying in %.2fs",
                     operation, attempt, policy.attempts, exc, wait)
            policy.sleeper(wait)
    raise RuntimeError("unreachable")  # pragma: no cover
