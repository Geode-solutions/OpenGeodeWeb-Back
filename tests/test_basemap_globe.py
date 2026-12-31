from __future__ import annotations

# Standard library imports
import logging
import urllib.request
from typing import TYPE_CHECKING

# Third party imports
import pytest
from PIL import Image

# Local application imports
from opengeodeweb_back import test_utils
from opengeodeweb_back.basemap.basemap_providers import SOURCES
from opengeodeweb_back.routes.basemap import schemas
from tests.basemap_helpers import TILES_FOLDER, recording_not_found, serve

if TYPE_CHECKING:
    from pathlib import Path

    from flask.testing import FlaskClient

GLOBE_ROUTE = "/opengeodeweb_back/basemap/globe"
TILE_ROUTE = "/opengeodeweb_back/basemap/tile"


def test_globe_gives_the_credit_and_the_zoom(client: FlaskClient) -> None:
    response = client.post(GLOBE_ROUTE, json={})
    assert response.status_code == 200
    assert response.get_json() == {
        "attribution": SOURCES["eox_s2cloudless_2016"].attribution,
        "max_zoom": 17,
    }
    # The zoom limit of the tile route is written in its schema too
    tile_schema = schemas.tile_route.schema
    assert tile_schema["properties"]["z"]["maximum"] == SOURCES["eox_s2cloudless_2016"].max_zoom


@pytest.mark.usefixtures("local_tiles")
def test_tile_is_the_provider_image(client: FlaskClient) -> None:
    full_data = {"z": 1, "x": 1, "y": 1}
    response = client.post(TILE_ROUTE, json=full_data)
    assert response.status_code == 200
    assert response.data == (TILES_FOLDER / "1" / "1" / "1.png").read_bytes()
    assert response.mimetype == "image/png"

    # Test all params
    test_utils.test_route_wrong_params(client, TILE_ROUTE, full_data)


def test_jpeg_tile(client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    jpeg = tmp_path / "tile.jpg"
    Image.new("RGB", (256, 256), "green").save(jpeg)
    serve(monkeypatch, tmp_path / "cache", jpeg.as_uri())
    response = client.post(TILE_ROUTE, json={"z": 1, "x": 1, "y": 1})
    assert response.status_code == 200
    assert response.data == jpeg.read_bytes()
    assert response.mimetype == "image/jpeg"


@pytest.mark.usefixtures("local_tiles")
def test_missing_tile(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    requests: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", recording_not_found(requests))
    response = client.post(TILE_ROUTE, json={"z": 1, "x": 1, "y": 1})
    assert response.status_code == 404
    assert len(requests) == 1
    # Panning the globe during an outage must not flood the log
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.usefixtures("local_tiles")
@pytest.mark.parametrize(
    ("z", "x", "y"), [(1, 2, 0), (1, 0, 2), (1, -1, 0), (1, 0, -1), (18, 0, 0), (-1, 0, 0)]
)
def test_tile_outside_the_grid(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, z: int, x: int, y: int
) -> None:
    requests: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", recording_not_found(requests))
    response = client.post(TILE_ROUTE, json={"z": z, "x": x, "y": y})
    assert response.status_code == 400
    assert requests == []
