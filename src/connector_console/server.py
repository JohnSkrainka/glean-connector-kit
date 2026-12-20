"""Serves the console on this computer only: `uv run connector-console`."""

import argparse
import threading
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from connector_console.workspaces import PEOPLE
from connector_console.world import TRUNCATE_AT, Connection, World
from connector_kit.engine import Mode

Title = Annotated[str, Field(min_length=1, max_length=120)]


class NewRecord(BaseModel):
    kind: str
    title: Title
    owner: str = ""


class RecordChange(BaseModel):
    title: Title | None = None
    owner: str | None = None


class Settings(BaseModel):
    webhooks: bool | None = None
    rate_limited: bool | None = None
    losing_data: bool | None = None


class SyncRequest(BaseModel):
    mode: Mode
    allow_shrink: bool = False


class Console:
    """Holds the current world. One request at a time, so a sync sees consistent data."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.world = World()

    def reset(self) -> None:
        self.world.close()
        self.world = World()


def create_app(console: Console) -> FastAPI:
    app = FastAPI(title="Connector console")
    # Stops other websites from reaching this page by pointing their domain at 127.0.0.1.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    page = Path(__file__).with_name("index.html")

    @app.get("/")
    def index() -> HTMLResponse:
        return HTMLResponse(page.read_text(encoding="utf-8"))

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        with console.lock:
            return console.world.snapshot()

    @app.post("/api/reset")
    def reset() -> dict[str, Any]:
        with console.lock:
            console.reset()
            return console.world.snapshot()

    app.include_router(_source_routes(console))
    return app


def _source_routes(console: Console) -> APIRouter:
    """The same routes for every source. Each change returns the whole page's state."""
    routes = APIRouter(prefix="/api/sources/{source}")

    def locked(source: str) -> Iterator[Connection]:
        with console.lock:
            if source not in console.world.connections:
                raise HTTPException(404, "unknown source")
            yield console.world.connections[source]

    # The lock is held until the route has returned its snapshot.
    Source = Annotated[Connection, Depends(locked, scope="function")]

    def check_owner(owner: str | None) -> None:
        if owner and owner not in PEOPLE:
            raise HTTPException(422, "unknown owner")

    def check_record(connection: Connection, kind: str, record_id: str) -> None:
        if not connection.exists(kind, record_id):
            raise HTTPException(404, "that record no longer exists")

    @routes.get("/runs/{run_id}/data")
    def run_data(connection: Source, run_id: int) -> dict[str, Any]:
        if run_id not in connection.loads:
            raise HTTPException(404, "that run is no longer kept")
        return connection.loads[run_id]

    @routes.post("/records")
    def create(connection: Source, record: NewRecord) -> dict[str, Any]:
        check_owner(record.owner)
        if record.kind not in {t.name for t in connection.workspace.definition.objects}:
            raise HTTPException(422, "unknown kind of record")
        connection.create(record.kind, record.title, record.owner)
        return console.world.snapshot()

    @routes.post("/sample-edit")
    def sample_edit(connection: Source) -> dict[str, Any]:
        if not connection.sample_edit():
            raise HTTPException(409, "There is nothing left to edit. Add a record first.")
        return console.world.snapshot()

    @routes.patch("/records/{kind}/{record_id}")
    def update(
        connection: Source, kind: str, record_id: str, change: RecordChange
    ) -> dict[str, Any]:
        check_owner(change.owner)
        check_record(connection, kind, record_id)
        connection.update(kind, record_id, change.title, change.owner)
        return console.world.snapshot()

    @routes.delete("/records/{kind}/{record_id}")
    def delete(connection: Source, kind: str, record_id: str) -> dict[str, Any]:
        check_record(connection, kind, record_id)
        connection.delete(kind, record_id)
        return console.world.snapshot()

    @routes.put("/people/{person}/team")
    def set_team(
        connection: Source, person: str, team: Annotated[str, Body(embed=True)]
    ) -> dict[str, Any]:
        if person not in PEOPLE or (team and team not in connection.workspace.teams):
            raise HTTPException(422, "unknown person or team")
        connection.workspace.set_team(person, team)
        return console.world.snapshot()

    @routes.patch("/settings")
    def settings(connection: Source, change: Settings) -> dict[str, Any]:
        if change.webhooks is not None:
            connection.webhooks = change.webhooks
        if change.rate_limited is not None:
            connection.mock.rate_limit_every = 3 if change.rate_limited else 0
        if change.losing_data is not None:
            connection.mock.truncate_lists_at = TRUNCATE_AT if change.losing_data else None
        return console.world.snapshot()

    @routes.post("/sync")
    def sync(connection: Source, request: SyncRequest) -> dict[str, Any]:
        connection.sync(request.mode, request.allow_shrink)
        return console.world.snapshot()

    return routes


def main() -> None:
    parser = argparse.ArgumentParser(prog="connector-console", description=__doc__)
    parser.add_argument("--port", type=int, default=8500)
    parser.add_argument("--no-open", action="store_true", help="do not open a browser")
    args = parser.parse_args()

    app = create_app(Console())
    url = f"http://localhost:{args.port}"
    print(f"Connector console: {url}  (press Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
