"""The only module that talks to Glean, through the official SDK."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Any, Protocol

import httpx
from glean.api_client import Glean, models
from glean.api_client.errors import GleanError
from glean.api_client.utils import BackoffStrategy, RetryConfig

from connector_kit.http import Throttle
from connector_kit.models import DatasourceSpec, Document, DocumentRef, Identities

log = logging.getLogger(__name__)

# Glean's published limits: 600 documents per minute on /indexdocuments, 30 requests per second
# on endpoints without their own limit. Stay a little under both.
INDEX_BATCH = 50
INDEX_BATCHES_PER_SECOND = 550 / 60 / INDEX_BATCH
DELETES_PER_SECOND = 25
MAX_PAGE_BYTES = 5 * 1024 * 1024


class Sink(Protocol):
    def register(self, spec: DatasourceSpec) -> None: ...
    def push_identities(self, identities: Identities) -> None: ...
    def replace_all(self, documents: Iterable[Document]) -> int: ...
    def upsert(self, documents: Iterable[Document]) -> int: ...
    def delete(self, refs: Iterable[DocumentRef]) -> int: ...


def pages[T](
    items: Iterable[T], max_items: int, max_bytes: int, size: Callable[[T], int]
) -> Iterator[tuple[list[T], bool]]:
    """Yield (page, is_last), and always at least one page so an upload can be closed."""
    page: list[T] = []
    used = 0
    for item in items:
        item_size = size(item)
        if page and (len(page) >= max_items or used + item_size > max_bytes):
            yield page, False
            page, used = [], 0
        page.append(item)
        used += item_size
    yield page, True


class GleanSink:
    def __init__(
        self,
        server_url: str,
        api_token: str,
        datasource: str,
        *,
        client: httpx.Client | None = None,
        page_size: int = 500,
        index_throttle: Throttle | None = None,
    ) -> None:
        self._glean = Glean(
            api_token=api_token,
            server_url=server_url,
            client=client,
            timeout_ms=60_000,
            # Retries 429 and 5xx, and honours Retry-After.
            retry_config=RetryConfig(
                "backoff", BackoffStrategy(500, 30_000, 2, 300_000, jitter_ms=1000), True
            ),
        )
        self._datasource = datasource
        self._page_size = page_size
        self._index_throttle = index_throttle or Throttle(INDEX_BATCHES_PER_SECOND)
        self._delete_throttle = Throttle(DELETES_PER_SECOND)

    def register(self, spec: DatasourceSpec) -> None:
        category = models.DatasourceCategory(spec.category)
        self._glean.indexing.datasources.add(
            name=spec.name,
            display_name=spec.display_name,
            datasource_category=category,
            url_regex=spec.url_regex,
            home_url=spec.home_url,
            # Documents and memberships refer to people by source user ID, not email.
            is_user_referenced_by_email=False,
            object_definitions=[
                models.ObjectDefinition(
                    name=name,
                    display_label=label,
                    doc_category=models.DocCategory(spec.category),
                    property_definitions=[
                        models.PropertyDefinition(
                            name=p.name,
                            display_label=p.label,
                            property_type=models.PropertyDefinitionPropertyType.TEXT,
                        )
                        for p in spec.properties
                    ],
                )
                for name, label in spec.object_types.items()
            ],
        )

    def push_identities(self, identities: Identities) -> None:
        permissions = self._glean.indexing.permissions
        users = [
            models.DatasourceUserDefinition(
                email=u.email, name=u.name, user_id=u.id, is_active=u.active
            )
            for u in identities.users
        ]
        groups = [models.DatasourceGroupDefinition(name=g) for g in sorted(identities.groups)]
        self._bulk(permissions.bulk_index_users, "users", users)
        self._bulk(permissions.bulk_index_groups, "groups", groups)
        for group, members in sorted(identities.groups.items()):
            # An emptied group is still sent, as one empty page, so that its members lose access.
            rows = [
                models.DatasourceBulkMembershipDefinition(member_user_id=m) for m in sorted(members)
            ]
            self._bulk(permissions.bulk_index_memberships, "memberships", rows, group=group)

    def replace_all(self, documents: Iterable[Document]) -> int:
        """Replace the entire index. Anything not in `documents` is deleted by Glean."""
        return self._bulk(
            self._glean.indexing.documents.bulk_index,
            "documents",
            (self._to_glean(d) for d in documents),
        )

    def upsert(self, documents: Iterable[Document]) -> int:
        total = 0
        for page, _ in pages(
            (self._to_glean(d) for d in documents), INDEX_BATCH, MAX_PAGE_BYTES, _size
        ):
            if page:
                self._index_throttle.wait()
                self._glean.indexing.documents.index(datasource=self._datasource, documents=page)
                total += len(page)
        return total

    def delete(self, refs: Iterable[DocumentRef]) -> int:
        total = 0
        for ref in refs:
            self._delete_throttle.wait()
            # Succeeds even if the document is not there, so repeats are harmless.
            self._glean.indexing.documents.delete(
                datasource=self._datasource, object_type=ref.object_type, id=ref.id
            )
            total += 1
        return total

    def _bulk(
        self, endpoint: Callable[..., Any], field: str, items: Iterable[Any], **extra: Any
    ) -> int:
        upload_id = uuid.uuid4().hex
        total = 0
        first = True
        for page, last in pages(items, self._page_size, MAX_PAGE_BYTES, _size):
            request = {
                "upload_id": upload_id,
                "datasource": self._datasource,
                field: page,
                "is_first_page": first,
                "is_last_page": last,
                **extra,
            }
            try:
                endpoint(**request)
            except GleanError as exc:
                if not (first and exc.status_code == 409):
                    raise
                # A crashed run left an upload open. The run lock means no live run owns it.
                log.warning("discarding an unfinished %s upload", field)
                endpoint(**request, force_restart_upload=True)
            first = False
            total += len(page)
        return total

    def _to_glean(self, doc: Document) -> models.DocumentDefinition:
        owner = models.UserReferenceDefinition(datasource_user_id=doc.owner_id)
        acl = doc.permissions
        return models.DocumentDefinition(
            datasource=self._datasource,
            object_type=doc.ref.object_type,
            id=doc.ref.id,
            title=doc.title,
            view_url=doc.url,
            body=models.ContentDefinition(mime_type="text/plain", text_content=doc.body),
            owner=owner if doc.owner_id else None,
            created_at=int(doc.created_at.timestamp()) if doc.created_at else None,
            updated_at=int(doc.updated_at.timestamp()) if doc.updated_at else None,
            permissions=models.DocumentPermissionsDefinition(
                allowed_users=[
                    models.UserReferenceDefinition(datasource_user_id=u) for u in sorted(acl.users)
                ],
                allowed_groups=sorted(acl.groups),
                allow_anonymous_access=acl.public,
                allow_all_datasource_users_access=False,
            ),
            custom_properties=[
                models.CustomProperty(name=k, value=v) for k, v in sorted(doc.properties.items())
            ],
        )


def _size(item: Any) -> int:
    return len(item.model_dump_json(by_alias=True).encode())
