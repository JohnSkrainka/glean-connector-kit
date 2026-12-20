"""Turns a SourceDefinition into the Source that the engine runs."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict
from datetime import datetime
from functools import cached_property

import httpx

from connector_kit.definition import Directory, ObjectType, SourceDefinition
from connector_kit.feeds import Api, Feed
from connector_kit.http import ApiError, HttpClient
from connector_kit.models import (
    DatasourceSpec,
    Document,
    DocumentRef,
    Identities,
    Permissions,
    PropertySpec,
    Record,
)
from connector_kit.rows import Row, parse_time, pick
from connector_kit.secrets import SecretStore
from connector_kit.source import Source


def connect(
    definition: SourceDefinition,
    secrets: SecretStore,
    env: Mapping[str, str],
    *,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> RestSource:
    settings = _settings(definition, env)
    base_url = base_url_of(definition, env)
    raw = client or httpx.Client(timeout=30, follow_redirects=definition.follow_redirects)
    sign_in = definition.auth.headers(HttpClient(raw, sleep=sleep), secrets, base_url)
    http = HttpClient(
        raw,
        lambda: {**definition.headers, **sign_in()},
        is_quota_exhausted=definition.is_quota_exhausted,
        rate_limit_wait=definition.rate_limit_wait,
        sleep=sleep,
    )
    return RestSource(definition, Api(http, base_url, settings, sleep))


def base_url_of(definition: SourceDefinition, env: Mapping[str, str]) -> str:
    override = env.get(f"{definition.name.upper()}_BASE_URL")
    return override or definition.base_url.format_map(_settings(definition, env))


def _settings(definition: SourceDefinition, env: Mapping[str, str]) -> dict[str, str]:
    found = {}
    for name, default in definition.settings.items():
        variable = f"{definition.name}_{name}".upper()
        value = env.get(variable, default)
        if value is None:
            raise ValueError(f"set {variable} to use the {definition.label} connector")
        found[name] = value
    return found


class RestSource(Source):
    """Create one per run: the directory is read once and reused."""

    def __init__(self, definition: SourceDefinition, api: Api) -> None:
        self._definition = definition
        self._api = api
        self._types = {t.name: t for t in definition.objects}

    @property
    def datasource(self) -> DatasourceSpec:
        definition, settings = self._definition, self._api.settings
        facets = {f.name: f.label for t in definition.objects for f in t.facets}
        return DatasourceSpec(
            name=definition.datasource,
            display_name=definition.display_name,
            category=definition.category,
            url_regex=definition.url_regex.format_map(settings),
            home_url=definition.home_url.format_map(settings),
            object_types={_document_type(t): t.label for t in definition.objects},
            properties=tuple(PropertySpec(name, label) for name, label in facets.items()),
        )

    # --- reading -------------------------------------------------------------------------------

    def list_all(self) -> Iterator[Record]:
        return self._read(lambda t: t.feed, None)

    def list_changed(self, since: datetime) -> Iterator[Record]:
        return self._read(lambda t: t.changes or t.feed, since)

    def list_deleted(self, since: datetime) -> Iterator[DocumentRef]:
        for record in self._read(lambda t: t.deletions, since):
            yield self.document_ref(record.object_type, record.id)

    def get(self, object_type: str, record_id: str) -> Record | None:
        lookup = self._types[object_type].lookup
        parts = lookup.parts(record_id)
        try:
            body = self._api.get(lookup.path.format_map(parts), lookup.params)
        except ApiError as exc:
            if exc.status in (404, 410):
                return None
            raise
        row = pick(body, lookup.result) if lookup.result else body
        return None if lookup.is_gone(row) else Record(object_type, record_id, {**parts, **row})

    def expected_count(self) -> int | None:
        return self._definition.total(self._api) if self._definition.total else None

    def _read(
        self, choose: Callable[[ObjectType], Feed | None], since: datetime | None
    ) -> Iterator[Record]:
        types = [(choose(t), t) for t in self._definition.objects]
        done: list[Feed] = []
        for feed, _ in types:
            if feed is None or any(feed is seen for seen in done):
                continue
            done.append(feed)
            sharing = [t for other, t in types if other is feed]
            for row in feed.read(self._api, since):
                kind = next((t for t in sharing if t.matches(row)), None)
                if kind:
                    yield Record(kind.name, kind.record_id.format_map(row), row)

    # --- mapping -------------------------------------------------------------------------------

    def map_document(self, record: Record) -> Document:
        kind, row = self._types[record.object_type], record.raw
        ref = self.document_ref(record.object_type, record.id)
        owner = str(pick(row, kind.owner) or "") if kind.owner else ""
        facets = {f.name: pick(row, f.value) for f in kind.facets}
        return Document(
            ref=ref,
            title=pick(row, kind.title) or f"Untitled {ref.object_type} {record.id}",
            url=kind.url.format_map({**row, **self._api.settings}),
            body=pick(row, kind.body) or "",
            permissions=self.map_permissions(record),
            created_at=parse_time(pick(row, kind.created_at)),
            updated_at=parse_time(pick(row, kind.updated_at)),
            owner_id=owner if owner in self._user_ids else None,
            properties={name: str(value) for name, value in facets.items() if value},
        )

    def document_ref(self, object_type: str, record_id: str) -> DocumentRef:
        kind = self._types[object_type]
        return DocumentRef(_document_type(kind), kind.document_id.format(id=record_id))

    # --- access --------------------------------------------------------------------------------

    def list_identities(self) -> Identities:
        return Identities(self._directory.users, self._directory.groups)

    def map_permissions(self, record: Record) -> Permissions:
        granted = [self._directory.always]
        for name, grants in self._directory.by_field.items():
            granted.append(grants.get(_key(record.raw, name), Permissions()))
        return Permissions(
            users=frozenset().union(*(g.users for g in granted)),
            groups=frozenset().union(*(g.groups for g in granted)),
            public=any(g.public for g in granted),
        )

    def permission_fingerprint(self) -> str:
        """Covers what document permissions depend on. Group membership is pushed every run."""
        grants = {
            name: {value: asdict(granted) for value, granted in values.items()}
            for name, values in self._directory.by_field.items()
        }
        content = json.dumps(
            [asdict(self._directory.always), grants], sort_keys=True, default=sorted
        )
        return hashlib.sha256(content.encode()).hexdigest()

    @cached_property
    def _directory(self) -> Directory:
        return self._definition.directory(self._api)

    @cached_property
    def _user_ids(self) -> frozenset[str]:
        return frozenset(user.id for user in self._directory.users)


def _document_type(kind: ObjectType) -> str:
    return kind.document_type or kind.name


def _key(row: Row, name: str) -> str:
    value = pick(row, name)
    return "" if value is None else str(value)
