"""Runs a mock app on a free local port."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable

import uvicorn
from fastapi import FastAPI


def serve(app: FastAPI) -> tuple[str, Callable[[], None]]:
    """Start the app in the background. Returns its URL and a function that stops it."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError("the mock server did not start")
        time.sleep(0.01)

    def stop() -> None:
        server.should_exit = True

    return f"http://127.0.0.1:{listener.getsockname()[1]}", stop
