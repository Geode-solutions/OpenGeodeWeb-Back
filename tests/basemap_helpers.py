"""Helpers of the basemap tests: local tile servers, fake tile requests and build requests."""

from __future__ import annotations

# Standard library imports
import http.client
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest
    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

TILES_FOLDER = Path(__file__).parent / "data" / "basemap_tiles"
ANY_TILE = TILES_FOLDER / "1" / "0" / "0.png"
BUILD_ROUTE = "/opengeodeweb_back/basemap/build"
LAMBERT_JSON = {"authority": "EPSG", "code": "2154", "name": "RGF93 v1 / Lambert-93"}
# Around Paris in Lambert-93
PARIS = (650_000.0, 6_860_000.0, 655_000.0, 6_865_000.0)
PARIS_BOUNDS = dict(zip(("x_min", "y_min", "x_max", "y_max"), PARIS, strict=True))


def serve(monkeypatch: pytest.MonkeyPatch, cache: Path, template: str) -> None:
    monkeypatch.setenv("BASEMAP_TILE_URL", template)
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(cache))


def build(client: FlaskClient, **params: object) -> TestResponse:
    json = {"maps": ["satellite"], "bounds": PARIS_BOUNDS, "crs": LAMBERT_JSON, "z": 0.0}
    return client.post(BUILD_ROUTE, json={**json, **params})


def truncated_download(*_args: object, **_kwargs: object) -> None:
    partial = b""
    raise http.client.IncompleteRead(partial)


def recording_not_found(
    requests: list[str],
) -> Callable[[urllib.request.Request, float, object], None]:
    def not_found(request: urllib.request.Request, timeout: float, context: object) -> None:  # noqa: ARG001
        requests.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)

    return not_found


def recording_user_agent(
    sent: list[tuple[str | None, object]],
) -> Callable[[urllib.request.Request, float, object], None]:
    def capture(request: urllib.request.Request, timeout: float, context: object) -> None:  # noqa: ARG001
        sent.append((request.get_header("User-agent"), context))
        raise OSError

    return capture


def counting_slow_requests(
    lock: threading.Lock, running: dict[str, int], peak: dict[str, int]
) -> Callable[[urllib.request.Request, float, object], None]:
    def slow(request: urllib.request.Request, timeout: float, context: object) -> None:  # noqa: ARG001
        host = urllib.parse.urlparse(request.full_url).netloc
        with lock:
            running[host] = running.get(host, 0) + 1
            peak[host] = max(peak.get(host, 0), running[host])
        time.sleep(0.02)
        with lock:
            running[host] -= 1
        raise OSError

    return slow


class HangingRequests:
    """Requests that hang until released, then fail: `release` returns once every one has ended.

    A request ending after the test would count its failure on the circuit breaker of the next one.
    """

    def __init__(self) -> None:
        self._released = threading.Event()
        self._running = 0
        self._ended = threading.Condition()

    def __call__(self, *_args: object, **_kwargs: object) -> None:
        with self._ended:
            self._running += 1
        try:
            self._released.wait(5)
            raise OSError
        finally:
            with self._ended:
                self._running -= 1
                self._ended.notify_all()

    def release(self) -> None:
        self._released.set()
        with self._ended:
            assert self._ended.wait_for(lambda: self._running == 0, 5)
