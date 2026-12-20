"""Every source the kit can sync. Adding one means writing a definition and listing it here."""

from __future__ import annotations

from connector_kit.definition import SourceDefinition
from connectors.github import GITHUB
from connectors.hubspot.source import HUBSPOT
from connectors.zendesk import ZENDESK

CONNECTORS: dict[str, SourceDefinition] = {
    definition.name: definition for definition in (HUBSPOT, ZENDESK, GITHUB)
}
