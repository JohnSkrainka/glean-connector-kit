"""Source-neutral types. Connectors produce these; only the sink knows Glean's wire format."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Record:
    """A raw object from the source system, not yet mapped."""

    object_type: str
    id: str
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class DocumentRef:
    object_type: str
    id: str


@dataclass(frozen=True)
class Permissions:
    """Who can see a document. The default is nobody, so forgetting to map is safe."""

    users: frozenset[str] = frozenset()  # datasource user IDs
    groups: frozenset[str] = frozenset()
    public: bool = False

    @property
    def is_empty(self) -> bool:
        return not (self.users or self.groups or self.public)


@dataclass(frozen=True)
class Document:
    ref: DocumentRef
    title: str
    url: str
    body: str
    permissions: Permissions
    created_at: datetime | None = None
    updated_at: datetime | None = None
    owner_id: str | None = None
    properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class User:
    id: str
    email: str
    name: str
    active: bool = True


@dataclass(frozen=True)
class Identities:
    users: tuple[User, ...]
    groups: Mapping[str, frozenset[str]]  # group name -> member user IDs


@dataclass(frozen=True)
class PropertySpec:
    name: str
    label: str


@dataclass(frozen=True)
class DatasourceSpec:
    """What an admin would otherwise type into Glean's custom datasource form."""

    name: str
    display_name: str
    category: str  # a Glean DatasourceCategory value
    url_regex: str
    home_url: str
    object_types: Mapping[str, str]  # object type -> display label
    properties: tuple[PropertySpec, ...] = ()
