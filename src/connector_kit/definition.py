"""The dataclass that describes a source. Fill one in and register it; the kit does the rest."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import httpx

from connector_kit.auth import Auth
from connector_kit.feeds import Api, Feed, Params
from connector_kit.models import Permissions, User
from connector_kit.rows import Getter, Row


@dataclass(frozen=True)
class Facet:
    """A value people can filter by in Glean."""

    name: str
    label: str
    value: Getter


@dataclass(frozen=True)
class Lookup:
    """How to read one record by ID, which webhooks need."""

    path: str
    params: Params = field(default_factory=dict)
    result: str = ""  # where the record sits in the response, if not at the top
    # Splits an ID that has several parts. The parts fill `path` and are added to the row.
    parts: Callable[[str], Mapping[str, str]] = lambda record_id: {"id": record_id}
    is_gone: Callable[[Row], bool] = lambda row: False  # deleted, but still returned


@dataclass(frozen=True)
class ObjectType:
    """One kind of record and the document it becomes.

    `url`, `record_id` and `document_id` are templates. The first two are filled in from the row,
    and `url` from the settings too. `document_id` gets only the record's `{id}`, because that is
    all that is known about a deleted record.
    """

    name: str  # what the source calls it
    label: str
    feed: Feed  # types that share one feed object are read together, once
    lookup: Lookup
    title: Getter
    url: str
    document_type: str = ""  # Glean's name: no spaces or underscores. Defaults to `name`
    record_id: str = "{id}"
    document_id: str = "{id}"
    changes: Feed | None = None  # defaults to `feed`, limited by time
    deletions: Feed | None = None  # without one, the next full crawl finds deletions
    matches: Callable[[Row], bool] = lambda row: True  # tells apart types that share a feed
    body: Getter = lambda row: ""
    created_at: Getter = "created_at"
    updated_at: Getter = "updated_at"
    owner: Getter | None = None  # a user ID
    facets: tuple[Facet, ...] = ()


@dataclass(frozen=True)
class Directory:
    """The source's people, and what each value of a record's access fields grants.

    `by_field={"group_id": {"7": Permissions(...)}}` grants that access on every record whose
    `group_id` is 7. The key "" covers records where the field is empty. Grants add up, and a
    record that matches nothing gets only `always`, so a gap hides it.
    """

    users: tuple[User, ...]
    groups: Mapping[str, frozenset[str]]  # group name -> member user IDs
    by_field: Mapping[str, Mapping[str, Permissions]]
    always: Permissions = field(default_factory=Permissions)


@dataclass(frozen=True)
class WebhookRequest:
    method: str
    url: str
    headers: Mapping[str, str]  # lower-case names
    body: bytes


@dataclass(frozen=True)
class Webhook:
    secret: str  # name of the signing secret in the secret store
    is_authentic: Callable[[WebhookRequest, str], bool]
    records: Callable[[bytes], list[tuple[str, str]]]  # (object type, ID) pairs to re-read


@dataclass(frozen=True)
class SourceDefinition:
    name: str
    label: str
    # What Glean needs to know about the datasource. Both URLs are filled in from the settings.
    datasource: str
    display_name: str
    category: str
    home_url: str
    url_regex: str

    base_url: str  # override with <NAME>_BASE_URL
    auth: Auth
    objects: tuple[ObjectType, ...]
    directory: Callable[[Api], Directory]

    # Setting name -> default, or None if it is required. `portal_id` of `hubspot` is read from
    # HUBSPOT_PORTAL_ID.
    settings: Mapping[str, str | None] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    follow_redirects: bool = False
    # The source's own total, if it has one, as an independent check on full crawls.
    total: Callable[[Api], int] | None = None
    webhook: Webhook | None = None
    # See HttpClient. Only for sources that signal limits in their own way.
    is_quota_exhausted: Callable[[httpx.Response], bool] = lambda response: False
    rate_limit_wait: Callable[[httpx.Response], float | None] = lambda response: None
