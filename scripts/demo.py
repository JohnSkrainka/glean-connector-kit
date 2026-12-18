"""Runs the real CLI against mock HubSpot and Glean servers: `uv run python scripts/demo.py`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI

from connector_app import cli
from connector_app.runtime import secret_store
from connector_kit.http import HttpClient
from connectors.hubspot.auth import HubSpotAuth
from mocks import glean as mock_glean
from mocks import hubspot as mock_hubspot


def serve(app: FastAPI) -> str:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    threading.Thread(target=server.run, args=([listener],), daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    return f"http://127.0.0.1:{listener.getsockname()[1]}"


def step(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


def sync(*args: str) -> None:
    """Run `connector sync hubspot ...` and summarise the metric line it emits."""
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = cli.main(["sync", "hubspot", *args])
    m = json.loads(output.getvalue().splitlines()[-1])
    print(f"  $ connector sync hubspot {' '.join(args)}")
    print(
        f"  exit {code} | mode={m['Mode']} indexed={m['DocumentsIndexed']} "
        f"deleted={m['DocumentsDeleted']} guard_tripped={m['GuardTripped']}"
    )
    if m["Error"]:
        print(f"  {m['Error']}")


def main() -> None:
    hub, glean = mock_hubspot.MockHubSpot(), mock_glean.MockGlean()
    hub_url = serve(mock_hubspot.create_app(hub))
    os.environ |= {
        "HUBSPOT_BASE_URL": hub_url,
        "HUBSPOT_PORTAL_ID": "555",
        "HUBSPOT_ADMIN_EMAILS": "root@example.com",
        "GLEAN_SERVER_URL": serve(mock_glean.create_app(glean)),
        "GLEAN_INDEXING_API_TOKEN": mock_glean.TOKEN,
    }

    def show(*names: str) -> None:
        for name in names:
            titles = glean.visible_to("hubspotcrm", f"{name}@example.com")
            sample = ", ".join(titles[:4]) + (", ..." if len(titles) > 4 else "")
            print(f"  {name:5} sees {len(titles):3}: {sample}")

    hub.add_owner("1", "ana@example.com", ("10", True))
    hub.add_owner("2", "ben@example.com", ("20", True))
    hub.add_owner("9", "root@example.com")
    last_week = datetime.now(UTC) - timedelta(days=7)
    acme = hub.create("companies", last_week, name="Acme", hubspot_owner_id="1")
    birch = hub.create("companies", last_week, name="Birch", hubspot_owner_id="2")
    for n in range(250):
        hub.create("deals", last_week, dealname=f"Deal {n:03}", hubspot_owner_id="1")

    step("1. Authorize HubSpot (OAuth code exchange) and register the Glean datasource")
    store = secret_store("hubspot")
    store.write({"client_id": mock_hubspot.CLIENT_ID, "client_secret": mock_hubspot.CLIENT_SECRET})
    auth = HubSpotAuth(HttpClient(httpx.Client()), store, hub_url)
    auth.exchange_code("mock-code", cli.REDIRECT_URI)
    print("  ", end="")
    cli.main(["register", "hubspot"])

    step("2. Full crawl, with HubSpot rate limiting every 4th request")
    hub.rate_limit_every = 4
    sync("--mode", "full")
    hub.rate_limit_every = 0
    show("ana", "ben", "root")

    step("3. Reassign Acme from Ana to Ben, delete Birch, then sync incrementally")
    hub.update("companies", acme, hubspot_owner_id="2")
    hub.archive("companies", birch)
    sync("--mode", "incremental")
    show("ana", "ben")

    step("4. HubSpot silently returns 20 deals instead of 250: the guard refuses to upload")
    hub.truncate_lists_at = 20
    sync("--mode", "full")
    hub.truncate_lists_at = None
    show("root")

    step("5. Ana moves to Ben's team. No record changed, but access did, so a full crawl runs")
    hub.add_owner("1", "ana@example.com", ("20", True))
    sync("--mode", "incremental")
    show("ana", "ben")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as workdir:
        home = Path.cwd()
        os.chdir(workdir)  # keeps the demo's tokens and state out of the repository
        try:
            main()
        finally:
            os.chdir(home)
