from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from connector_kit.http import ApiError, HttpClient, QuotaExhausted, Throttle, parse_retry_after
from connectors.hubspot.client import daily_limit_reached


def client(responses, **kwargs):
    sleeps: list[float] = []
    queue = list(responses)

    def handle(_: httpx.Request) -> httpx.Response:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    raw = httpx.Client(transport=httpx.MockTransport(handle))
    return HttpClient(raw, sleep=sleeps.append, **kwargs), sleeps, queue


def test_never_retries_sooner_than_retry_after():
    http, sleeps, _ = client(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    )
    assert http.request("GET", "https://x.test").status_code == 200
    assert 7 <= sleeps[0] <= 8


def test_retries_network_errors_and_5xx_with_bounded_jitter():
    http, sleeps, _ = client(
        [httpx.ConnectError("down"), httpx.Response(503), httpx.Response(200)], base_delay=1
    )
    http.request("GET", "https://x.test")
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= 1
    assert 0 <= sleeps[1] <= 2


def test_gives_up_after_the_last_attempt():
    http, sleeps, _ = client([httpx.Response(500)] * 3, max_attempts=3)
    with pytest.raises(ApiError):
        http.request("GET", "https://x.test")
    assert len(sleeps) == 2


def test_does_not_retry_client_errors():
    http, _, queue = client([httpx.Response(403), httpx.Response(200)])
    with pytest.raises(ApiError) as error:
        http.request("GET", "https://x.test")
    assert error.value.status == 403
    assert len(queue) == 1


def test_daily_quota_fails_at_once():
    http, sleeps, _ = client(
        [httpx.Response(429, json={"policyName": "DAILY"})], is_quota_exhausted=daily_limit_reached
    )
    with pytest.raises(QuotaExhausted):
        http.request("GET", "https://x.test")
    assert sleeps == []


def test_retry_after_formats():
    assert parse_retry_after("3") == 3
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 25 < parse_retry_after(later) <= 30


def test_throttle_spaces_requests():
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    throttle = Throttle(4, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        throttle.wait()
    assert sleeps == [0.25, 0.25]
