"""The second connector reuses the engine, sink and HTTP client unchanged."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from itertools import islice

import pytest
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from conftest import RecordedMetrics
from connector_kit.engine import Mode, SyncEngine
from connector_kit.http import ApiError
from connector_kit.rest import connect
from connector_kit.secrets import MemorySecretStore
from connector_kit.sink import GleanSink
from connector_kit.state import MemoryStateStore
from connectors.github import GITHUB
from mocks import github as mock_github
from mocks import glean as mock_glean

API = "https://api.github.test"


@pytest.fixture
def github():
    github = mock_github.MockGitHub()
    github.add("acme/app", 1)
    github.add("acme/app", 2, pull=True)
    github.add("acme/site", 1)
    return github


@pytest.fixture
def glean():
    return mock_glean.MockGlean()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def run(github, glean, sleeps):
    state = MemoryStateStore()
    http = TestClient(mock_glean.create_app(glean))

    raw = TestClient(mock_github.create_app(github), base_url=API)
    env = {
        "GITHUB_BASE_URL": API,
        "GITHUB_REPOS": ",".join(github.private),
        "GITHUB_EMAILS": '{"ana": "ana@example.com", "ben": "ben@example.com"}',
    }

    def run(mode):
        source = connect(GITHUB, MemorySecretStore({}), env, client=raw, sleep=sleeps.append)
        sink = GleanSink(API, mock_glean.TOKEN, source.datasource.name, client=http)
        sink.register(source.datasource)
        return SyncEngine(source, sink, state, RecordedMetrics()).run(mode)

    return run


def test_private_repositories_are_limited_to_collaborators(run, glean):
    assert run(Mode.FULL).indexed == 3
    everything = ["acme/app 1", "acme/app 2", "acme/site 1"]
    assert glean.visible_to("githubissues", "ana@example.com") == everything
    assert glean.visible_to("githubissues", "ben@example.com") == ["acme/site 1"]


def test_incremental_uses_since(run, github, glean):
    run(Mode.FULL)
    later = datetime.now(UTC) + timedelta(minutes=1)
    github.add("acme/site", 2, updated=mock_github.stamp(later))
    result = run(Mode.INCREMENTAL)
    assert (result.mode, result.indexed) == (Mode.INCREMENTAL, 1)


def test_making_a_repository_private_forces_a_full_crawl(run, github, glean):
    run(Mode.FULL)
    github.private["acme/site"] = True
    github.collaborators["acme/site"] = []
    assert run(Mode.INCREMENTAL).mode == Mode.FULL
    assert glean.visible_to("githubissues", "ben@example.com") == []


def limited(status, body="", **headers):
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return PlainTextResponse(body, status, names)


@pytest.mark.parametrize(
    ("response", "shortest", "longest"),
    [
        (lambda: limited(403, Retry_After="30"), 30, 31),
        (
            lambda: limited(
                403, X_RateLimit_Remaining="0", X_RateLimit_Reset=str(int(time.time()) + 50)
            ),
            45, 51,
        ),
        (lambda: limited(403, "You have exceeded a secondary rate limit"), 60, 61),
    ],
)  # fmt: skip
def test_waits_out_every_kind_of_rate_limit(run, github, sleeps, response, shortest, longest):
    github.failures = [response()]
    assert run(Mode.FULL).indexed == 3
    (waited,) = sleeps
    assert shortest <= waited <= longest


def test_does_not_retry_when_access_is_refused(run, github, sleeps):
    github.failures = [limited(403, "Resource not accessible by personal access token")]
    with pytest.raises(ApiError):
        run(Mode.FULL)
    assert sleeps == []


@pytest.mark.live
def test_against_the_real_github_api():
    """Unauthenticated and read-only: `uv run pytest -m live`."""
    repo = os.environ.get("LIVE_GITHUB_REPO", "encode/httpx")
    source = connect(GITHUB, MemorySecretStore({}), {"GITHUB_REPOS": repo})
    documents = [source.map_document(r) for r in islice(source.list_all(), 150)]
    assert len({d.ref for d in documents}) == 150  # more than one page
    assert all(d.permissions.public and d.title and d.url for d in documents)
