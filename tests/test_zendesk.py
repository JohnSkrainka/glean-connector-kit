"""Zendesk is one definition. These run it through the same engine as every other source."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import RecordedMetrics
from connector_kit.definition import WebhookRequest
from connector_kit.engine import GuardTripped, Mode, SyncEngine
from connector_kit.rest import connect
from connector_kit.secrets import MemorySecretStore
from connector_kit.sink import GleanSink
from connector_kit.state import MemoryStateStore
from connectors.zendesk import ZENDESK, affected_records, is_authentic, sign
from mocks import glean as mock_glean
from mocks import zendesk as mock_zendesk

URL = "https://acme.zendesk.test"
BILLING, TECHNICAL, LEGAL = 30, 40, 50


class Desk:
    def __init__(self) -> None:
        self.zendesk = mock_zendesk.MockZendesk(page_size=2)
        self.glean = mock_glean.MockGlean()
        self.state = MemoryStateStore()
        self._http = TestClient(mock_zendesk.create_app(self.zendesk), base_url=URL)
        glean_http = TestClient(mock_glean.create_app(self.glean))
        self.sink = GleanSink(URL, mock_glean.TOKEN, ZENDESK.datasource, client=glean_http)
        self.sink.register(self.source().datasource)
        z = self.zendesk
        z.add_group(BILLING, "Billing")
        z.add_group(TECHNICAL, "Technical")
        z.add_group(LEGAL, "Legal", public=False)
        z.add_agent(1, "ana@example.com", BILLING, ticket_restriction="groups")
        z.add_agent(2, "ben@example.com", TECHNICAL, ticket_restriction="groups")
        z.add_agent(3, "cam@example.com", LEGAL)
        z.add_agent(4, "dee@example.com", BILLING, ticket_restriction="assigned")
        z.add_agent(5, "eli@example.com", BILLING, custom_role_id=77)
        z.add_agent(9, "root@example.com", role="admin")
        last_week = datetime.now(UTC) - timedelta(days=7)
        self.invoice = z.create(last_week, subject="Invoice", group_id=BILLING, assignee_id=4)
        self.login = z.create(last_week, subject="Login", group_id=TECHNICAL, assignee_id=5)
        self.contract = z.create(last_week, subject="Contract", group_id=LEGAL)
        self.unrouted = z.create(last_week, subject="Unrouted")

    def source(self):
        env = {"ZENDESK_BASE_URL": URL, "ZENDESK_SUBDOMAIN": "acme"}
        secrets = MemorySecretStore({"token": mock_zendesk.TOKEN})
        return connect(ZENDESK, secrets, env, client=self._http, sleep=lambda _: None)

    def engine(self):
        return SyncEngine(self.source(), self.sink, self.state, RecordedMetrics())

    def visible_to(self, name):
        return self.glean.visible_to(ZENDESK.datasource, f"{name}@example.com")


@pytest.fixture
def desk():
    return Desk()


def test_agents_see_only_what_zendesk_proves(desk):
    assert desk.engine().run(Mode.FULL).indexed == 4
    assert desk.visible_to("ana") == ["Invoice"]  # limited to their groups
    assert desk.visible_to("ben") == ["Login"]
    assert desk.visible_to("cam") == ["Contract", "Invoice", "Login", "Unrouted"]  # no limit
    assert desk.visible_to("dee") == ["Invoice"]  # limited to assigned tickets
    assert desk.visible_to("eli") == ["Login"]  # a custom role proves only the assigned one
    assert desk.visible_to("root") == ["Invoice", "Login", "Unrouted"]  # not the private group


def test_suspended_and_deleted_agents_lose_access(desk):
    desk.engine().run(Mode.FULL)
    desk.zendesk.agents[1]["suspended"] = True
    desk.zendesk.agents[2]["active"] = False
    desk.engine().run(Mode.INCREMENTAL)
    assert desk.visible_to("ana") == desk.visible_to("ben") == []


def test_incremental_picks_up_creates_updates_and_deletes(desk):
    desk.engine().run(Mode.FULL)
    desk.zendesk.create(subject="New", group_id=BILLING)
    desk.zendesk.update(desk.login, group_id=BILLING)
    desk.zendesk.delete(desk.invoice)
    result = desk.engine().run(Mode.INCREMENTAL)
    assert (result.mode, result.indexed, result.deleted) == (Mode.INCREMENTAL, 2, 1)
    assert desk.visible_to("ana") == ["Login", "New"]
    assert desk.visible_to("ben") == []


def test_changing_group_membership_needs_no_crawl(desk):
    """Unlike HubSpot, tickets name the group, so only its member list has to change."""
    desk.engine().run(Mode.FULL)
    desk.zendesk.add_agent(1, "ana@example.com", TECHNICAL, ticket_restriction="groups")
    result = desk.engine().run(Mode.INCREMENTAL)
    assert (result.mode, result.indexed) == (Mode.INCREMENTAL, 0)
    assert desk.visible_to("ana") == ["Login"]


def test_the_shared_guard_protects_this_source_too(desk):
    for n in range(10):
        desk.zendesk.create(subject=f"Ticket {n}", group_id=BILLING)
    # Created just now, but a full crawl starts in the year 2000.
    desk.engine().run(Mode.FULL)
    desk.zendesk.truncate_lists_at = 3
    with pytest.raises(GuardTripped):
        desk.engine().run(Mode.FULL)
    assert len(desk.visible_to("ana")) == 11


def test_survives_steady_rate_limiting(desk):
    desk.zendesk.rate_limit_every = 2
    assert desk.engine().run(Mode.FULL).indexed == 4
    assert desk.zendesk.rejected > 0


def test_webhook_rereads_the_ticket(desk):
    desk.engine().run(Mode.FULL)
    desk.zendesk.update(desk.login, subject="Login fixed")
    desk.zendesk.delete(desk.invoice)
    records = []
    for kind, ticket in (("status_changed", desk.login), ("soft_deleted", desk.invoice)):
        event = {"type": f"zen:event-type:ticket.{kind}", "detail": {"id": str(ticket)}}
        records += affected_records(json.dumps(event).encode())
    result = desk.engine().refresh(records)
    assert (result.indexed, result.deleted) == (1, 1)
    assert desk.visible_to("ben") == ["Login fixed"]


def test_other_events_are_ignored():
    assert affected_records(b'{"type": "zen:event-type:user.created", "detail": {"id": "1"}}') == []


@pytest.mark.parametrize(
    ("change", "valid"),
    [
        ({}, True),
        ({"body": b"[]"}, False),
        ({"secret": "wrong"}, False),
        ({"timestamp": "not a time"}, False),
        ({"timestamp": ""}, False),
        ({"minutes_later": 6}, False),
        ({"minutes_later": 4}, True),
    ],
)
def test_webhook_authenticity(change, valid):
    sent = "2026-01-01T00:00:00Z"
    case = {"body": b"{}", "secret": "shh", "timestamp": sent, "minutes_later": 0} | change
    headers = {
        "x-zendesk-webhook-signature": sign("shh", sent, b"{}"),
        "x-zendesk-webhook-signature-timestamp": case["timestamp"],
    }
    request = WebhookRequest("POST", "https://hook.test", headers, case["body"])
    now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=case["minutes_later"])
    assert is_authentic(request, case["secret"], now) is valid
