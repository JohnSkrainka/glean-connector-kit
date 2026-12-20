"""Mock sources and one Glean instance, joined by the real definitions and engine."""

from __future__ import annotations

import contextlib
import copy
import inspect
import itertools
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import httpx
from glean.api_client import models

import connector_kit
from connector_console.workspaces import ADMIN, PEOPLE, WORKSPACES, Workspace, email_of
from connector_kit.auth import NoAuth
from connector_kit.engine import Mode, SyncEngine
from connector_kit.metrics import SyncResult
from connector_kit.models import Document, Record
from connector_kit.rest import RestSource, connect
from connector_kit.secrets import MemorySecretStore
from connector_kit.sink import GleanSink
from connector_kit.state import MemoryStateStore
from mocks import glean as mock_glean
from mocks.server import serve

type JsonDict = dict[str, Any]
type Documents = dict[tuple[str, str], models.DocumentDefinition]
type Members = dict[str, set[str]]

RUNS_KEPT = 30
TRUNCATE_AT = 2  # rows per list when the source is set to lose data


class Connection:
    """One source connected to Glean, and the history of what its syncs did."""

    def __init__(self, workspace: Workspace, glean: mock_glean.MockGlean, glean_url: str) -> None:
        self.workspace = workspace
        self.mock = workspace.mock
        self.webhooks = False
        self.runs: list[JsonDict] = []
        self.loads: dict[int, JsonDict] = {}  # what each run changed in Glean, by run ID
        self._run_ids = itertools.count(1)
        self._state = MemoryStateStore()
        self._glean = glean
        self._definition = workspace.definition
        self._name = self._definition.datasource
        url, self._stop = serve(workspace.app())
        self._env = workspace.env | {f"{self._definition.name.upper()}_BASE_URL": url}
        self._secrets = MemorySecretStore(workspace.secrets)
        self._client = httpx.Client(timeout=30)
        self._sink = GleanSink(glean_url, mock_glean.TOKEN, self._name)
        self._sink.register(self._source().datasource)

    def close(self) -> None:
        self._stop()
        self._client.close()

    def _source(self) -> RestSource:
        return connect(self._definition, self._secrets, self._env, client=self._client)

    @property
    def datasource(self) -> mock_glean.Datasource:
        return self._glean.datasources[self._name]

    # --- acting as the source's users ----------------------------------------------------------

    def create(self, kind: str, title: str, owner: str) -> None:
        self._notify(kind, self.workspace.create(kind, title, owner))

    def update(self, kind: str, record_id: str, title: str | None, owner: str | None) -> None:
        self.workspace.update(kind, record_id, title, owner)
        self._notify(kind, record_id)

    def delete(self, kind: str, record_id: str) -> None:
        self.workspace.delete(kind, record_id)
        self._notify(kind, record_id)

    def sample_edit(self) -> bool:
        edited = self.workspace.sample_edit()
        if edited:
            self._notify(*edited)
        return edited is not None

    def exists(self, kind: str, record_id: str) -> bool:
        row = self.workspace.find(kind, record_id)
        return row is not None and not self.workspace.is_deleted(row)

    # --- syncing -------------------------------------------------------------------------------

    def sync(self, mode: Mode, allow_shrink: bool) -> None:
        self._attempt(mode, lambda engine: engine.run(mode, allow_shrink=allow_shrink))

    def _notify(self, kind: str, record_id: str) -> None:
        # Skips the signature check and the queue, which have their own tests.
        if self.webhooks and self._synced():
            self._attempt("webhook", lambda engine: engine.refresh([(kind, record_id)]))

    def _synced(self) -> bool:
        return self._state.load(self._name).watermark is not None

    def _attempt(self, requested: str, action: Callable[[SyncEngine], object]) -> None:
        before = (len(self.mock.requests), self.mock.rejected, len(self._glean.calls))
        documents, members = dict(self.datasource.documents), _members(self.datasource)
        engine = SyncEngine(self._source(), self._sink, self._state, self)
        # A failure is already in the metrics, which the page shows.
        with contextlib.suppress(Exception):
            action(engine)
        # The mocks log every request, so the diagram shows what happened and not what should have.
        self.runs[0] |= {
            "requested": requested,  # an incremental sync can turn into a full crawl
            "source_requests": len(self.mock.requests) - before[0],
            "retried": self.mock.rejected - before[1],
            "glean_requests": len(self._glean.calls) - before[2],
        }
        self.loads[self.runs[0]["id"]] = {
            "documents": self._document_changes(documents, self.datasource.documents),
            "groups": _group_changes(members, _members(self.datasource)),
            # Webhooks update documents only.
            "groups_sent": "bulkindexgroups" in self._glean.calls[before[2] :],
        }
        del self.runs[RUNS_KEPT:]
        self.loads = {run["id"]: self.loads[run["id"]] for run in self.runs}

    def record(self, result: SyncResult) -> None:
        """Receives metrics from the engine."""
        run = asdict(result) | {"id": next(self._run_ids), "at": datetime.now(UTC).isoformat()}
        self.runs.insert(0, run)

    def _document_changes(self, before: Documents, after: Documents) -> list[JsonDict]:
        changes = []
        for key, doc in after.items():
            old = before.get(key)
            if doc is old:
                continue  # every upload stores a new object, so this one was not sent
            new_json, old_json = _as_sent(doc), _as_sent(old) if old else None
            action = "added" if old is None else "resent" if new_json == old_json else "updated"
            changes.append(_change(action, key, new_json, old_json))
        for key in before.keys() - after.keys():
            changes.append(_change("removed", key, None, _as_sent(before[key])))
        source, rows = self._source(), {}
        for kind, record_id, row in self.workspace.rows():
            ref = source.document_ref(kind, record_id)
            rows[(ref.object_type, ref.id)] = row
        for change in changes:
            # A copy, so it stays as it was when this load read it.
            change["source"] = copy.deepcopy(rows.get((change["type"], change["id"])))
        order = ["removed", "updated", "added", "resent"]
        return sorted(changes, key=lambda c: (order.index(c["action"]), c["title"]))

    # --- what the page shows -------------------------------------------------------------------

    def snapshot(self) -> JsonDict:
        scheduled = [r for r in self.runs if r["mode"] != "webhook"]
        return self.workspace.describe() | {
            "members": {person: self.workspace.team_of(person) for person in PEOPLE},
            "records": self._records(),
            "indexed": len(self.datasource.documents),
            "synced": self._synced(),
            "runs": self.runs,
            "scheduled": len(scheduled),
            "succeeded": sum(r["success"] for r in scheduled),
            "settings": {
                "webhooks": self.webhooks,
                "rate_limited": self.mock.rate_limit_every > 0,
                "losing_data": self.mock.truncate_lists_at is not None,
            },
            "code": code_size(self._definition.name),
        }

    def _records(self) -> list[JsonDict]:
        """Every record, and whether Glean has caught up with it."""
        indexed = self.datasource.documents
        definition = replace(self._definition, auth=NoAuth())
        mapper = connect(definition, self._secrets, self._env, client=self._client)
        records = []
        with self.mock.unmetered():  # looking is not syncing, so it must not count as requests
            for kind, record_id, row in self.workspace.rows():
                doc = mapper.map_document(Record(kind, record_id, row))
                deleted = self.workspace.is_deleted(row)
                status = _status(doc, deleted, indexed.get((doc.ref.object_type, doc.ref.id)))
                if deleted and status == "synced":
                    continue  # gone from both sides
                records.append(
                    {
                        "kind": kind,
                        "id": record_id,
                        "title": doc.title,
                        "owner": self.workspace.owner_of(row),
                        "deleted": deleted,
                        "status": status,
                    }
                )
        return records

    def visible(self, person: str) -> list[JsonDict]:
        """What Glean would return to this person, and which grant lets them see it."""
        found = []
        groups = self.workspace.describe()["groups"]
        for (object_type, doc_id), doc in self.datasource.documents.items():
            if not self._glean.can_see(self._name, object_type, doc_id, email_of(person)):
                continue
            acl = doc.permissions
            owners = {u.datasource_user_id for u in (acl.allowed_users if acl else None) or []}
            member_of = [
                g
                for g in (acl.allowed_groups if acl else None) or []
                if person in self.datasource.members.get(g, set())
            ]
            if person in owners:
                reason = self.workspace.owner_word
            elif self.workspace.admin_group in member_of:
                reason = "Administrator"
            else:
                reason = groups.get(member_of[0], member_of[0])
            found.append(
                {
                    "source": self._definition.name,
                    "title": doc.title or "",
                    "type": object_type,
                    "reason": reason,
                }
            )
        return found


class World:
    """Everything behind the page: one Glean instance and a connection for each source."""

    def __init__(self) -> None:
        self.glean = mock_glean.MockGlean()
        url, self._stop = serve(mock_glean.create_app(self.glean))
        self.connections = {
            name: Connection(workspace(), self.glean, url) for name, workspace in WORKSPACES.items()
        }

    def close(self) -> None:
        for connection in self.connections.values():
            connection.close()
        self._stop()

    def snapshot(self) -> JsonDict:
        return {
            "people": [
                {
                    "id": person,
                    "name": name,
                    "admin": person == ADMIN,
                    "sees": sorted(
                        (d for c in self.connections.values() for d in c.visible(person)),
                        key=lambda d: d["title"],
                    ),
                }
                for person, name in PEOPLE.items()
            ],
            "sources": {name: c.snapshot() for name, c in self.connections.items()},
        }


@cache
def code_size(name: str) -> JsonDict:
    """Lines of code that only this source needs, next to what every source shares."""
    home = Path(inspect.getfile(connector_kit)).parent
    single, package = home.parent / f"connectors/{name}.py", home.parent / f"connectors/{name}"
    own = [single] if single.exists() else sorted(package.glob("*.py"))
    return {"own": _count_lines(own), "shared": _count_lines(sorted(home.glob("*.py")))}


def _count_lines(files: list[Path]) -> int:
    return sum(len(f.read_text(encoding="utf-8").splitlines()) for f in files)


def _members(datasource: mock_glean.Datasource) -> Members:
    return {group: set(datasource.members.get(group, set())) for group in datasource.groups}


def _group_changes(before: Members, after: Members) -> list[JsonDict]:
    return [
        {
            "name": group,
            "members": sorted(after.get(group, set())),
            "joined": sorted(after.get(group, set()) - before.get(group, set())),
            "left": sorted(before.get(group, set()) - after.get(group, set())),
        }
        for group in sorted(before.keys() | after.keys())
    ]


def _change(
    action: str, key: tuple[str, str], new: JsonDict | None, old: JsonDict | None
) -> JsonDict:
    object_type, doc_id = key
    title = (new or old or {}).get("title", doc_id)
    return {
        "action": action, "id": doc_id, "type": object_type, "title": title,
        "glean": new, "previous": old,
    }  # fmt: skip


def _as_sent(doc: models.DocumentDefinition) -> JsonDict:
    result: JsonDict = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    return result


def _status(doc: Document, deleted: bool, indexed: Any) -> str:
    if deleted:
        return "synced" if indexed is None else "still_indexed"
    if indexed is None:
        return "not_indexed"
    acl = indexed.permissions
    same = (
        indexed.title == doc.title
        and {u.datasource_user_id for u in acl.allowed_users or []} == doc.permissions.users
        and set(acl.allowed_groups or []) == doc.permissions.groups
    )
    return "synced" if same else "outdated"
