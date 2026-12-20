"""HubSpot's search endpoint: the only way to ask what changed, with limits of its own."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from connector_kit.feeds import Api, RateLimit
from connector_kit.rows import Row
from connector_kit.source import FullCrawlRequired

API_VERSION = "2026-09"
PAGE_SIZE = 200
RESULT_CAP = 10_000
# HubSpot allows 5 per second per account, shared with other apps.
SEARCH_LIMIT = RateLimit("search", per_second=4)


def search(api: Api, object_type: str, query: dict[str, Any]) -> dict[str, Any]:
    path = f"/crm/objects/{API_VERSION}/{object_type}/search"
    body: dict[str, Any] = api.request("POST", path, json=query, limit=SEARCH_LIMIT).json()
    return body


def count(api: Api, object_type: str) -> int:
    return int(search(api, object_type, {"filterGroups": [], "limit": 1})["total"])


@dataclass(frozen=True)
class ModifiedSearch:
    """Everything modified since a time, oldest first.

    Search refuses to page past 10,000 results. When a query reaches that cap, start a new one
    from the last modified time seen. Overlapping rows are skipped by ID.
    """

    object_type: str
    properties: tuple[str, ...]
    cap: int = RESULT_CAP

    def read(self, api: Api, since: datetime | None) -> Iterator[Row]:
        if since is None:
            raise ValueError("search needs a start time; use the list endpoint for full crawls")
        start = int(since.timestamp() * 1000)
        seen_at_start: set[str] = set()
        while True:
            after: str | None = None
            fetched = 0
            last = start
            ids_at_last: set[str] = set(seen_at_start)
            while True:
                body = search(api, self.object_type, self._query(start, after, fetched))
                for row in body["results"]:
                    fetched += 1
                    modified = _epoch_ms(row["properties"]["hs_lastmodifieddate"])
                    if modified != last:
                        last, ids_at_last = modified, set()
                    ids_at_last.add(row["id"])
                    if row["id"] not in seen_at_start:
                        yield row
                after = body.get("paging", {}).get("next", {}).get("after")
                if not after:
                    return
                if fetched >= self.cap:
                    break
            if last == start:
                # A bulk import can stamp more than 10,000 records with one time.
                raise FullCrawlRequired(
                    f"over {self.cap} {self.object_type} share one modified time, "
                    "which HubSpot search cannot page through"
                )
            start, seen_at_start = last, ids_at_last

    def _query(self, start: int, after: str | None, fetched: int) -> dict[str, Any]:
        modified = "hs_lastmodifieddate"
        recent = {"propertyName": modified, "operator": "GTE", "value": str(start)}
        query: dict[str, Any] = {
            "filterGroups": [{"filters": [recent]}],
            "sorts": [{"propertyName": modified, "direction": "ASCENDING"}],
            "properties": list(self.properties),
            "limit": min(PAGE_SIZE, self.cap - fetched),
        }
        return query | ({"after": after} if after else {})


def _epoch_ms(value: str) -> int:
    return round(datetime.fromisoformat(value).timestamp() * 1000)
