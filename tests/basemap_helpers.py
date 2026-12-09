"""Helpers of the basemap tests: local tile servers and build requests."""

from __future__ import annotations

# Standard library imports
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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
