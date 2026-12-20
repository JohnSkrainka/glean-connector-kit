"""A stand-in for the Zendesk endpoints the connector uses, built from Zendesk's public docs.

One difference: the real export leaves out the most recent minute, and this one does not, so that
an edit in the console shows up at once. The engine re-reads five minutes, which covers the gap.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from mocks.base import MockApi

TOKEN = "mock-zendesk-token"
type PageAfter = Annotated[int, Query(alias="page[after]")]


def iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class MockZendesk(MockApi):
    """An in-memory account. Call the methods to act as a Zendesk user would."""

    tickets: dict[int, dict[str, Any]] = field(default_factory=dict)
    agents: dict[int, dict[str, Any]] = field(default_factory=dict)
    groups: dict[int, dict[str, Any]] = field(default_factory=dict)
    memberships: list[tuple[int, int]] = field(default_factory=list)  # (agent, group)
    page_size: int = 100  # lower it to exercise paging
    _next_id: int = 5000

    def add_group(self, group_id: int, name: str, public: bool = True) -> None:
        self.groups[group_id] = {"id": group_id, "name": name, "is_public": public}

    def add_agent(self, agent_id: int, email: str, *groups: int, **fields: Any) -> None:
        self.agents[agent_id] = {
            "id": agent_id, "email": email, "name": email.split("@")[0].title(), "role": "agent",
            "active": True, "suspended": False, "ticket_restriction": None,
            "custom_role_id": None,
        } | fields  # fmt: skip
        self.memberships = [m for m in self.memberships if m[0] != agent_id]
        self.memberships += [(agent_id, group) for group in groups]

    def create(self, when: datetime | None = None, **fields: Any) -> int:
        self._next_id += 1
        stamp = when or datetime.now(UTC)
        self.tickets[self._next_id] = {
            "id": self._next_id, "subject": "", "description": "", "status": "open",
            "priority": "normal", "group_id": None, "assignee_id": None,
            "created_at": iso(stamp), "updated_at": iso(stamp),
            "generated_timestamp": int(stamp.timestamp()),
        } | fields  # fmt: skip
        return self._next_id

    def update(self, ticket_id: int, when: datetime | None = None, **fields: Any) -> None:
        stamp = when or datetime.now(UTC)
        self.tickets[ticket_id] |= fields | {
            "updated_at": iso(stamp), "generated_timestamp": int(stamp.timestamp()),
        }  # fmt: skip

    def delete(self, ticket_id: int, when: datetime | None = None) -> None:
        self.update(ticket_id, when, status="deleted", deleted_at=iso(when or datetime.now(UTC)))


def create_app(zendesk: MockZendesk) -> FastAPI:
    app = FastAPI()
    zendesk.guard(
        app,
        token=lambda: TOKEN,
        rate_limited=lambda: JSONResponse({"error": "TooManyRequests"}, 429, {"Retry-After": "0"}),
        unauthorized=lambda: JSONResponse({"error": "Couldn't authenticate you"}, 401),
    )

    def page(request: Request, name: str, rows: list[dict[str, Any]], after: int) -> dict[str, Any]:
        end = after + zendesk.page_size
        more = end < len(rows)
        following = request.url.include_query_params(**{"page[after]": end})
        return {
            name: rows[after:end],
            "meta": {"has_more": more},
            "links": {"next": str(following) if more else None},
        }

    @app.get("/api/v2/incremental/tickets/cursor")
    async def export(
        request: Request, start_time: int = 0, cursor: str = "", exclude_deleted: bool = False
    ) -> dict[str, Any]:
        start, after = (int(x) for x in cursor.split("-")) if cursor else (start_time, 0)
        if start > time.time() - 60:
            raise HTTPException(400, "start_time must be more than one minute in the past")
        rows = [
            t
            for t in zendesk.tickets.values()
            if t["generated_timestamp"] >= start
            and not (exclude_deleted and t["status"] == "deleted")
        ]
        rows.sort(key=lambda t: (t["generated_timestamp"], t["id"]))
        if zendesk.truncate_lists_at is not None:
            rows = rows[: zendesk.truncate_lists_at]
        end = after + zendesk.page_size
        following = request.url.replace_query_params(
            cursor=f"{start}-{end}", exclude_deleted=str(exclude_deleted).lower()
        )
        # The export always returns a next address, even on the last page.
        return {
            "tickets": rows[after:end],
            "after_url": str(following),
            "end_of_stream": end >= len(rows),
        }

    @app.get("/api/v2/tickets/{ticket_id}")
    async def ticket(ticket_id: int) -> dict[str, Any]:
        row = zendesk.tickets.get(ticket_id)
        if row is None or row["status"] == "deleted":
            raise HTTPException(404, "RecordNotFound")
        return {"ticket": row}

    @app.get("/api/v2/deleted_tickets")
    async def deleted(request: Request, after: PageAfter = 0) -> dict[str, Any]:
        rows = [
            {"id": t["id"], "subject": t["subject"], "deleted_at": t["deleted_at"]}
            for t in zendesk.tickets.values()
            if t["status"] == "deleted"
        ]
        return page(request, "deleted_tickets", rows, after)

    @app.get("/api/v2/users")
    async def users(
        request: Request,
        role: Annotated[list[str] | None, Query(alias="role[]")] = None,
        after: PageAfter = 0,
    ) -> dict[str, Any]:
        rows = [u for u in zendesk.agents.values() if not role or u["role"] in role]
        return page(request, "users", rows, after)

    @app.get("/api/v2/groups")
    async def groups(request: Request, after: PageAfter = 0) -> dict[str, Any]:
        return page(request, "groups", list(zendesk.groups.values()), after)

    @app.get("/api/v2/group_memberships")
    async def memberships(request: Request, after: PageAfter = 0) -> dict[str, Any]:
        rows = [{"user_id": user, "group_id": group} for user, group in zendesk.memberships]
        return page(request, "group_memberships", rows, after)

    return app
