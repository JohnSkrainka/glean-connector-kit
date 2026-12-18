"""A stand-in for Glean's Indexing API, for use without a Glean instance.

Request shapes are validated with the official SDK's own models. On top of that it enforces the
rules Glean documents in prose: upload sessions, stale deletion, and naming limits. Search,
ranking and asynchronous processing are not simulated: changes apply at once.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from glean.api_client import models as m
from pydantic import BaseModel, ValidationError

TOKEN = "mock-glean-token"


@dataclass
class Datasource:
    config: m.CustomDatasourceConfig
    documents: dict[tuple[str, str], m.DocumentDefinition] = field(default_factory=dict)
    users: dict[str, m.DatasourceUserDefinition] = field(default_factory=dict)
    groups: set[str] = field(default_factory=set)
    members: dict[str, set[str]] = field(default_factory=dict)


@dataclass
class Upload:
    id: str
    items: list[Any] = field(default_factory=list)


class MockGlean:
    def __init__(self) -> None:
        self.datasources: dict[str, Datasource] = {}
        self.calls: list[str] = []
        self.failures: list[tuple[int, dict[str, str]]] = []  # responses to return first
        self._uploads: dict[tuple[str, str], Upload] = {}

    def can_see(self, datasource: str, object_type: str, doc_id: str, email: str) -> bool:
        ds = self.datasources[datasource]
        doc = ds.documents.get((object_type, doc_id.lower()))
        if doc is None or doc.permissions is None:
            return False
        if doc.permissions.allow_anonymous_access:
            return True
        ids = {uid for uid, u in ds.users.items() if u.email == email}
        groups = {g for g, members in ds.members.items() if members & ids and g in ds.groups}
        allowed = {u.datasource_user_id for u in doc.permissions.allowed_users or []}
        return bool(ids & allowed or groups & set(doc.permissions.allowed_groups or []))

    def visible_to(self, datasource: str, email: str) -> list[str]:
        docs = self.datasources[datasource].documents
        return sorted(
            doc.title or "" for (t, i), doc in docs.items() if self.can_see(datasource, t, i, email)
        )

    def bulk(
        self, kind: str, body: Any, items: list[Any], apply: Callable[[list[Any]], None]
    ) -> None:
        key = (body.datasource, kind)
        upload = self._uploads.get(key)
        if body.force_restart_upload and not body.is_first_page:
            raise HTTPException(400, "forceRestartUpload requires isFirstPage")
        if body.is_first_page:
            if upload and upload.id != body.upload_id and not body.force_restart_upload:
                raise HTTPException(409, "another upload is in progress")
            upload = self._uploads[key] = Upload(body.upload_id)
        if upload is None or upload.id != body.upload_id:
            raise HTTPException(400, "unknown uploadId: no first page was sent")
        upload.items += items
        if body.is_last_page:
            del self._uploads[key]
            apply(upload.items)

    def source(self, name: str) -> Datasource:
        if name not in self.datasources:
            raise HTTPException(400, f"datasource {name!r} is not registered")
        return self.datasources[name]

    def validate(self, ds: Datasource, doc: m.DocumentDefinition) -> tuple[str, str]:
        problems = []
        if doc.datasource != ds.config.name:
            problems.append("datasource does not match the request")
        if not doc.id or len(doc.id) > 200:
            problems.append("id is required, up to 200 characters")
        if not doc.object_type or re.search(r"[\s_]", doc.object_type):
            problems.append("objectType is required, without spaces or underscores")
        if not doc.view_url or not re.fullmatch(ds.config.url_regex or "", doc.view_url):
            problems.append("viewURL must match the datasource's urlRegex")
        if problems:
            raise HTTPException(400, f"{doc.id}: {'; '.join(problems)}")
        return (doc.object_type or "", (doc.id or "").lower())


def create_app(glean: MockGlean) -> FastAPI:
    app = FastAPI()

    async def parse[T: BaseModel](request: Request, model: type[T]) -> T:
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            raise HTTPException(401, "invalid indexing token")
        glean.calls.append(request.url.path.rsplit("/", 1)[-1])
        if glean.failures:
            status, headers = glean.failures.pop(0)
            raise HTTPException(status, "injected failure", headers)
        try:
            return model.model_validate(await request.json())
        except ValidationError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.exception_handler(HTTPException)
    async def on_error(_: Request, exc: HTTPException) -> Response:
        return JSONResponse({"message": exc.detail}, exc.status_code, exc.headers)

    @app.post("/api/index/v1/adddatasource")
    async def add_datasource(request: Request) -> Response:
        config = await parse(request, m.CustomDatasourceConfig)
        existing = glean.datasources.get(config.name)
        if existing:
            existing.config = config
        else:
            glean.datasources[config.name] = Datasource(config)
        return Response()

    @app.post("/api/index/v1/bulkindexdocuments")
    async def bulk_documents(request: Request) -> Response:
        body = await parse(request, m.BulkIndexDocumentsRequest)
        ds = glean.source(body.datasource)
        items = [(glean.validate(ds, d), d) for d in body.documents]

        def apply(all_items: list[Any]) -> None:
            ds.documents = dict(all_items)  # anything not in the upload is gone

        glean.bulk("documents", body, items, apply)
        return Response()

    @app.post("/api/index/v1/indexdocuments")
    async def index_documents(request: Request) -> Response:
        body = await parse(request, m.IndexDocumentsRequest)
        ds = glean.source(body.datasource)
        ds.documents.update([(glean.validate(ds, d), d) for d in body.documents])
        return Response()

    @app.post("/api/index/v1/deletedocument")
    async def delete_document(request: Request) -> Response:
        body = await parse(request, m.DeleteDocumentRequest)
        glean.source(body.datasource).documents.pop((body.object_type, body.id.lower()), None)
        return Response()

    @app.post("/api/index/v1/bulkindexusers")
    async def bulk_users(request: Request) -> Response:
        body = await parse(request, m.BulkIndexUsersRequest)
        ds = glean.source(body.datasource)

        def apply(users: list[Any]) -> None:
            ds.users = {u.user_id or u.email: u for u in users}
            for members in ds.members.values():
                members &= ds.users.keys()  # deleting a user deletes their memberships

        glean.bulk("users", body, list(body.users), apply)
        return Response()

    @app.post("/api/index/v1/bulkindexgroups")
    async def bulk_groups(request: Request) -> Response:
        body = await parse(request, m.BulkIndexGroupsRequest)
        ds = glean.source(body.datasource)
        if any(re.search(r"\s", g.name) for g in body.groups):
            raise HTTPException(400, "group names cannot contain spaces")

        def apply(groups: list[Any]) -> None:
            ds.groups = {g.name for g in groups}
            ds.members = {g: v for g, v in ds.members.items() if g in ds.groups}

        glean.bulk("groups", body, list(body.groups), apply)
        return Response()

    @app.post("/api/index/v1/bulkindexmemberships")
    async def bulk_memberships(request: Request) -> Response:
        body = await parse(request, m.BulkIndexMembershipsRequest)
        ds = glean.source(body.datasource)
        group = body.group
        if group is None or group not in ds.groups:
            raise HTTPException(400, f"unknown group {group!r}")

        def apply(rows: list[Any]) -> None:
            ds.members[group] = {r.member_user_id for r in rows}

        glean.bulk(f"memberships/{group}", body, list(body.memberships), apply)
        return Response()

    @app.post("/api/index/v1/checkdocumentaccess")
    async def check_access(request: Request) -> Response:
        body = await parse(request, m.CheckDocumentAccessRequest)
        allowed = glean.can_see(body.datasource, body.object_type, body.doc_id, body.user_email)
        return JSONResponse({"hasAccess": allowed})

    return app
