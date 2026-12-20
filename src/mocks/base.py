"""What every mock source has in common: sign-in, injected trouble and a log of requests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import Response


@dataclass
class MockApi:
    failures: list[Response] = field(default_factory=list)  # responses to return first
    rate_limit_every: int = 0  # every Nth request gets a 429
    truncate_lists_at: int | None = None  # simulates a source that silently returns less
    requests: list[str] = field(default_factory=list)
    rejected: int = 0  # requests answered with an injected 429
    _unmetered: bool = False

    @contextmanager
    def unmetered(self) -> Iterator[None]:
        """Lets the caller look around without signing in, being limited or being logged."""
        self._unmetered = True
        try:
            yield
        finally:
            self._unmetered = False

    def guard(
        self,
        app: FastAPI,
        *,
        token: Callable[[], str],
        rate_limited: Callable[[], Response],
        unauthorized: Callable[[], Response],
        open_paths: str = "\0",  # prefix of paths that need no token
    ) -> None:
        @app.middleware("http")
        async def gate(request: Request, call_next: Any) -> Response:
            if not self._unmetered:
                self.requests.append(f"{request.method} {request.url.path}")
                if self.failures:
                    return self.failures.pop(0)
                if self.rate_limit_every and len(self.requests) % self.rate_limit_every == 0:
                    self.rejected += 1
                    return rate_limited()
                sent = request.headers.get("authorization")
                signed_in = bool(token()) and sent == f"Bearer {token()}"
                if not signed_in and not request.url.path.startswith(open_paths):
                    return unauthorized()
            response: Response = await call_next(request)
            return response
