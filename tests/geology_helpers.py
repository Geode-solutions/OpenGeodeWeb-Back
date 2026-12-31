"""Helpers of the geology basemap tests: source registries, fake tile servers and answers."""

from __future__ import annotations

# Standard library imports
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from typing import TYPE_CHECKING, Self

# Third party imports
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import basemap_providers, basemap_tiles

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable
    from pathlib import Path

    import pytest

HALF = basemap_tiles.HALF_WORLD


def registry(tmp_path: Path, *entries: dict[str, object]) -> Path:
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(list(entries)))
    return path


def tile_image(mode: str, colour: tuple[int, ...], image_format: str) -> bytes:
    output = io.BytesIO()
    Image.new(mode, (256, 256), colour).save(output, format=image_format)
    return output.getvalue()


class Answer:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def read(self) -> bytes:
        return self.content


def geology_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **fields: object) -> None:
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(tmp_path))
    monkeypatch.delenv("BASEMAP_TILE_URL", raising=False)
    source = basemap_providers.Source("https://tiles.test/{z}/{x}/{y}.png", 15, "a", **fields)
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_t", source)


def too_many_requests(url: str) -> urllib.error.HTTPError:
    headers = Message()
    headers["Retry-After"] = "0"
    return urllib.error.HTTPError(url, 429, "Too Many Requests", headers, io.BytesIO())


def one_tile(x: int) -> dict[tuple[int, int], bytes | None]:
    return basemap_tiles.fetch_tiles("geology_t", basemap_tiles.TileRange(5, x, x, 0, 0))


def paused_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr(basemap_tiles, "BREAKER", basemap_tiles.CircuitBreaker(lambda: now[0]))
    return now


def two_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(tmp_path))
    monkeypatch.delenv("BASEMAP_TILE_URL", raising=False)
    # A detailed national source on the west half of the world, then a coarse continental one
    national = basemap_providers.Source(
        "https://national.test/{z}/{x}/{y}.png",
        15,
        "© National",
        min_scale=0,
        max_scale=1e12,
        source_scale=50_000,
        area_3857=(-HALF, -HALF, 0.0, HALF),
        empty_tile="transparent",
    )
    continental = basemap_providers.Source(
        "https://continental.test/{z}/{x}/{y}.png",
        15,
        "© Continental",
        min_scale=0,
        max_scale=1e12,
        source_scale=1_000_000,
        empty_tile="transparent",
    )
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_national", national)
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_continental", continental)
    tile = tile_image("RGB", (200, 120, 40), "PNG")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: Answer(tile))


# Fake urlopen of the geology tile servers
def recording_answer(
    calls: list[str], content: bytes
) -> Callable[[urllib.request.Request], Answer]:
    def answer(request: urllib.request.Request, **_kwargs: object) -> Answer:
        calls.append(request.full_url)
        return Answer(content)

    return answer


def refusing_once(refused: set[str], content: bytes) -> Callable[[urllib.request.Request], Answer]:
    def once_refused(request: urllib.request.Request, **_kwargs: object) -> Answer:
        if request.full_url not in refused:
            refused.add(request.full_url)
            raise too_many_requests(request.full_url)
        return Answer(content)

    return once_refused


def always_refused(request: urllib.request.Request, **_kwargs: object) -> Answer:
    raise too_many_requests(request.full_url)


def down_after_one(calls: list[str], content: bytes) -> Callable[[urllib.request.Request], Answer]:
    def answer_once(request: urllib.request.Request, **_kwargs: object) -> Answer:
        calls.append(request.full_url)
        if len(calls) > 1:
            raise TimeoutError
        return Answer(content)

    return answer_once


def maintenance_page(calls: list[str]) -> Callable[[urllib.request.Request], Answer]:
    def maintenance(request: urllib.request.Request, **_kwargs: object) -> Answer:
        calls.append(request.full_url)
        return Answer(b"<html>Maintenance</html>")

    return maintenance


def flaky_server(calls: list[str]) -> Callable[[urllib.request.Request], Answer]:
    def flaky(request: urllib.request.Request, **_kwargs: object) -> Answer:
        calls.append(request.full_url)
        # Every third request is a 404: the server is up, the failures are never in a row
        if len(calls) % basemap_tiles.BREAKER_FAILURES == 0:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)
        raise TimeoutError

    return flaky


def recording_hosts_together(
    lock: threading.Lock, running: list[str], together: set[frozenset[str]], content: bytes
) -> Callable[[urllib.request.Request], Answer]:
    def slow(request: urllib.request.Request, **_kwargs: object) -> Answer:
        host = urllib.parse.urlparse(request.full_url).netloc
        with lock:
            running.append(host)
            together.add(frozenset(running))
        time.sleep(0.05)
        with lock:
            running.remove(host)
        return Answer(content)

    return slow


def national_down(content: bytes) -> Callable[[urllib.request.Request], Answer]:
    def answer_continental(request: urllib.request.Request, **_kwargs: object) -> Answer:
        if "national" in request.full_url:
            raise TimeoutError
        return Answer(content)

    return answer_continental


def not_found_except(down: str) -> Callable[[urllib.request.Request], Answer]:
    def answer(request: urllib.request.Request, **_kwargs: object) -> Answer:
        if urllib.parse.urlparse(request.full_url).netloc == f"{down}.test":
            raise TimeoutError
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)

    return answer


def satellite_only(
    satellite: bytes, *, geology_fails: bool
) -> Callable[[urllib.request.Request], Answer]:
    """The satellite sources serve their tiles, the geology ones fail or have none here."""

    def answer(request: urllib.request.Request, **_kwargs: object) -> Answer:
        if not urllib.parse.urlparse(request.full_url).netloc.startswith("geology_"):
            return Answer(satellite)
        if geology_fails:
            raise TimeoutError
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)

    return answer
