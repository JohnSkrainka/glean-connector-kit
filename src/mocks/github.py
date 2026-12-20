"""A stand-in for the GitHub endpoints the connector uses. One row per page, to exercise paging."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response


@dataclass
class MockGitHub:
    private: dict[str, bool] = field(default_factory=lambda: {"acme/app": True, "acme/site": False})
    collaborators: dict[str, list[str]] = field(
        default_factory=lambda: {"acme/app": ["Ana", "Unmapped"]}
    )
    issues: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    failures: list[Response] = field(default_factory=list)  # responses to return first

    def __post_init__(self) -> None:
        for repo in self.private:
            self.issues.setdefault(repo, [])

    def add(self, repo: str, number: int, pull: bool = False, updated: str = "") -> None:
        stamp = updated or "2026-01-01T00:00:00Z"
        row = {
            "number": number, "title": f"{repo} {number}", "body": None, "state": "open",
            "html_url": f"https://github.com/{repo}/{'pull' if pull else 'issues'}/{number}",
            "user": {"login": "Ana"}, "created_at": stamp, "updated_at": stamp,
        }  # fmt: skip
        self.issues[repo].append(row | ({"pull_request": {}} if pull else {}))


def stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_app(github: MockGitHub) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def gate(request: Request, call_next: Any) -> Response:
        if github.failures:
            return github.failures.pop(0)
        response: Response = await call_next(request)
        return response

    @app.get("/repos/{owner}/{name}")
    async def repository(owner: str, name: str) -> dict[str, Any]:
        return {"private": github.private[f"{owner}/{name}"]}

    @app.get("/repos/{owner}/{name}/collaborators")
    async def collaborators(owner: str, name: str) -> list[dict[str, str]]:
        return [{"login": login} for login in github.collaborators[f"{owner}/{name}"]]

    @app.get("/repos/{owner}/{name}/issues")
    async def issues(
        request: Request, owner: str, name: str, since: str = "", page: int = 1
    ) -> Response:
        rows = [r for r in github.issues[f"{owner}/{name}"] if r["updated_at"] >= since]
        following = request.url.include_query_params(page=page + 1)
        headers = {"Link": f'<{following}>; rel="next"'} if page < len(rows) else {}
        return JSONResponse(rows[page - 1 : page], headers=headers)

    @app.get("/repos/{owner}/{name}/issues/{number}")
    async def issue(owner: str, name: str, number: int) -> Response:
        for row in github.issues[f"{owner}/{name}"]:
            if row["number"] == number:
                return JSONResponse(row)
        return JSONResponse({"message": "This issue was deleted"}, 410)

    return app
