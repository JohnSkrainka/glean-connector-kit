"""OAuth 2.0 authorization code flow with refresh tokens."""

from __future__ import annotations

import time
from collections.abc import Callable
from urllib.parse import urlencode

from connector_kit.http import HttpClient
from connector_kit.secrets import SecretStore

AUTHORIZE_URL = "https://app.hubspot.com/oauth/authorize"
# The date-versioned endpoint. HubSpot deprecates /oauth/v1/token on 2027-02-16.
TOKEN_PATH = "/oauth/2026-09/token"  # noqa: S105 - a path, not a secret
SCOPES = (
    "oauth",
    "crm.objects.companies.read",
    "crm.objects.deals.read",
    "crm.objects.owners.read",
)
REFRESH_MARGIN_SECONDS = 300


def authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(SCOPES),
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(query)}"


class HubSpotAuth:
    """Hands out a valid access token, refreshing by expiry time before it lapses."""

    def __init__(
        self,
        http: HttpClient,
        secrets: SecretStore,
        base_url: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._secrets = secrets
        self._url = base_url + TOKEN_PATH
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
                        "HubSpot is not authorized yet; run `connector auth hubspot`"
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
        # Store whatever refresh token comes back, in case HubSpot rotates it.
        values["refresh_token"] = token.get("refresh_token") or values["refresh_token"]
        self._secrets.write(values)
        self._cached = values
