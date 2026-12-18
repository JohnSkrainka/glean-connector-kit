"""A stand-in for the HubSpot endpoints the connector uses, built from HubSpot's public docs.

It reproduces the behaviour that makes syncing hard: cursor paging, expiring tokens with rotating
refresh tokens, rate limits, the search result cap, and archived records missing from search.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, Response

CLIENT_ID = "mock-client"
CLIENT_SECRET = "mock-client-secret"
V = "2026-09"


def iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class MockHubSpot:
    """An in-memory portal. Call the methods to act as a HubSpot user would."""

    objects: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=lambda: {"companies": {}, "deals": {}}
    )
    owners: list[dict[str, Any]] = field(default_factory=list)
    refresh_token: str = "refresh-0"
    access_token: str = ""
    search_cap: int = 10_000
    failures: list[Response] = field(default_factory=list)  # responses to return first
    rate_limit_every: int = 0  # every Nth request gets a 429
    truncate_lists_at: int | None = None  # simulates a source that silently returns less
    requests: list[str] = field(default_factory=list)
    _next_id: int = 100

    def add_owner(self, owner_id: str, email: str, *teams: tuple[str, bool]) -> None:
        first = email.split("@")[0].title()
        self.owners = [o for o in self.owners if o["id"] != owner_id]
        self.owners.append(
            {
                "id": owner_id, "email": email, "firstName": first, "lastName": "Example",
                "type": "PERSON", "archived": False,
                "teams": [{"id": t, "name": f"Team {t}", "primary": p} for t, p in teams],
            }
        )  # fmt: skip

    def remove_owner(self, owner_id: str) -> None:
        self.owners = [o for o in self.owners if o["id"] != owner_id]

    def create(self, kind: str, when: datetime | None = None, **properties: str) -> str:
        self._next_id += 1
        object_id = str(self._next_id)
        stamp = iso(when or datetime.now(UTC))
        self.objects[kind][object_id] = {
            "id": object_id,
            "properties": {**properties, "hs_lastmodifieddate": stamp},
            "createdAt": stamp, "updatedAt": stamp, "archived": False,
        }  # fmt: skip
        return object_id

    def update(self, kind: str, object_id: str, when: datetime | None = None, **p: str) -> None:
        row = self.objects[kind][object_id]
        row["updatedAt"] = iso(when or datetime.now(UTC))
        row["properties"] |= p | {"hs_lastmodifieddate": row["updatedAt"]}

    def archive(self, kind: str, object_id: str, when: datetime | None = None) -> None:
        row = self.objects[kind][object_id]
        row |= {"archived": True, "archivedAt": iso(when or datetime.now(UTC))}


def create_app(hub: MockHubSpot) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def gate(request: Request, call_next: Any) -> Response:
        hub.requests.append(f"{request.method} {request.url.path}")
        if hub.failures:
            return hub.failures.pop(0)
        if hub.rate_limit_every and len(hub.requests) % hub.rate_limit_every == 0:
            return rate_limited("TEN_SECONDLY_ROLLING", {"Retry-After": "0"})
        if not request.url.path.startswith("/oauth/") and (
            not hub.access_token
            or request.headers.get("authorization") != f"Bearer {hub.access_token}"
        ):
            return JSONResponse({"status": "error", "category": "EXPIRED_AUTHENTICATION"}, 401)
        response: Response = await call_next(request)
        return response

    @app.post(f"/oauth/{V}/token")
    async def token(
        grant_type: str = Form(),
        client_id: str = Form(),
        client_secret: str = Form(),
        code: str = Form(""),
        refresh_token: str = Form(""),
    ) -> dict[str, Any]:
        if (client_id, client_secret) != (CLIENT_ID, CLIENT_SECRET):
            raise HTTPException(400, "invalid_client")
        if grant_type == "refresh_token" and refresh_token != hub.refresh_token:
            raise HTTPException(400, "invalid_grant")
        if grant_type == "authorization_code" and code != "mock-code":
            raise HTTPException(400, "invalid_grant")
        generation = int(hub.refresh_token.split("-")[1]) + 1
        hub.refresh_token, hub.access_token = f"refresh-{generation}", f"access-{generation}"
        return {
            "token_type": "bearer", "access_token": hub.access_token,
            "refresh_token": hub.refresh_token, "expires_in": 1800,
        }  # fmt: skip

    @app.get(f"/crm/owners/{V}")
    async def owners(limit: int = 100, after: int = 0, archived: bool = False) -> dict[str, Any]:
        return page([o for o in hub.owners if o["archived"] == archived], after, limit)

    @app.get(f"/crm/objects/{V}/{{kind}}")
    async def list_objects(
        kind: str, limit: int = 10, after: int = 0, archived: bool = False
    ) -> dict[str, Any]:
        rows = [r for r in hub.objects[kind].values() if r["archived"] == archived]
        if hub.truncate_lists_at is not None and not archived:
            rows = rows[: hub.truncate_lists_at]
        return page(rows, after, limit)

    @app.get(f"/crm/objects/{V}/{{kind}}/{{object_id}}")
    async def get_object(kind: str, object_id: str) -> dict[str, Any]:
        row = hub.objects[kind].get(object_id)
        if row is None or row["archived"]:
            raise HTTPException(404, "not found")
        return row

    @app.post(f"/crm/objects/{V}/{{kind}}/search")
    async def search(kind: str, query: dict[str, Any]) -> dict[str, Any]:
        rows = [r for r in hub.objects[kind].values() if not r["archived"]]
        for group in query["filterGroups"]:
            for f in group["filters"]:
                if (f["propertyName"], f["operator"]) != ("hs_lastmodifieddate", "GTE"):
                    raise HTTPException(400, "filter not supported by this mock")
                since = datetime.fromtimestamp(int(f["value"]) / 1000, UTC)
                rows = [r for r in rows if datetime.fromisoformat(r["updatedAt"]) >= since]
        rows.sort(key=lambda r: (r["updatedAt"], int(r["id"])))
        after, limit = int(query.get("after", 0)), query.get("limit", 10)
        if limit > 200 or after + limit > hub.search_cap:
            raise HTTPException(400, "cannot page past the search result cap")
        return {"total": len(rows)} | page(rows, after, limit)

    return app


def rate_limited(policy: str, headers: dict[str, str] | None = None) -> Response:
    body = {"status": "error", "errorType": "RATE_LIMIT", "policyName": policy}
    return JSONResponse(body, 429, headers)


def page(rows: list[dict[str, Any]], after: int, limit: int) -> dict[str, Any]:
    body: dict[str, Any] = {"results": rows[after : after + limit]}
    if after + limit < len(rows):
        body["paging"] = {"next": {"after": str(after + limit)}}
    return body
