"""How to read lists from a REST API. Most sources need only `Listing` and one kind of paging."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx

from connector_kit.http import HttpClient, Throttle
from connector_kit.rows import Getter, Row, pick

type Params = Mapping[str, str | list[str]]


@dataclass(frozen=True)
class RateLimit:
    """A limit shared by every request that names it, kept by spacing those requests out."""

    name: str
    per_second: float


class Api:
    """A signed-in connection to one source. Everything a definition reads goes through here."""

    def __init__(
        self,
        http: HttpClient,
        base_url: str,
        settings: Mapping[str, str],
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._http = http
        self._base = base_url
        self._sleep = sleep
        self._throttles: dict[RateLimit, Throttle] = {}

    def request(
        self, method: str, url: str, *, limit: RateLimit | None = None, **kwargs: Any
    ) -> httpx.Response:
        """`url` is a path, or a full address that the source itself returned for its next page."""
        if not url.startswith("/"):
            # The request carries credentials, so never follow a link to somewhere else.
            if _origin(url) != _origin(self._base):
                raise ValueError(f"the source returned a link to another site: {url}")
        else:
            url = self._base + url
        throttle = None
        if limit:
            throttle = self._throttles.setdefault(
                limit, Throttle(limit.per_second, sleep=self._sleep)
            )
        return self._http.request(method, url, throttle=throttle, **kwargs)

    def get(self, path: str, params: Params | None = None) -> Any:
        return self.request("GET", path, params=params).json()


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = httpx.URL(url)
    return parsed.scheme, parsed.host, parsed.port


class Paging(Protocol):
    def rows(self, api: Api, path: str, params: Params) -> Iterator[Row]: ...


@dataclass(frozen=True)
class CursorInBody:
    """The response holds a cursor to send back as a parameter. No cursor means the last page."""

    results: str
    cursor: str
    param: str

    def rows(self, api: Api, path: str, params: Params) -> Iterator[Row]:
        page = params
        while True:
            body = api.get(path, page)
            yield from _results(body, self.results)
            cursor = pick(body, self.cursor)
            if not cursor:
                return
            page = {**params, self.param: str(cursor)}


@dataclass(frozen=True)
class LinkHeader:
    """The response is a plain list, and a Link header holds the next page's address."""

    def rows(self, api: Api, path: str, params: Params) -> Iterator[Row]:
        response = api.request("GET", path, params=params)
        while True:
            yield from _results({"list": response.json()}, "list")
            url = response.links.get("next", {}).get("url")
            if not url:
                return
            response = api.request("GET", url)


@dataclass(frozen=True)
class NextUrl:
    """The response holds the next page's address, and says separately whether there is more."""

    results: str
    url: str
    more: Getter

    def rows(self, api: Api, path: str, params: Params) -> Iterator[Row]:
        body = api.get(path, params)
        while True:
            yield from _results(body, self.results)
            if not pick(body, self.more):
                return
            url = pick(body, self.url)
            if not url:
                raise ValueError(f"{path} says there is more but gives no next page")
            body = api.get(url)


def _results(body: Row, path: str) -> list[Row]:
    rows = pick(body, path)
    if not isinstance(rows, list):
        # Treating this as an empty page would look like mass deletion.
        raise ValueError(f"expected a list at {path!r} in the source's response")
    return rows


class Feed(Protocol):
    """A list of rows. Implement this when a source needs more than a `Listing`."""

    def read(self, api: Api, since: datetime | None) -> Iterator[Row]:
        """Every row, or those changed at or after `since`. Raise rather than stop early."""


@dataclass(frozen=True)
class Listing:
    path: str
    paging: Paging
    params: Params = field(default_factory=dict)
    # Extra parameters that limit the list to recent changes. Without this, it reads everything.
    since: Callable[[datetime], Params] | None = None
    # Which rows to keep, for anything the source cannot filter itself.
    where: Callable[[Row, datetime | None], bool] = lambda row, since: True
    # (field, setting): read the list once per item of a comma separated setting. The item fills
    # `{field}` in the path, and is added to each row.
    each: tuple[str, str] | None = None

    def read(self, api: Api, since: datetime | None) -> Iterator[Row]:
        recent = self.since(since) if self.since and since else {}
        params = {**self.params, **recent}
        for extra in self._items(api.settings):
            for row in self.paging.rows(api, self.path.format_map(extra), params):
                if self.where(row, since):
                    yield {**row, **extra}

    def _items(self, settings: Mapping[str, str]) -> list[dict[str, str]]:
        if self.each is None:
            return [{}]
        name, setting = self.each
        return [{name: item} for item in split(settings[setting])]


def split(value: str) -> list[str]:
    """The items of a comma separated setting."""
    return [part.strip() for part in value.split(",") if part.strip()]
