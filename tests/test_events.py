from __future__ import annotations

# Standard library imports
import threading
import time
from typing import TYPE_CHECKING

from tests.event_helpers import CHUNK_TIMEOUT_SECONDS, chunk, read_next_chunk

if TYPE_CHECKING:
    from flask.testing import FlaskClient

LISTENERS_CONNECT_SECONDS = 0.5


def test_every_listener_receives_each_event(client: FlaskClient) -> None:
    # A listener left over from a dropped connection must not take events meant for the others
    first = read_next_chunk(client)
    second = read_next_chunk(client)
    time.sleep(LISTENERS_CONNECT_SECONDS)
    client.get("/health", headers={"Accept": "text/event-stream"})
    assert chunk(first) == "event: health\ndata: {}\n\n"
    assert chunk(second) == "event: health\ndata: {}\n\n"


def test_stream_closes_once_server_timed_out(client: FlaskClient) -> None:
    # A stream left open would keep the cloud instance (and its billing) alive until the
    # Request timeout, long after the server stopped answering its health check
    app = client.application
    timeout_keys = ("MINUTES_BEFORE_TIMEOUT", "LAST_PING_TIME")
    saved = {key: app.config[key] for key in timeout_keys if key in app.config}
    app.config["EVENTS_KEEP_ALIVE_SECONDS"] = 0.1
    app.config["MINUTES_BEFORE_TIMEOUT"] = "1"
    app.config["LAST_PING_TIME"] = 0
    finished = threading.Event()

    def read_all() -> None:
        for _ in client.get("/events").iter_encoded():
            pass
        finished.set()

    try:
        threading.Thread(target=read_all, daemon=True).start()
        assert finished.wait(timeout=CHUNK_TIMEOUT_SECONDS)
    finally:
        app.config.pop("EVENTS_KEEP_ALIVE_SECONDS")
        for key in timeout_keys:
            app.config.pop(key, None)
        app.config.update(saved)


def test_idle_stream_sends_keep_alive(client: FlaskClient) -> None:
    app = client.application
    app.config["EVENTS_KEEP_ALIVE_SECONDS"] = 0.1
    try:
        assert chunk(read_next_chunk(client)) == ": keep-alive\n\n"
    finally:
        app.config.pop("EVENTS_KEEP_ALIVE_SECONDS")
