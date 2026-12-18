"""Sync state: high-water mark, last good count, permission fingerprint and a run lock."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table


class LockHeld(Exception):
    """Another sync for this connector is running."""


@dataclass(frozen=True)
class SyncState:
    watermark: datetime | None = None
    last_full_count: int | None = None
    permission_fingerprint: str = ""


class StateStore(Protocol):
    def load(self, connector: str) -> SyncState: ...
    def save(self, connector: str, state: SyncState) -> None: ...
    def acquire(self, connector: str, owner: str, ttl_seconds: int) -> bool: ...
    def release(self, connector: str, owner: str) -> None: ...


@contextmanager
def run_lock(store: StateStore, connector: str, ttl_seconds: int) -> Iterator[None]:
    owner = uuid.uuid4().hex
    if not store.acquire(connector, owner, ttl_seconds):
        raise LockHeld(f"a sync for {connector!r} is already running")
    try:
        yield
    finally:
        store.release(connector, owner)


class MemoryStateStore:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._states: dict[str, SyncState] = {}
        self._locks: dict[str, tuple[str, float]] = {}
        self._clock = clock

    def load(self, connector: str) -> SyncState:
        return self._states.get(connector, SyncState())

    def save(self, connector: str, state: SyncState) -> None:
        self._states[connector] = state

    def acquire(self, connector: str, owner: str, ttl_seconds: int) -> bool:
        held = self._locks.get(connector)
        if held and held[1] > self._clock():
            return False
        self._locks[connector] = (owner, self._clock() + ttl_seconds)
        return True

    def release(self, connector: str, owner: str) -> None:
        if self._locks.get(connector, ("", 0.0))[0] == owner:
            del self._locks[connector]


class FileStateStore(MemoryStateStore):
    """Local development only: state survives between commands, the lock does not."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path

    def load(self, connector: str) -> SyncState:
        if not self._path.exists():
            return SyncState()
        item = json.loads(self._path.read_text()).get(connector, {})
        if item.get("watermark"):
            item["watermark"] = datetime.fromisoformat(item["watermark"])
        return SyncState(**item)

    def save(self, connector: str, state: SyncState) -> None:
        everything = json.loads(self._path.read_text()) if self._path.exists() else {}
        everything[connector] = {
            "watermark": state.watermark.isoformat() if state.watermark else None,
            "last_full_count": state.last_full_count,
            "permission_fingerprint": state.permission_fingerprint,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(everything, indent=2))


class DynamoStateStore:
    """One table, partition key `pk`. State and lock are separate items."""

    def __init__(self, table: Table, clock: Callable[[], float] = time.time) -> None:
        self._table = table
        self._clock = clock

    def load(self, connector: str) -> SyncState:
        item = self._table.get_item(Key={"pk": f"state#{connector}"}, ConsistentRead=True).get(
            "Item"
        )
        if not item:
            return SyncState()
        watermark = item.get("watermark")
        count = item.get("last_full_count")
        return SyncState(
            watermark=datetime.fromisoformat(str(watermark)) if watermark else None,
            last_full_count=int(str(count)) if count is not None else None,
            permission_fingerprint=str(item.get("permission_fingerprint", "")),
        )

    def save(self, connector: str, state: SyncState) -> None:
        self._table.put_item(
            Item={
                "pk": f"state#{connector}",
                "watermark": state.watermark.isoformat() if state.watermark else None,
                "last_full_count": state.last_full_count,
                "permission_fingerprint": state.permission_fingerprint,
            }
        )

    def acquire(self, connector: str, owner: str, ttl_seconds: int) -> bool:
        now = int(self._clock())
        try:
            self._table.put_item(
                Item={"pk": f"lock#{connector}", "owner": owner, "expires_at": now + ttl_seconds},
                # An expired lock can be taken, so a killed task does not block syncs forever.
                ConditionExpression="attribute_not_exists(pk) OR expires_at < :now",
                ExpressionAttributeValues={":now": now},
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def release(self, connector: str, owner: str) -> None:
        try:
            self._table.delete_item(
                Key={"pk": f"lock#{connector}"},
                ConditionExpression="#o = :owner",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":owner": owner},
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return  # The lock expired and another run now holds it.
