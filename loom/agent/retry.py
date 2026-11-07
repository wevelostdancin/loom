"""Retry a provider call through transient failures (spec §2.3).

Only model calls are ever retried: a tool side effect must not run twice.
Failures are classified before sleeping -- a client error is a bug in the
request and is raised immediately, while timeouts, connection drops, 429s,
5xx and overload signals get exponential backoff with jitter and Retry-After.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

__all__ = ["RetryExhausted", "is_transient", "retry_after_seconds", "retry_call"]

T = TypeVar("T")

#: Status codes that say "try again later" rather than "the request is wrong".
_TRANSIENT_STATUSES = frozenset({408, 429})


class RetryExhausted(RuntimeError):
    """Every attempt of a transient call failed; the last error is the cause."""

    def __init__(self, attempts: int, last: Exception) -> None:
        super().__init__(f"the call failed after {attempts} attempts: {last}")
        self.attempts = attempts
        self.last_error = last


def _status_code(exc: BaseException) -> int | None:
    """The HTTP status behind an error, when the provider exposes one."""
    for attr in ("status_code", "http_status", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def is_transient(exc: BaseException) -> bool:
    """Whether retrying this failure can plausibly succeed (spec §2.3)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = _status_code(exc)
    if status is not None:
        return status in _TRANSIENT_STATUSES or status >= 500
    name = type(exc).__name__.lower()
    return any(
        marker in name
        for marker in (
            "timeout",
            "connection",
            "overload",
            "ratelimit",
            "rate_limit",
            "unavailable",
        )
    )


def retry_after_seconds(exc: BaseException) -> float | None:
    """The Retry-After the provider attached to the failure, when it did."""
    for attr in ("retry_after", "retry_after_seconds"):
        value = getattr(exc, attr, None)
        if isinstance(value, (int, float)) and value >= 0:
            return float(value)
    headers: Any = getattr(exc, "headers", None)
    if not isinstance(headers, Mapping):
        headers = getattr(getattr(exc, "response", None), "headers", None)
    if isinstance(headers, Mapping):
        for key in ("retry-after", "Retry-After"):
            value = headers.get(key)
            if value is None:
                continue
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                continue
            if seconds >= 0:
                return seconds
    return None


def retry_call(
    fn: Callable[[], T],
    *,
    attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    jitter: bool = True,
) -> T:
    """Call fn until it succeeds or a transient failure exhausts the attempts.

    Non-transient errors are raised immediately (the caller may fall back to
    another model instead). On exhaustion RetryExhausted is raised with the
    last error as its cause. sleep and jitter are injectable so tests never
    wait for real time.

    Raises:
        RetryExhausted: Every attempt failed with a transient error.
    """
    last: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return fn()
        except Exception as exc:
            if not is_transient(exc):
                raise
            last = exc
            if attempt >= attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            retry_after = retry_after_seconds(exc)
            if retry_after is not None:
                delay = min(max_delay, max(delay, retry_after))
            if jitter:
                delay *= 0.5 + random.random() * 0.5
            sleep(delay)
    assert last is not None  # the loop ran at least once
    raise RetryExhausted(attempts, last) from last
