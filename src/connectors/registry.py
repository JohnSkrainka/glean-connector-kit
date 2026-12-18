"""Adding a connector means implementing Source and adding one line here."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from connector_kit.secrets import SecretStore
from connector_kit.source import Source
from connectors.github.source import build as build_github
from connectors.hubspot.source import build as build_hubspot

Builder = Callable[[SecretStore, Mapping[str, str]], Source]

CONNECTORS: dict[str, Builder] = {
    "hubspot": build_hubspot,
    "github": build_github,
}
