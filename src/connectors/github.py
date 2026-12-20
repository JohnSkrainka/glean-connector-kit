"""GitHub issues and pull requests. Access is decided by repository, not by record."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import partial

import httpx

from connector_kit.auth import BearerToken
from connector_kit.definition import Directory, Facet, Lookup, ObjectType, SourceDefinition
from connector_kit.feeds import Api, LinkHeader, Listing, split
from connector_kit.http import parse_retry_after
from connector_kit.models import Permissions, User
from connector_kit.rows import Row


def _since(when: datetime) -> dict[str, str]:
    return {"since": when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}


def _author(row: Row) -> str:
    return str((row.get("user") or {}).get("login", "")).lower()


def _id_parts(record_id: str) -> dict[str, str]:
    repo, _, number = record_id.rpartition("#")
    return {"_repo": repo, "number": number}


# Issues and pull requests come in one list. GitHub has no feed of deleted ones, so the nightly
# full crawl removes them.
_issue_or_pull = partial(
    ObjectType,
    feed=Listing(
        "/repos/{_repo}/issues",
        LinkHeader(),
        {"state": "all", "sort": "created", "direction": "asc", "per_page": "100"},
        since=_since,
        each=("_repo", "repos"),
    ),
    lookup=Lookup("/repos/{_repo}/issues/{number}", parts=_id_parts),
    record_id="{_repo}#{number}",
    title="title",
    url="{html_url}",
    body="body",
    owner=_author,
    facets=(Facet("repo", "Repository", "_repo"), Facet("state", "State", "state")),
)


def directory(api: Api) -> Directory:
    """Public repositories are open to everyone, private ones to their collaborators."""
    # GitHub rarely exposes work emails, so logins are matched to them by configuration.
    emails: Mapping[str, str] = {
        login.lower(): email for login, email in json.loads(api.settings["emails"]).items()
    }
    access, groups = {}, {}
    for repo in split(api.settings["repos"]):
        if not api.get(f"/repos/{repo}")["private"]:
            access[repo] = Permissions(public=True)
            continue
        group = f"repo-{repo.replace('/', '-')}"
        access[repo] = Permissions(groups=frozenset({group}))
        people = LinkHeader().rows(api, f"/repos/{repo}/collaborators", {"per_page": "100"})
        groups[group] = frozenset(p["login"].lower() for p in people) & emails.keys()
    users = tuple(User(login, email, login) for login, email in emails.items())
    return Directory(users, groups, by_field={"_repo": access})


def rate_limit_wait(response: httpx.Response) -> float | None:
    """GitHub answers 403 as well as 429 when a limit is reached."""
    if response.status_code not in (403, 429):
        return None
    if (wait := parse_retry_after(response.headers.get("Retry-After"))) is not None:
        return wait
    if response.headers.get("X-RateLimit-Remaining") == "0":
        reset = float(response.headers.get("X-RateLimit-Reset", "0"))
        return max(0.0, reset - time.time())
    # The short-term limit may come without headers. GitHub asks for at least a minute then.
    return 60.0 if "secondary rate limit" in response.text.lower() else None


GITHUB = SourceDefinition(
    name="github",
    label="GitHub",
    datasource="githubissues",
    display_name="GitHub Issues",
    category="TICKETS",
    home_url="https://github.com",
    url_regex=r"https://github\.com/[^/]+/[^/]+/(issues|pull)/\d+.*",
    base_url="https://api.github.com",
    follow_redirects=True,  # renamed repositories redirect
    headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    auth=BearerToken(optional=True),
    # `repos` is comma separated. `emails` is a JSON object of login to work email.
    settings={"repos": None, "emails": "{}"},
    objects=(
        _issue_or_pull("issue", "Issue", matches=lambda row: "pull_request" not in row),
        _issue_or_pull("pull", "Pull request", matches=lambda row: "pull_request" in row),
    ),
    directory=directory,
    rate_limit_wait=rate_limit_wait,
)
