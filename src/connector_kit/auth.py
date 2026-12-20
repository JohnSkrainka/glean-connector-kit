"""Ways to sign in to a source. A definition picks one; the kit applies it to every request."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

from connector_kit.http import HttpClient
from connector_kit.secrets import SecretStore

type Headers = Callable[[], Mapping[str, str]]

REFRESH_MARGIN_SECONDS = 300


class Auth(Protocol):
    def headers(self, http: HttpClient, secrets: SecretStore, base_url: str) -> Headers:
        """A function called before each attempt, so long crawls pick up refreshed tokens."""


@dataclass(frozen=True)
class NoAuth:
    def headers(self, http: HttpClient, secrets: SecretStore, base_url: str) -> Headers:
        return dict


@dataclass(frozen=True)
class BearerToken:
    """A long-lived token from the secret store."""

    secret: str = "token"  # noqa: S105 - the name of a secret, not its value
    optional: bool = False  # for sources that also answer without signing in

    def headers(self, http: HttpClient, secrets: SecretStore, base_url: str) -> Headers:
        token = secrets.read().get(self.secret)
        if not token and not self.optional:
            raise RuntimeError(f"no {self.secret!r} in this connector's secrets")
        values = {"Authorization": f"Bearer {token}"} if token else {}
        return lambda: values


@dataclass(frozen=True)
class OAuth2:
    """Authorization code flow with refresh tokens. `connector auth <name>` starts it."""

    authorize_url: str
    token_path: str
    scopes: tuple[str, ...]

    def consent_url(self, client_id: str, redirect_uri: str, state: str) -> str:
        query = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
        }
        return f"{self.authorize_url}?{urlencode(query)}"

    def tokens(self, http: HttpClient, secrets: SecretStore, base_url: str) -> OAuthTokens:
        return OAuthTokens(http, secrets, base_url + self.token_path)

    def headers(self, http: HttpClient, secrets: SecretStore, base_url: str) -> Headers:
        tokens = self.tokens(http, secrets, base_url)
        return lambda: {"Authorization": f"Bearer {tokens.access_token()}"}


class OAuthTokens:
    """Hands out a valid access token, refreshing by expiry time before it lapses."""

    def __init__(
        self,
        http: HttpClient,
        secrets: SecretStore,
        url: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._secrets = secrets
        self._url = url
        self._clock = clock
        self._cached: dict[str, str] | None = None

    def exchange_code(self, code: str, redirect_uri: str) -> None:
        self._grant(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        )

    def access_token(self) -> str:
        if self._cached is None or self._stale(self._cached):
            # Re-read first: another process may already have refreshed.
            self._cached = self._secrets.read()
            if self._stale(self._cached):
                refresh_token = self._cached.get("refresh_token")
                if not refresh_token:
                    raise RuntimeError(
                        "this connector is not authorized yet; run `connector auth <name>`"
                    )
                self._grant({"grant_type": "refresh_token", "refresh_token": refresh_token})
        return self._cached["access_token"]

    def _stale(self, values: dict[str, str]) -> bool:
        expires_at = float(values.get("expires_at", "0"))
        return self._clock() > expires_at - REFRESH_MARGIN_SECONDS

    def _grant(self, params: dict[str, str]) -> None:
        values = self._secrets.read()
        client = {"client_id": values["client_id"], "client_secret": values["client_secret"]}
        # Credentials go in the body, never the URL, so they stay out of access logs.
        token = self._http.request("POST", self._url, data=params | client).json()
        values["access_token"] = token["access_token"]
        values["expires_at"] = str(self._clock() + float(token["expires_in"]))
        # Store whatever refresh token comes back, in case the source rotates it.
        values["refresh_token"] = token.get("refresh_token") or values["refresh_token"]
        self._secrets.write(values)
        self._cached = values
