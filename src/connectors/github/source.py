"""GitHub issues and pull requests.

Differs from HubSpot in the ways that test the kit: token auth, Link-header paging, no deletion
feed, and access decided by repository rather than by record.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from functools import cached_property
from typing import Any

import httpx

from connector_kit.http import ApiError, HttpClient
from connector_kit.models import (
    DatasourceSpec,
    Document,
    DocumentRef,
    Identities,
    Permissions,
    PropertySpec,
    Record,
    User,
)
from connector_kit.secrets import SecretStore
from connector_kit.source import Source


class GitHubSource(Source):
    def __init__(
        self,
        http: HttpClient,
        base_url: str,
        repos: tuple[str, ...],
        emails: Mapping[str, str],
    ) -> None:
        self._http = http
        self._base = base_url
        self._repos = repos
        # GitHub rarely exposes work emails, so logins are matched to them by configuration.
        self._emails = {login.lower(): email for login, email in emails.items()}

    @property
    def datasource(self) -> DatasourceSpec:
        return DatasourceSpec(
            name="githubissues",
            display_name="GitHub Issues",
            category="TICKETS",
            url_regex=r"https://github\.com/[^/]+/[^/]+/(issues|pull)/\d+.*",
            home_url="https://github.com",
            object_types={"issue": "Issue", "pull": "Pull request"},
            properties=(PropertySpec("repo", "Repository"), PropertySpec("state", "State")),
        )

    def list_all(self) -> Iterator[Record]:
        return self._issues({})

    def list_changed(self, since: datetime) -> Iterator[Record]:
        return self._issues({"since": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})

    def list_deleted(self, since: datetime) -> Iterator[DocumentRef]:
        # GitHub has no feed of deleted issues. The nightly full crawl removes them.
        return iter(())

    def get(self, object_type: str, record_id: str) -> Record | None:
        repo, _, number = record_id.rpartition("#")
        try:
            row = self._http.request("GET", f"{self._base}/repos/{repo}/issues/{number}").json()
        except ApiError as exc:
            if exc.status in (404, 410):
                return None
            raise
        return self._record(repo, row)

    def list_identities(self) -> Identities:
        users: dict[str, User] = {}
        groups: dict[str, frozenset[str]] = {}
        for repo, members in self._collaborators.items():
            known = [m for m in members if m in self._emails]
            for login in known:
                users[login] = User(login, self._emails[login], login)
            groups[_group(repo)] = frozenset(known)
        for login, email in self._emails.items():
            users.setdefault(login, User(login, email, login))
        return Identities(tuple(users.values()), groups)

    def map_permissions(self, record: Record) -> Permissions:
        repo = record.raw["_repo"]
        if not self._private[repo]:
            return Permissions(public=True)
        return Permissions(groups=frozenset({_group(repo)}))

    def map_document(self, record: Record) -> Document:
        row = record.raw
        author = str((row.get("user") or {}).get("login", "")).lower()
        return Document(
            ref=self.document_ref(record.object_type, record.id),
            title=row["title"],
            url=row["html_url"],
            body=row.get("body") or "",
            permissions=self.map_permissions(record),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            owner_id=author if author in self._emails else None,
            properties={"repo": row["_repo"], "state": row["state"]},
        )

    def document_ref(self, object_type: str, record_id: str) -> DocumentRef:
        return DocumentRef(object_type, record_id)

    def permission_fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self._private, sort_keys=True).encode()).hexdigest()

    @cached_property
    def _private(self) -> dict[str, bool]:
        return {
            repo: bool(self._http.request("GET", f"{self._base}/repos/{repo}").json()["private"])
            for repo in self._repos
        }

    @cached_property
    def _collaborators(self) -> dict[str, list[str]]:
        # Only private repositories need a group; public ones are visible to everyone.
        return {
            repo: [m["login"].lower() for m in self._paged(f"/repos/{repo}/collaborators", {})]
            for repo, private in self._private.items()
            if private
        }

    def _issues(self, params: dict[str, str]) -> Iterator[Record]:
        for repo in self._repos:
            query = {"state": "all", "sort": "created", "direction": "asc"} | params
            for row in self._paged(f"/repos/{repo}/issues", query):
                yield self._record(repo, row)

    def _record(self, repo: str, row: dict[str, Any]) -> Record:
        kind = "pull" if "pull_request" in row else "issue"
        return Record(kind, f"{repo}#{row['number']}", {**row, "_repo": repo})

    def _paged(self, path: str, params: dict[str, str]) -> Iterator[dict[str, Any]]:
        url: str | None = str(httpx.URL(self._base + path, params=params | {"per_page": "100"}))
        while url:
            response = self._http.request("GET", url)
            yield from response.json()
            url = response.links.get("next", {}).get("url")


def _group(repo: str) -> str:
    return f"repo-{repo.replace('/', '-')}"


def build(secrets: SecretStore, env: Mapping[str, str]) -> GitHubSource:
    """GITHUB_REPOS is comma separated. GITHUB_EMAILS is a JSON object of login to work email."""
    token = secrets.read().get("token")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return GitHubSource(
        HttpClient(httpx.Client(timeout=30, follow_redirects=True), lambda: headers),
        env.get("GITHUB_BASE_URL", "https://api.github.com"),
        tuple(r.strip() for r in env["GITHUB_REPOS"].split(",") if r.strip()),
        json.loads(env.get("GITHUB_EMAILS", "{}")),
    )
