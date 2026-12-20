from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from connector_kit.engine import EngineConfig, SyncEngine
from connector_kit.http import Throttle
from connector_kit.metrics import SyncResult
from connector_kit.rest import RestSource, connect
from connector_kit.secrets import MemorySecretStore
from connector_kit.sink import GleanSink
from connector_kit.state import MemoryStateStore
from connectors.hubspot.source import HUBSPOT
from mocks import glean as mock_glean
from mocks import hubspot as mock_hubspot

DATASOURCE = "hubspotcrm"


@dataclass
class RecordedMetrics:
    results: list[SyncResult] = field(default_factory=list)

    def record(self, result: SyncResult) -> None:
        self.results.append(result)


class World:
    """A HubSpot portal, a Glean instance, and a connector between them."""

    def __init__(self) -> None:
        self.hub = mock_hubspot.MockHubSpot()
        self.glean = mock_glean.MockGlean()
        self.state = MemoryStateStore()
        self.metrics = RecordedMetrics()
        self.sleeps: list[float] = []
        self.definition = HUBSPOT
        self.secrets = MemorySecretStore(
            {
                "client_id": mock_hubspot.CLIENT_ID,
                "client_secret": mock_hubspot.CLIENT_SECRET,
                "refresh_token": self.hub.refresh_token,
            }
        )
        self._hub_http = TestClient(mock_hubspot.create_app(self.hub), base_url="https://hub.test")
        self._glean_http = TestClient(mock_glean.create_app(self.glean))

        self.hub.add_owner("1", "ana@example.com", ("10", True))
        self.hub.add_owner("2", "ben@example.com", ("20", True))
        self.hub.add_owner("3", "cam@example.com", ("10", True))
        self.hub.add_owner("9", "root@example.com")
        self.acme = self.hub.create("companies", name="Acme", hubspot_owner_id="1")
        self.birch = self.hub.create("companies", name="Birch", hubspot_owner_id="2")
        self.deal = self.hub.create("deals", dealname="Acme renewal", hubspot_owner_id="1")
        self.orphan = self.hub.create("deals", dealname="Unassigned")

        self.sink = GleanSink(
            "https://glean.test",
            mock_glean.TOKEN,
            DATASOURCE,
            client=self._glean_http,
            page_size=2,
            index_throttle=Throttle(1000),
        )
        self.sink.register(self.source().datasource)

    def source(self) -> RestSource:
        env = {
            "HUBSPOT_BASE_URL": "https://hub.test",
            "HUBSPOT_PORTAL_ID": "555",
            "HUBSPOT_ADMIN_EMAILS": "root@example.com",
        }
        return connect(
            self.definition, self.secrets, env, client=self._hub_http, sleep=self.sleeps.append
        )

    def engine(self, config: EngineConfig | None = None) -> SyncEngine:
        # A new source each time, as in production, so cached owners never go stale.
        return SyncEngine(self.source(), self.sink, self.state, self.metrics, config)

    @property
    def titles(self) -> list[str]:
        return sorted(d.title or "" for d in self.glean.datasources[DATASOURCE].documents.values())

    def visible_to(self, name: str) -> list[str]:
        return self.glean.visible_to(DATASOURCE, f"{name}@example.com")


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC)
