"""Maps HubSpot companies and deals, and who may see them, into documents."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from typing import Any

import httpx

from connector_kit.http import HttpClient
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
from connectors.hubspot.auth import HubSpotAuth
from connectors.hubspot.client import HubSpotClient, daily_limit_reached

ADMINS = "crm-admins"


@dataclass(frozen=True)
class ObjectMapping:
    type_id: str  # HubSpot's numeric type, used in record URLs
    title: str
    body: tuple[tuple[str, str], ...]  # (property, label) shown in the searchable text
    facets: tuple[tuple[str, str], ...]

    @property
    def properties(self) -> tuple[str, ...]:
        names = [self.title, *(p for p, _ in self.body + self.facets)]
        return tuple(dict.fromkeys([*names, "hubspot_owner_id", "hs_lastmodifieddate"]))


OBJECTS: dict[str, ObjectMapping] = {
    "companies": ObjectMapping(
        "0-2",
        "name",
        (
            ("description", "Description"),
            ("domain", "Domain"),
            ("industry", "Industry"),
            ("city", "City"),
            ("state", "State"),
        ),
        (("industry", "Industry"), ("lifecyclestage", "Lifecycle stage")),
    ),
    "deals": ObjectMapping(
        "0-3",
        "dealname",
        (
            ("description", "Description"),
            ("amount", "Amount"),
            ("dealstage", "Stage"),
            ("closedate", "Close date"),
        ),
        (("dealstage", "Deal stage"), ("pipeline", "Pipeline")),
    ),
}
# Glean object types, singular and without spaces or underscores.
DOCUMENT_TYPES = {"companies": "company", "deals": "deal"}


class HubSpotSource(Source):
    """Create one per run: owners and teams are read once and reused."""

    def __init__(self, client: HubSpotClient, portal_id: str, admin_emails: frozenset[str]) -> None:
        self._client = client
        self._portal_id = portal_id
        self._admin_emails = admin_emails

    @property
    def datasource(self) -> DatasourceSpec:
        facets = {name: label for m in OBJECTS.values() for name, label in m.facets}
        return DatasourceSpec(
            name="hubspotcrm",
            display_name="HubSpot CRM",
            category="CRM",
            url_regex=rf"https://app\.hubspot\.com/contacts/{self._portal_id}/record/.*",
            home_url=f"https://app.hubspot.com/contacts/{self._portal_id}",
            object_types={"company": "Company", "deal": "Deal"},
            properties=tuple(PropertySpec(n, label) for n, label in facets.items()),
        )

    def list_all(self) -> Iterator[Record]:
        for object_type, mapping in OBJECTS.items():
            for row in self._client.list_objects(object_type, mapping.properties):
                yield Record(object_type, row["id"], row)

    def list_changed(self, since: datetime) -> Iterator[Record]:
        for object_type, mapping in OBJECTS.items():
            for row in self._client.search_modified(object_type, since, mapping.properties):
                yield Record(object_type, row["id"], row)

    def list_deleted(self, since: datetime) -> Iterator[DocumentRef]:
        # There is no filter on archive time, so read the recycle bin (90 days) and filter here.
        for object_type in OBJECTS:
            for row in self._client.list_objects(object_type, (), archived=True):
                archived_at = _time(row.get("archivedAt"))
                if archived_at is None or archived_at >= since:
                    yield self.document_ref(object_type, row["id"])

    def get(self, object_type: str, record_id: str) -> Record | None:
        row = self._client.get_object(object_type, record_id, OBJECTS[object_type].properties)
        return Record(object_type, record_id, row) if row else None

    def expected_count(self) -> int:
        return sum(self._client.count(object_type) for object_type in OBJECTS)

    def list_identities(self) -> Identities:
        groups: dict[str, set[str]] = {ADMINS: set()}
        users = []
        for owner in self._owners.values():
            users.append(
                User(
                    id=owner["id"],
                    email=owner["email"],
                    name=f"{owner.get('firstName') or ''} {owner.get('lastName') or ''}".strip()
                    or owner["email"],
                )
            )
            if owner["email"].lower() in self._admin_emails:
                groups[ADMINS].add(owner["id"])
            for team in owner.get("teams", []):
                groups.setdefault(_team_group(team), set()).add(owner["id"])
        return Identities(tuple(users), {name: frozenset(m) for name, m in groups.items()})

    def map_permissions(self, record: Record) -> Permissions:
        """Owner, the owner's primary team, and the configured admins. See ADR 0002."""
        owner = self._owners.get(record.raw["properties"].get("hubspot_owner_id") or "")
        if owner is None:  # unassigned, or the owner was deactivated
            return Permissions(groups=frozenset({ADMINS}))
        teams = {_team_group(t) for t in owner.get("teams", []) if t.get("primary")}
        return Permissions(users=frozenset({owner["id"]}), groups=frozenset({ADMINS, *teams}))

    def map_document(self, record: Record) -> Document:
        mapping = OBJECTS[record.object_type]
        props: Mapping[str, Any] = record.raw["properties"]
        permissions = self.map_permissions(record)
        ref = self.document_ref(record.object_type, record.id)
        return Document(
            ref=ref,
            title=props.get(mapping.title) or f"Untitled {ref.object_type} {record.id}",
            url=f"https://app.hubspot.com/contacts/{self._portal_id}/record/{mapping.type_id}/{record.id}",
            body="\n".join(f"{label}: {props[p]}" for p, label in mapping.body if props.get(p)),
            permissions=permissions,
            created_at=_time(record.raw.get("createdAt")),
            updated_at=_time(record.raw.get("updatedAt")),
            owner_id=next(iter(permissions.users), None),
            properties={p: str(props[p]) for p, _ in mapping.facets if props.get(p)},
        )

    def document_ref(self, object_type: str, record_id: str) -> DocumentRef:
        name = DOCUMENT_TYPES[object_type]
        return DocumentRef(name, f"{name}-{record_id}")

    def permission_fingerprint(self) -> str:
        """Covers what document permissions depend on. Group membership is pushed every run."""
        primary = {
            owner_id: sorted(t["id"] for t in owner.get("teams", []) if t.get("primary"))
            for owner_id, owner in self._owners.items()
        }
        return hashlib.sha256(json.dumps(primary, sort_keys=True).encode()).hexdigest()

    @cached_property
    def _owners(self) -> dict[str, dict[str, Any]]:
        # Queues are owners too, but have no email and cannot sign in.
        return {o["id"]: o for o in self._client.list_owners() if o.get("email")}


def _team_group(team: Mapping[str, Any]) -> str:
    return f"team-{team['id']}"  # IDs, because names can change and can contain spaces


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(UTC) if value else None


def build(secrets: SecretStore, env: Mapping[str, str]) -> HubSpotSource:
    base_url = env.get("HUBSPOT_BASE_URL", "https://api.hubapi.com")
    raw = httpx.Client(timeout=30)
    auth = HubSpotAuth(HttpClient(raw), secrets, base_url)
    http = HttpClient(
        raw,
        lambda: {"Authorization": f"Bearer {auth.access_token()}"},
        is_quota_exhausted=daily_limit_reached,
    )
    admins = frozenset(_split(env.get("HUBSPOT_ADMIN_EMAILS", "")))
    return HubSpotSource(HubSpotClient(http, base_url), env["HUBSPOT_PORTAL_ID"], admins)


def _split(value: str) -> Iterable[str]:
    return (part.strip().lower() for part in value.split(",") if part.strip())
