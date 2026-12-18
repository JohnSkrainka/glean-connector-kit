"""The contract a connector implements. The engine handles everything else."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import datetime

from connector_kit.models import (
    DatasourceSpec,
    Document,
    DocumentRef,
    Identities,
    Permissions,
    Record,
)


class FullCrawlRequired(Exception):
    """The source cannot answer an incremental query correctly. Run a full crawl instead."""


class Source(ABC):
    @property
    @abstractmethod
    def datasource(self) -> DatasourceSpec: ...

    @abstractmethod
    def list_all(self) -> Iterable[Record]:
        """Every live record. Must raise, never stop early, if it cannot read them all."""

    @abstractmethod
    def list_changed(self, since: datetime) -> Iterable[Record]:
        """Records created or modified at or after `since`. Duplicates are fine."""

    @abstractmethod
    def list_deleted(self, since: datetime) -> Iterable[DocumentRef]:
        """Records deleted at or after `since`. Return nothing if the source has no such feed;
        the next full crawl then removes them."""

    @abstractmethod
    def get(self, object_type: str, record_id: str) -> Record | None:
        """Current state of one record, or None if it is gone. Used by webhooks."""

    @abstractmethod
    def list_identities(self) -> Identities: ...

    @abstractmethod
    def map_permissions(self, record: Record) -> Permissions: ...

    @abstractmethod
    def map_document(self, record: Record) -> Document: ...

    @abstractmethod
    def document_ref(self, object_type: str, record_id: str) -> DocumentRef: ...

    def expected_count(self) -> int | None:
        """The source's own total, if it has one, as an independent check on `list_all`."""
        return None

    def permission_fingerprint(self) -> str:
        """Changes whenever access changes without any record being modified.

        For example, moving an owner to another team alters who can see their deals, but the
        deals' modified dates stay the same. A new fingerprint forces a full crawl.
        """
        return ""
