"""Pins what each connector produces and which requests it makes, using stable entry points only.

The HubSpot and GitHub files in `golden/` were recorded from the hand-written connectors, before
sources became definitions. They prove that the move changed nothing. After an intended change,
record again with `UPDATE_GOLDEN=1 uv run pytest tests/test_contract.py` and review the diff.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlparse

import pytest

from connector_app import cli
from connector_app.runtime import build_source, secret_store
from mocks import github as mock_github
from mocks import glean as mock_glean
from mocks import hubspot as mock_hubspot
from mocks import zendesk as mock_zendesk
from mocks.server import serve

GOLDEN = Path(__file__).parent / "golden"
EARLY = datetime(2026, 1, 1, tzinfo=UTC)
SINCE = datetime(2026, 2, 1, tzinfo=UTC)
LATE = datetime(2026, 3, 1, 12, 30, 15, 250_000, tzinfo=UTC)


class Recorder:
    """Wraps a mock app and notes each request it receives."""

    HEADERS = ("authorization", "accept", "x-github-api-version")

    def __init__(self, app):
        self.app, self.requests = app, []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        self.requests.append(
            {
                "call": f"{scope['method']} {scope['path']}",
                "query": sorted(parse_qsl(scope["query_string"].decode(), keep_blank_values=True)),
                "body": json.loads(body) if headers.get("content-type") == "application/json"
                else sorted(parse_qsl(body.decode())),
                "headers": {k: headers[k] for k in self.HEADERS if k in headers},
            }
        )  # fmt: skip
        sent = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def replay():
            return next(sent, None) or await receive()

        return await self.app(scope, replay, send)


def plain(value):
    """As JSON would hold it, with sets in a fixed order."""

    def convert(item):
        if isinstance(item, (set, frozenset)):
            return sorted(item)
        return item.isoformat()

    return json.loads(json.dumps(value, default=convert))


def describe(source, records):
    return [
        {"record": [r.object_type, r.id], "document": plain(asdict(source.map_document(r)))}
        for r in records
    ]


def exercise(source, recorder, lookups):
    found = {
        "datasource": plain(asdict(source.datasource)),
        "all": describe(source, source.list_all()),
        "changed": describe(source, source.list_changed(SINCE)),
        "deleted": [plain(asdict(ref)) for ref in source.list_deleted(SINCE)],
        "identities": plain(asdict(source.list_identities())),
        "expected_count": source.expected_count(),
        "get": {},
    }
    for object_type, record_id in lookups:
        record = source.get(object_type, record_id)
        ref = plain(asdict(source.document_ref(object_type, record_id)))
        found["get"][f"{object_type} {record_id}"] = {
            "ref": ref, "now": describe(source, [record])[0] if record else None,
        }  # fmt: skip
    # The order of calls may change; which calls are made, and how often, may not.
    found["requests"] = sorted(recorder.requests, key=lambda r: json.dumps(r, sort_keys=True))
    return plain(found)


def check(name, found):
    path = GOLDEN / f"{name}.json"
    if os.environ.get("UPDATE_GOLDEN"):
        path.write_text(json.dumps(found, indent=1, sort_keys=True) + "\n")
    assert found == json.loads(path.read_text())


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Serves a mock over HTTP and points the named connector at it."""
    monkeypatch.chdir(tmp_path)  # local secrets and state land here
    stops = []

    def start(name, app, secrets, **env):
        recorder = Recorder(app)
        url, stop = serve(recorder)
        stops.append(stop)
        monkeypatch.setenv(f"{name.upper()}_BASE_URL", url)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        secret_store(name).write(secrets)
        return recorder

    yield start
    for stop in stops:
        stop()


@pytest.fixture
def hub():
    hub = mock_hubspot.MockHubSpot()
    hub.add_owner("1", "ana@example.com", ("10", True), ("20", False))
    hub.add_owner("2", "Ben@example.com", ("20", True))
    hub.add_owner("9", "root@example.com")
    hub.add_owner("12", "")  # a queue: no email, cannot sign in
    hub.owners[1] |= {"firstName": None, "lastName": None}
    hub.create(
        "companies", EARLY, name="Acme", hubspot_owner_id="1", description="Makes anvils",
        domain="acme.test", industry="Retail", city="Boulder", state="Colorado",
        lifecyclestage="customer",
    )  # fmt: skip
    hub.create("companies", LATE, hubspot_owner_id="2")  # no name
    hub.create("companies", EARLY, name="Queued", hubspot_owner_id="12")
    hub.create(
        "deals", LATE, dealname="Renewal", hubspot_owner_id="2", amount="48000",
        dealstage="contractsent", closedate="2026-06-01", pipeline="default",
    )  # fmt: skip
    hub.create("deals", EARLY, dealname="Unassigned", amount="")
    for when in (EARLY, LATE):
        hub.archive("deals", hub.create("deals", EARLY, dealname="Gone"), when)
    return hub


@pytest.fixture
def start_hubspot(start, hub):
    secrets = {
        "client_id": mock_hubspot.CLIENT_ID,
        "client_secret": mock_hubspot.CLIENT_SECRET,
        "refresh_token": hub.refresh_token,
    }
    env = {"HUBSPOT_PORTAL_ID": "555", "HUBSPOT_ADMIN_EMAILS": " Root@example.com, "}
    return lambda: start("hubspot", mock_hubspot.create_app(hub), secrets, **env)


def test_hubspot_is_unchanged(start_hubspot):
    recorder = start_hubspot()
    lookups = [("companies", "101"), ("deals", "106"), ("deals", "999")]
    check("hubspot", exercise(build_source("hubspot"), recorder, lookups))


def test_github_is_unchanged(start):
    github = mock_github.MockGitHub()
    github.add("acme/app", 1)
    github.add("acme/app", 2, pull=True, updated="2026-03-01T12:30:15Z")
    github.add("acme/site", 1)
    github.issues["acme/site"][0] |= {"user": {"login": "stranger"}, "body": "It broke"}
    recorder = start(
        "github", mock_github.create_app(github), {"token": "t0ken"},
        GITHUB_REPOS="acme/app, acme/site",
        GITHUB_EMAILS='{"Ana": "ana@example.com", "ben": "ben@example.com"}',
    )  # fmt: skip
    lookups = [("pull", "acme/app#2"), ("issue", "acme/site#9")]
    check("github", exercise(build_source("github"), recorder, lookups))


def test_zendesk(start):
    zendesk = mock_zendesk.MockZendesk(page_size=2)
    zendesk.add_group(30, "Billing")
    zendesk.add_group(50, "Legal", public=False)
    zendesk.add_agent(1, "ana@example.com", 30, ticket_restriction="groups")
    zendesk.add_agent(2, "ben@example.com", 30, 50)
    zendesk.add_agent(9, "root@example.com", role="admin")
    zendesk.create(EARLY, subject="Wrong invoice", description="Help", group_id=30, assignee_id=1)
    zendesk.create(LATE, subject="Contract", priority=None, group_id=50)
    zendesk.create(EARLY, subject="Unrouted")
    for when in (EARLY, LATE):
        zendesk.delete(zendesk.create(EARLY, subject="Gone"), when)
    recorder = start(
        "zendesk", mock_zendesk.create_app(zendesk), {"token": mock_zendesk.TOKEN},
        ZENDESK_SUBDOMAIN="acme",
    )  # fmt: skip
    lookups = [("tickets", "5001"), ("tickets", "5004"), ("tickets", "9")]
    check("zendesk", exercise(build_source("zendesk"), recorder, lookups))


# --- command line -------------------------------------------------------------------------------


def test_check_command_prints_a_sample(start_hubspot, capsys):
    start_hubspot()
    assert cli.main(["check", "hubspot"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "users:     3",
        "groups:    3",
        "records:   5",
        "sample:    'Acme' -> https://app.hubspot.com/contacts/555/record/0-2/101",
        "visible to users=['1'] groups=['crm-admins', 'team-10'] public=False",
    ]


def test_check_command_fails_when_nothing_is_visible(start_hubspot, hub, capsys):
    for rows in hub.objects.values():
        rows.clear()
    start_hubspot()
    assert cli.main(["check", "hubspot"]) == 1
    assert "no records visible" in capsys.readouterr().out


def test_register_and_sync_commands(start_hubspot, monkeypatch, capsys):
    start_hubspot()
    glean = mock_glean.MockGlean()
    url, stop = serve(mock_glean.create_app(glean))
    monkeypatch.setenv("GLEAN_SERVER_URL", url)
    monkeypatch.setenv("GLEAN_INDEXING_API_TOKEN", mock_glean.TOKEN)
    assert cli.main(["register", "hubspot"]) == 0
    assert "registered hubspotcrm" in capsys.readouterr().out
    assert cli.main(["sync", "hubspot"]) == 0
    assert len(glean.datasources["hubspotcrm"].documents) == 5
    with pytest.raises(SystemExit):
        cli.main(["sync", "hubspot", "--allow-shrink"])
    stop()


def test_auth_command_stores_tokens_after_a_valid_callback(start_hubspot, hub, monkeypatch, capsys):
    start_hubspot()
    secret_store("hubspot").write({})
    monkeypatch.setenv("HUBSPOT_CLIENT_ID", mock_hubspot.CLIENT_ID)
    monkeypatch.setenv("HUBSPOT_CLIENT_SECRET", mock_hubspot.CLIENT_SECRET)
    opened, statuses = [], []

    def browser(url):
        opened.append(url)
        state = parse_qs(urlparse(url).query)["state"][0]

        def visit():
            for query in ("state=forged&code=mock-code", f"state={state}&code=mock-code"):
                try:
                    with urllib.request.urlopen(f"{cli.REDIRECT_URI}?{query}", timeout=10) as r:
                        statuses.append(r.status)
                except urllib.error.HTTPError as error:
                    statuses.append(error.code)

        threading.Thread(target=visit, daemon=True).start()

    monkeypatch.setattr(cli.webbrowser, "open", browser)
    assert cli.main(["auth-hubspot"]) == 0
    assert statuses[0] == 400  # another site's code is refused
    url = urlparse(opened[0])
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://app.hubspot.com/oauth/authorize"
    assert query["client_id"] == [mock_hubspot.CLIENT_ID]
    assert query["scope"] == [
        "oauth crm.objects.companies.read crm.objects.deals.read crm.objects.owners.read"
    ]
    stored = secret_store("hubspot").read()
    assert stored["access_token"] == hub.access_token
    assert stored["refresh_token"] == hub.refresh_token
    assert "HubSpot authorized" in capsys.readouterr().out


def test_unauthorized_connector_says_what_to_run(start_hubspot):
    start_hubspot()
    secret_store("hubspot").write({})
    with pytest.raises(RuntimeError, match="not authorized yet"):
        build_source("hubspot").list_identities()
