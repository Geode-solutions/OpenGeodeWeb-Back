"""Helpers of the geology basemap tests: source registries, fake tile servers and answers."""

from __future__ import annotations

# Standard library imports
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import TYPE_CHECKING, Self

# Third party imports
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import basemap_providers, basemap_tiles

if TYPE_CHECKING:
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
