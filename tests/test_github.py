"""The second connector reuses the engine, sink and HTTP client unchanged."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from itertools import islice

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import RecordedMetrics
from connector_kit.engine import Mode, SyncEngine
from connector_kit.http import HttpClient
from connector_kit.secrets import MemorySecretStore
from connector_kit.sink import GleanSink
from connector_kit.state import MemoryStateStore
from connectors.github.source import GitHubSource, build
from mocks import glean as mock_glean

API = "https://api.github.test"


class FakeGitHub:
    def __init__(self) -> None:
        self.private = {"acme/app": True, "acme/site": False}
        self.collaborators = {"acme/app": ["Ana", "Unmapped"]}
        self.issues = {
            "acme/app": [self.issue("acme/app", 1), self.issue("acme/app", 2, pull=True)],
            "acme/site": [self.issue("acme/site", 1)],
        }

    @staticmethod
    def issue(repo: str, number: int, pull: bool = False, updated: datetime | None = None) -> dict:
        stamp = (updated or datetime(2026, 1, 1, tzinfo=UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = {
            "number": number, "title": f"{repo} {number}", "body": None, "state": "open",
            "html_url": f"https://github.com/{repo}/{'pull' if pull else 'issues'}/{number}",
            "user": {"login": "Ana"}, "created_at": stamp, "updated_at": stamp,
        }  # fmt: skip
        return row | ({"pull_request": {}} if pull else {})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        _, _, owner, name, *rest = request.url.path.split("/")
        repo = f"{owner}/{name}"
        if not rest:
            return httpx.Response(200, json={"private": self.private[repo]})
        if rest == ["collaborators"]:
            return httpx.Response(200, json=[{"login": x} for x in self.collaborators[repo]])
        since = request.url.params.get("since", "")
        rows = [r for r in self.issues[repo] if r["updated_at"] >= since]
        # One row per page, to exercise Link-header paging.
        page = int(request.url.params.get("page", 1))
        following = request.url.copy_set_param("page", page + 1)
        headers = {"Link": f'<{following}>; rel="next"'} if page < len(rows) else {}
        return httpx.Response(200, json=rows[page - 1 : page], headers=headers)


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def glean():
    return mock_glean.MockGlean()


@pytest.fixture
def run(github, glean):
    state = MemoryStateStore()
    http = TestClient(mock_glean.create_app(glean))

    def run(mode):
        raw = httpx.Client(transport=httpx.MockTransport(github))
        emails = {"ana": "ana@example.com", "ben": "ben@example.com"}
        source = GitHubSource(HttpClient(raw), API, tuple(github.private), emails)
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
    github.issues["acme/site"].append(github.issue("acme/site", 2, updated=later))
    result = run(Mode.INCREMENTAL)
    assert (result.mode, result.indexed) == (Mode.INCREMENTAL, 1)


def test_making_a_repository_private_forces_a_full_crawl(run, github, glean):
    run(Mode.FULL)
    github.private["acme/site"] = True
    github.collaborators["acme/site"] = []
    assert run(Mode.INCREMENTAL).mode == Mode.FULL
    assert glean.visible_to("githubissues", "ben@example.com") == []


@pytest.mark.live
def test_against_the_real_github_api():
    """Unauthenticated and read-only: `uv run pytest -m live`."""
    repo = os.environ.get("LIVE_GITHUB_REPO", "encode/httpx")
    source = build(MemorySecretStore({}), {"GITHUB_REPOS": repo})
    documents = [source.map_document(r) for r in islice(source.list_all(), 150)]
    assert len({d.ref for d in documents}) == 150  # more than one page
    assert all(d.permissions.public and d.title and d.url for d in documents)
