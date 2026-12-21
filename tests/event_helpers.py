"""Helpers of the event stream tests."""

from __future__ import annotations

# Standard library imports
import queue
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask.testing import FlaskClient

CHUNK_TIMEOUT_SECONDS = 2.0


# Opens a new event stream and reads its first chunk in a daemon thread: the test client
# Already reads that chunk inside client.get, which blocks until something is published.
def read_next_chunk(
    client: FlaskClient, headers: dict[str, str] | None = None
) -> queue.Queue[bytes]:
    result: queue.Queue[bytes] = queue.Queue()

    def read() -> None:
        result.put(next(client.get("/events", headers=headers).iter_encoded()))

    threading.Thread(target=read, daemon=True).start()
    return result


def chunk(result: queue.Queue[bytes]) -> str | None:
    try:
        return result.get(timeout=CHUNK_TIMEOUT_SECONDS).decode()
    except queue.Empty:
        return None


def read_all_events(client: FlaskClient, finished: threading.Event) -> None:
    for _ in client.get("/events").iter_encoded():
        pass
    finished.set()
