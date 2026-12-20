"""HTTP client with retries, backoff and client-side throttling."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({408, 423, 429, 500, 502, 503, 504})


class ApiError(Exception):
    def __init__(self, status: int, method: str, path: str, detail: str) -> None:
        super().__init__(f"{method} {path} returned {status}: {detail}")
        self.status = status


class QuotaExhausted(ApiError):
    """A long-window quota is used up. Retrying within this run cannot help."""


class Throttle:
    """Spaces requests at least `1 / per_second` apart."""

    def __init__(
        self,
        per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._interval = 1 / per_second
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    def wait(self) -> None:
        now = self._clock()
        if now < self._next:
            self._sleep(self._next - now)
        self._next = max(now, self._next) + self._interval


def parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class HttpClient:
    """Only for requests that are safe to repeat: reads, and token refreshes."""

    def __init__(
        self,
        client: httpx.Client,
        headers: Callable[[], Mapping[str, str]] = dict,
        *,
        max_attempts: int = 6,
        base_delay: float = 0.5,
        max_delay: float = 60.0,
        is_quota_exhausted: Callable[[httpx.Response], bool] = lambda _: False,
        rate_limit_wait: Callable[[httpx.Response], float | None] = lambda _: None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._headers = headers
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._is_quota_exhausted = is_quota_exhausted
        # For sources that signal a rate limit in their own way: seconds to wait, or None if it
        # is not one. Responses with a retryable status and a Retry-After header need no help.
        self._rate_limit_wait = rate_limit_wait
        self._sleep = sleep

    def request(
        self, method: str, url: str, *, throttle: Throttle | None = None, **kwargs: Any
    ) -> httpx.Response:
        path = url.split("?")[0]
        for attempt in range(1, self._max_attempts + 1):
            if throttle:
                throttle.wait()
            retry_after: float | None = None
            try:
                # Headers are built per attempt so a long crawl picks up refreshed tokens.
                response = self._client.request(method, url, headers=self._headers(), **kwargs)
            except httpx.TransportError as exc:
                if attempt == self._max_attempts:
                    raise
                reason = type(exc).__name__
            else:
                if response.is_success:
                    return response
                detail = response.text[:300]
                if response.status_code == 429 and self._is_quota_exhausted(response):
                    raise QuotaExhausted(429, method, path, detail)
                retry_after = self._rate_limit_wait(response)
                retryable = retry_after is not None or response.status_code in RETRYABLE_STATUS
                if not retryable or attempt == self._max_attempts:
                    raise ApiError(response.status_code, method, path, detail)
                if retry_after is None:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                reason = str(response.status_code)

            delay = self._delay(attempt, retry_after)
            log.warning(
                "retrying %s %s after %s (attempt %d, waiting %.2fs)",
                method, path, reason, attempt, delay,
            )  # fmt: skip
            self._sleep(delay)
        raise AssertionError("unreachable")

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        # Full jitter, so that clients throttled together do not retry together.
        ceiling = min(self._max_delay, self._base_delay * 2 ** (attempt - 1))
        jitter = random.uniform(0, ceiling)  # noqa: S311 - not security related
        if retry_after is None:
            return jitter
        # The server's wait is a minimum: add jitter on top, never retry sooner.
        return retry_after + min(jitter, 1.0)
