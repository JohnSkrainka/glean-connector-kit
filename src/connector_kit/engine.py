"""Runs syncs. All the ordering and safety rules live here, not in the connectors."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from connector_kit.metrics import Metrics, SyncResult
from connector_kit.models import Document, DocumentRef
from connector_kit.sink import Sink
from connector_kit.source import FullCrawlRequired, Source
from connector_kit.staging import Staging
from connector_kit.state import StateStore, SyncState, run_lock

log = logging.getLogger(__name__)


class Mode(StrEnum):
    FULL = "full"
    INCREMENTAL = "incremental"


class GuardTripped(Exception):
    """The crawl looks incomplete. Uploading it would delete good documents."""


class QualityError(Exception):
    """Staged data failed a blocking check."""


@dataclass(frozen=True)
class EngineConfig:
    # Re-read a little before the watermark: sources with a search index lag behind their writes.
    overlap: timedelta = timedelta(minutes=5)
    max_drop_ratio: float = 0.10
    # Lets a tiny datasource lose a few records without a false alarm.
    min_drop_allowance: int = 5
    lock_ttl_seconds: int = 6 * 60 * 60


class SyncEngine:
    def __init__(
        self,
        source: Source,
        sink: Sink,
        state: StateStore,
        metrics: Metrics,
        config: EngineConfig | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._source = source
        self._sink = sink
        self._state = state
        self._metrics = metrics
        self._config = config or EngineConfig()
        self._now = now
        self._name = source.datasource.name

    def run(self, mode: Mode, *, allow_shrink: bool = False) -> SyncResult:
        """Run one sync. Raises LockHeld, without recording a failure, if one is in progress."""
        with run_lock(self._state, self._name, self._config.lock_ttl_seconds):
            result = SyncResult(self._name, mode)
            started = time.monotonic()
            try:
                if mode is Mode.FULL:
                    self._full(result, allow_shrink)
                else:
                    self._incremental(result)
                result.success = True
                return result
            except Exception as exc:
                result.guard_tripped = isinstance(exc, GuardTripped)
                result.error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                result.duration_seconds = time.monotonic() - started
                self._metrics.record(result)

    def refresh(self, records: Iterable[tuple[str, str]]) -> SyncResult:
        """Bring named records up to date. Webhook events are only a hint about which ones.

        Reading current state, rather than applying the event, makes duplicate and out-of-order
        deliveries harmless.
        """
        result = SyncResult(self._name, "webhook")
        started = time.monotonic()
        try:
            changed: list[Document] = []
            gone: list[DocumentRef] = []
            for object_type, record_id in dict.fromkeys(records):
                record = self._source.get(object_type, record_id)
                if record is None:
                    gone.append(self._source.document_ref(object_type, record_id))
                else:
                    changed.append(self._source.map_document(record))
            result.indexed = self._sink.upsert(changed)
            result.deleted = self._sink.delete(gone)
            result.success = True
            return result
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            result.duration_seconds = time.monotonic() - started
            self._metrics.record(result)

    def _full(self, result: SyncResult, allow_shrink: bool) -> None:
        # Taken before reading, so changes made during the crawl are picked up by the next run.
        watermark = self._now()
        previous = self._state.load(self._name)
        with Staging() as staging:
            self._stage_identities(staging)
            for record in self._source.list_all():
                staging.add(self._source.map_document(record))
            count = staging.count()
            self._enforce_quality(staging)
            if not allow_shrink:
                self._guard("the last full crawl", previous.last_full_count, count)
                self._guard("the source's own total", self._source.expected_count(), count)
                if count == 0:
                    raise GuardTripped("the crawl returned no documents")
            # Nothing has been sent to Glean before this line.
            self._sink.push_identities(self._source.list_identities())
            result.indexed = self._sink.replace_all(staging.documents())
        self._state.save(
            self._name,
            SyncState(watermark, count, self._source.permission_fingerprint()),
        )

    def _incremental(self, result: SyncResult) -> None:
        state = self._state.load(self._name)
        reason = None
        if state.watermark is None:
            reason = "there is no previous sync"
        elif state.permission_fingerprint != self._source.permission_fingerprint():
            reason = "source permissions changed"
        if reason or state.watermark is None:
            self._escalate(result, reason or "")
            return

        watermark = self._now()
        since = state.watermark - self._config.overlap
        with Staging() as staging:
            self._stage_identities(staging)
            try:
                for record in self._source.list_changed(since):
                    staging.add(self._source.map_document(record))
                deleted = list(dict.fromkeys(self._source.list_deleted(since)))
            except FullCrawlRequired as exc:
                self._escalate(result, str(exc))
                return
            self._enforce_quality(staging)
            self._sink.push_identities(self._source.list_identities())
            result.indexed = self._sink.upsert(staging.documents())
        # Deletes go last: a lagging search index can still return a record that is now gone.
        result.deleted = self._sink.delete(deleted)
        self._state.save(self._name, replace(state, watermark=watermark))

    def _escalate(self, result: SyncResult, reason: str) -> None:
        log.info("running a full crawl instead: %s", reason)
        result.mode = Mode.FULL
        self._full(result, allow_shrink=False)

    def _stage_identities(self, staging: Staging) -> None:
        identities = self._source.list_identities()
        if not identities.users:
            raise GuardTripped("the source returned no users; uploading that would revoke everyone")
        staging.add_identities(identities)

    def _enforce_quality(self, staging: Staging) -> None:
        failed = []
        for check in staging.check():
            if check.count:
                detail = f"{check.name}: {check.count} (e.g. {', '.join(check.examples)})"
                log.warning("data quality: %s", detail)
                if check.blocking:
                    failed.append(detail)
        if failed:
            raise QualityError("; ".join(failed))

    def _guard(self, label: str, baseline: int | None, count: int) -> None:
        if baseline is None:
            return
        allowed = max(baseline * self._config.max_drop_ratio, self._config.min_drop_allowance)
        if baseline - count > allowed:
            raise GuardTripped(
                f"crawled {count} documents but {label} was {baseline}; "
                f"at most {allowed:.0f} may be missing. Nothing was uploaded."
            )
