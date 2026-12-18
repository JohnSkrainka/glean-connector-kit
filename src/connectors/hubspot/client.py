"""Typed-enough wrapper over the HubSpot CRM endpoints this connector uses."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx

from connector_kit.http import ApiError, HttpClient, Throttle
from connector_kit.source import FullCrawlRequired

API_VERSION = "2026-09"
LIST_LIMIT = 100
SEARCH_LIMIT = 200
SEARCH_RESULT_CAP = 10_000
SEARCH_PER_SECOND = 4  # HubSpot allows 5 per second per account, shared with other apps


def daily_limit_reached(response: httpx.Response) -> bool:
    try:
        return bool(response.json().get("policyName") == "DAILY")
    except ValueError:
        return False


class HubSpotClient:
    def __init__(
        self,
        http: HttpClient,
        base_url: str,
        search_throttle: Throttle | None = None,
        search_result_cap: int = SEARCH_RESULT_CAP,
    ) -> None:
        self._http = http
        self._base = base_url
        self._throttle = search_throttle or Throttle(SEARCH_PER_SECOND)
        self._cap = search_result_cap

    def list_objects(
        self, object_type: str, properties: tuple[str, ...], *, archived: bool = False
    ) -> Iterator[dict[str, Any]]:
        return self._paged(
            f"/crm/objects/{API_VERSION}/{object_type}",
            {"properties": ",".join(properties), "archived": str(archived).lower()},
        )

    def list_owners(self, *, archived: bool = False) -> Iterator[dict[str, Any]]:
        return self._paged(f"/crm/owners/{API_VERSION}", {"archived": str(archived).lower()})

    def get_object(
        self, object_type: str, object_id: str, properties: tuple[str, ...]
    ) -> dict[str, Any] | None:
        url = f"{self._base}/crm/objects/{API_VERSION}/{object_type}/{object_id}"
        try:
            response = self._http.request("GET", url, params={"properties": ",".join(properties)})
        except ApiError as exc:
            if exc.status == 404:
                return None
            raise
        result: dict[str, Any] = response.json()
        return None if result.get("archived") else result

    def count(self, object_type: str) -> int:
        body = self._search(object_type, {"filterGroups": [], "limit": 1})
        return int(body["total"])

    def search_modified(
        self, object_type: str, since: datetime, properties: tuple[str, ...]
    ) -> Iterator[dict[str, Any]]:
        """Everything modified since a time, oldest first.

        Search refuses to page past 10,000 results. When a query reaches that cap, start a new
        one from the last modified time seen. Overlapping rows are skipped by ID.
        """
        start = int(since.timestamp() * 1000)
        seen_at_start: set[str] = set()
        while True:
            after: str | None = None
            fetched = 0
            last = start
            ids_at_last: set[str] = set(seen_at_start)
            while True:
                query: dict[str, Any] = {
                    "filterGroups": [
                        {
                            "filters": [
                                {
                                    "propertyName": "hs_lastmodifieddate",
                                    "operator": "GTE",
                                    "value": str(start),
                                }
                            ]
                        }
                    ],
                    "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
                    "properties": list(properties),
                    "limit": min(SEARCH_LIMIT, self._cap - fetched),
                }
                if after:
                    query["after"] = after
                body = self._search(object_type, query)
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
                if fetched >= self._cap:
                    break
            if last == start:
                # A bulk import can stamp more than 10,000 records with one time.
                raise FullCrawlRequired(
                    f"over {self._cap} {object_type} share one modified time, "
                    "which HubSpot search cannot page through"
                )
            start, seen_at_start = last, ids_at_last

    def _search(self, object_type: str, query: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base}/crm/objects/{API_VERSION}/{object_type}/search"
        body: dict[str, Any] = self._http.request(
            "POST", url, json=query, throttle=self._throttle
        ).json()
        return body

    def _paged(self, path: str, params: dict[str, str]) -> Iterator[dict[str, Any]]:
        after: str | None = None
        while True:
            page = params | {"limit": str(LIST_LIMIT)} | ({"after": after} if after else {})
            body = self._http.request("GET", self._base + path, params=page).json()
            yield from body["results"]
            after = body.get("paging", {}).get("next", {}).get("after")
            if not after:
                return


def _epoch_ms(value: str) -> int:
    return round(datetime.fromisoformat(value).timestamp() * 1000)
