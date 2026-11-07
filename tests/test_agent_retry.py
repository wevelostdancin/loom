"""Provider-call retries: transient failures back off, the rest fall through."""

from __future__ import annotations

import pytest

from loom.agent.retry import RetryExhausted, is_transient, retry_call


class RateLimited(Exception):
    """A provider error carrying Retry-After, like a real 429."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("rate limited")
        self.retry_after = retry_after


class HttpError(Exception):
    """A provider error exposing an HTTP status code."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def test_transient_errors_are_retried_until_the_call_succeeds() -> None:
    calls = {"n": 0}

    def fn() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise TimeoutError("timed out")
        return "ok"

    delays: list[float] = []
    result = retry_call(fn, attempts=5, base_delay=0.01, sleep=delays.append)

    assert result == "ok"
    assert calls["n"] == 3
    assert len(delays) == 2


def test_a_non_transient_error_is_raised_immediately() -> None:
    calls = {"n": 0}

    def fn() -> str:
        calls["n"] += 1
        raise ValueError("bad request")

    with pytest.raises(ValueError):
        retry_call(fn, attempts=5, sleep=lambda seconds: None)

    assert calls["n"] == 1


def test_exhausted_attempts_raise_retry_exhausted_with_the_last_error() -> None:
    calls = {"n": 0}

    def fn() -> str:
        calls["n"] += 1
        raise ConnectionError("refused")

    with pytest.raises(RetryExhausted) as raised:
        retry_call(fn, attempts=3, base_delay=0.01, sleep=lambda seconds: None)

    assert calls["n"] == 3
    assert isinstance(raised.value.__cause__, ConnectionError)
    assert raised.value.attempts == 3


def test_backoff_grows_exponentially_and_respects_the_cap() -> None:
    def fn() -> str:
        raise TimeoutError("timed out")

    delays: list[float] = []
    with pytest.raises(RetryExhausted):
        retry_call(
            fn,
            attempts=5,
            base_delay=1.0,
            max_delay=4.0,
            sleep=delays.append,
            jitter=False,
        )

    assert delays == [1.0, 2.0, 4.0, 4.0]


def test_retry_after_from_the_provider_wins_over_the_backoff() -> None:
    def fn() -> str:
        raise RateLimited(retry_after=7)

    delays: list[float] = []
    with pytest.raises(RetryExhausted):
        retry_call(fn, attempts=2, base_delay=0.01, sleep=delays.append, jitter=False)

    assert delays == [7.0]


def test_status_codes_classify_429_and_5xx_as_transient() -> None:
    assert is_transient(HttpError(429))
    assert is_transient(HttpError(503))
    assert is_transient(HttpError(408))
    assert not is_transient(HttpError(400))
    assert is_transient(TimeoutError("t"))
    assert is_transient(ConnectionError("c"))
    assert not is_transient(ValueError("bad"))
