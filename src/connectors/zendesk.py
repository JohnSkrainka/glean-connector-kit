"""Zendesk support tickets. Access follows groups, assignees and each agent's restriction."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime

from connector_kit.auth import BearerToken
from connector_kit.definition import (
    Directory,
    Facet,
    Lookup,
    ObjectType,
    SourceDefinition,
    Webhook,
    WebhookRequest,
)
from connector_kit.feeds import Api, Listing, NextUrl, Params
from connector_kit.models import Permissions, User
from connector_kit.rows import Row, parse_time

ALL_TICKETS = "all-tickets"
MAX_AGE_SECONDS = 300
PAGE = {"page[size]": "100"}


def _pages(results: str) -> NextUrl:
    return NextUrl(results, url="links.next", more="meta.has_more")


def _recently_deleted(row: Row, since: datetime | None) -> bool:
    deleted_at = parse_time(row.get("deleted_at"))
    return since is None or deleted_at is None or deleted_at >= since


TICKETS = ObjectType(
    name="tickets",
    label="Ticket",
    document_type="ticket",
    document_id="ticket-{id}",
    # The export, not the ticket list: the list leaves out archived tickets, and filtering on
    # `updated_at` would miss system updates. It allows 10 requests a minute and sends
    # Retry-After, which the HTTP client follows.
    feed=Listing(
        "/api/v2/incremental/tickets/cursor",
        NextUrl("tickets", url="after_url", more=lambda body: not body["end_of_stream"]),
        {"start_time": "946684800", "exclude_deleted": "true"},  # the year 2000: everything
        since=lambda when: {"start_time": str(int(when.timestamp()))},
    ),
    # Kept for 30 days. Anything older is found by the next full crawl.
    deletions=Listing(
        "/api/v2/deleted_tickets", _pages("deleted_tickets"), PAGE, where=_recently_deleted
    ),
    lookup=Lookup(
        "/api/v2/tickets/{id}", result="ticket", is_gone=lambda row: row["status"] == "deleted"
    ),
    title="subject",
    url="https://{subdomain}.zendesk.com/agent/tickets/{id}",
    body="description",  # the first comment. Later ones are left out, as some are private notes
    owner="assignee_id",
    facets=(Facet("status", "Status", "status"), Facet("priority", "Priority", "priority")),
)


def directory(api: Api) -> Directory:
    """Grants only what the API proves. See ADR 0004."""
    people: Params = {**PAGE, "role[]": ["agent", "admin"]}
    agents = {
        str(u["id"]): u
        for u in _pages("users").rows(api, "/api/v2/users", people)
        if u["active"] and not u["suspended"] and u.get("email")
    }
    members: dict[str, set[str]] = {}
    for row in _pages("group_memberships").rows(api, "/api/v2/group_memberships", PAGE):
        members.setdefault(str(row["group_id"]), set()).add(str(row["user_id"]))

    sees_all = {i for i, agent in agents.items() if _sees_all(agent)}
    by_group = {i for i, agent in agents.items() if agent.get("ticket_restriction") == "groups"}
    everyone = frozenset({ALL_TICKETS})
    groups, access = {ALL_TICKETS: frozenset(sees_all)}, {"": Permissions(groups=everyone)}
    for group in _pages("groups").rows(api, "/api/v2/groups", PAGE):
        name, key = f"group-{group['id']}", str(group["id"])
        groups[name] = frozenset(members.get(key, set()) & (sees_all | by_group))
        # Private groups are for their members, even when someone can otherwise see every ticket.
        shared = everyone if group.get("is_public") else frozenset()
        access[key] = Permissions(groups=shared | {name})
    return Directory(
        users=tuple(User(i, a["email"], a["name"]) for i, a in agents.items()),
        groups=groups,
        by_field={
            "group_id": access,
            "assignee_id": {i: Permissions(users=frozenset({i})) for i in agents},
        },
    )


def _sees_all(agent: Row) -> bool:
    if agent["role"] == "admin":
        return True
    # A custom role can limit access in ways these endpoints do not show.
    return not agent.get("ticket_restriction") and not agent.get("custom_role_id")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), timestamp.encode() + body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def is_authentic(request: WebhookRequest, secret: str, now: datetime | None = None) -> bool:
    timestamp = request.headers.get("x-zendesk-webhook-signature-timestamp", "")
    try:
        sent = parse_time(timestamp)
    except ValueError:
        return False
    if not sent or abs(((now or datetime.now(UTC)) - sent).total_seconds()) > MAX_AGE_SECONDS:
        return False
    signature = request.headers.get("x-zendesk-webhook-signature", "")
    return hmac.compare_digest(sign(secret, timestamp, request.body).encode(), signature.encode())


def affected_records(body: bytes) -> list[tuple[str, str]]:
    event = json.loads(body)
    if not str(event.get("type", "")).startswith("zen:event-type:ticket."):
        return []
    return [("tickets", str(event["detail"]["id"]))]


ZENDESK = SourceDefinition(
    name="zendesk",
    label="Zendesk",
    datasource="zendesktickets",
    display_name="Zendesk Tickets",
    category="TICKETS",
    home_url="https://{subdomain}.zendesk.com/agent",
    url_regex=r"https://{subdomain}\.zendesk\.com/agent/tickets/\d+",
    base_url="https://{subdomain}.zendesk.com",
    settings={"subdomain": None},
    auth=BearerToken(),  # an admin's OAuth access token. Zendesk has deprecated API tokens
    objects=(TICKETS,),
    directory=directory,
    webhook=Webhook(
        secret="webhook_secret",  # noqa: S106 - the name of a secret, not its value
        is_authentic=is_authentic,
        records=affected_records,
    ),
)
