"""Command line entry point, used locally and by the scheduled ECS tasks."""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import signal
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import FrameType
from urllib.parse import parse_qs, urlparse

import httpx

from connector_app.runtime import build_engine, build_sink, build_source, secret_store
from connector_kit.auth import OAuth2
from connector_kit.engine import Mode
from connector_kit.http import HttpClient
from connector_kit.rest import base_url_of
from connector_kit.state import LockHeld
from connectors.registry import CONNECTORS

REDIRECT_URI = "http://localhost:8400/callback"
OAUTH = {name: d.auth for name, d in CONNECTORS.items() if isinstance(d.auth, OAuth2)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="connector")
    commands = parser.add_subparsers(dest="command", required=True)

    sync = commands.add_parser("sync", help="run a sync")
    sync.add_argument("connector", choices=CONNECTORS)
    sync.add_argument("--mode", type=Mode, choices=list(Mode), default=Mode.INCREMENTAL)
    sync.add_argument(
        "--allow-shrink",
        action="store_true",
        help="full mode only: skip the deletion guard after confirming a large drop is real",
    )
    check = commands.add_parser("check", help="read-only preflight of source access")
    check.add_argument("connector", choices=CONNECTORS)
    register = commands.add_parser("register", help="create or update the Glean datasource")
    register.add_argument("connector", choices=CONNECTORS)
    auth = commands.add_parser("auth", help="authorize in a browser and store the tokens")
    auth.add_argument("connector", choices=OAUTH)
    old_name = commands.add_parser("auth-hubspot", help="the same as `auth hubspot`")
    old_name.set_defaults(connector="hubspot")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # ECS stops tasks with SIGTERM. Exiting normally releases the run lock.
    signal.signal(signal.SIGTERM, _terminate)

    if args.command == "sync":
        if args.allow_shrink and args.mode is not Mode.FULL:
            parser.error("--allow-shrink only applies to --mode full")
        return _sync(args.connector, args.mode, args.allow_shrink)
    if args.command == "check":
        return _check(args.connector)
    if args.command == "register":
        source = build_source(args.connector)
        build_sink(source).register(source.datasource)
        print(f"registered {source.datasource.name}")
        return 0
    return _auth(args.connector)


def _terminate(signum: int, frame: FrameType | None) -> None:
    sys.exit(128 + signum)


def _sync(connector: str, mode: Mode, allow_shrink: bool) -> int:
    try:
        build_engine(connector).run(mode, allow_shrink=allow_shrink)
    except LockHeld as exc:
        logging.info("skipped: %s", exc)
    except Exception:
        logging.exception("sync failed")
        return 1
    return 0


def _check(connector: str) -> int:
    source = build_source(connector)
    identities = source.list_identities()
    print(f"users:     {len(identities.users)}")
    print(f"groups:    {len(identities.groups)}")
    print(f"records:   {source.expected_count() if source.expected_count() is not None else 'n/a'}")
    first = next(iter(source.list_all()), None)
    if first is None:
        print("no records visible: check the account and its scopes")
        return 1
    document = source.map_document(first)
    acl = document.permissions
    print(f"sample:    {document.title!r} -> {document.url}")
    print(f"visible to users={sorted(acl.users)} groups={sorted(acl.groups)} public={acl.public}")
    return 0


def _auth(connector: str) -> int:
    label, oauth = CONNECTORS[connector].label, OAUTH[connector]
    store = secret_store(connector)
    values = store.read()
    for key in ("client_id", "client_secret"):
        if not values.get(key):
            values[key] = os.environ[f"{connector}_{key}".upper()]
    store.write(values)

    state = secrets.token_urlsafe(24)
    received: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            # The state check stops another site from finishing this flow with its own code.
            ok = secrets.compare_digest(query.get("state", ""), state) and "code" in query
            if ok:
                received["code"] = query["code"]
            self.send_response(200 if ok else 400)
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab." if ok else b"Invalid callback.")

        def log_message(self, format: str, *args: object) -> None:
            return  # the default would print the authorization code

    url = oauth.consent_url(values["client_id"], REDIRECT_URI, state)
    print(f"Opening {label} to authorize. If nothing opens, visit:\n{url}")
    webbrowser.open(url)
    with HTTPServer(("localhost", 8400), Callback) as server:
        while "code" not in received:
            server.handle_request()

    base_url = base_url_of(CONNECTORS[connector], os.environ)
    tokens = oauth.tokens(HttpClient(httpx.Client(timeout=30)), store, base_url)
    tokens.exchange_code(received["code"], REDIRECT_URI)
    print(f"{label} authorized; tokens stored.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
