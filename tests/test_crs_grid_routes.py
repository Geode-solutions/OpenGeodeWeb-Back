"""CRS routes on light regular grids, which hold their CRS in a grid CRS manager."""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back import test_utils
from tests.crs_helpers import LAMBERT, active_crs, create_point_set, grid_origin

if TYPE_CHECKING:
    from flask.testing import FlaskClient

CONVERT_ROUTE = "/opengeodeweb_back/crs/convert_geographic"
UTM = {"authority": "EPSG", "code": "32631", "name": "WGS 84 / UTM zone 31N"}
# 2 x 2 x 2 cells near Paris, with "coordinate_system": "EPSG:2154"
LAMBERT_GRID_FILE = "test_lambert93_grid.json"


def load_lambert_grid(client: FlaskClient) -> str:
    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", LAMBERT_GRID_FILE)
    assert grid["crs"] == LAMBERT
    return str(grid["id"])


def test_convert_grid(client: FlaskClient) -> None:
    grid_id = load_lambert_grid(client)
    lambert_origin = grid_origin(client, grid_id)

    response = client.post(CONVERT_ROUTE, json={"id": grid_id, **UTM})
    assert response.status_code == 200
    assert response.get_json()["crs"] == UTM
    # The front rebuilds its local actor from the new light viewable
    assert type(response.get_json()["binary_light_viewable"]) is str
    assert grid_origin(client, grid_id) != pytest.approx(lambert_origin)

    # Back to the CRS of the file: its grid geometry, not a conversion of the converted one
    response = client.post(CONVERT_ROUTE, json={"id": grid_id, **LAMBERT})
    assert response.status_code == 200
    assert response.get_json()["crs"] == LAMBERT
    assert grid_origin(client, grid_id) == lambert_origin


def test_convert_linked_grid(client: FlaskClient) -> None:
    # Changing the project CRS converts every georeferenced data in one request
    point_set_id = create_point_set(client, [{"x": 651000, "y": 6862000, "z": 0}])
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **LAMBERT})
    grid_id = load_lambert_grid(client)

    response = client.post(CONVERT_ROUTE, json={"id": point_set_id, "linked_ids": [grid_id], **UTM})
    assert response.status_code == 200
    [linked] = response.get_json()["linked"]
    assert linked["id"] == grid_id
    assert linked["crs"] == UTM
    assert type(linked["binary_light_viewable"]) is str
    assert active_crs(client, point_set_id) == UTM


def test_convert_grid_errors(client: FlaskClient) -> None:
    grid_id = load_lambert_grid(client)
    response = client.post(CONVERT_ROUTE, json={"id": grid_id, **LAMBERT})
    assert response.status_code == 400
    assert "already the active CRS" in response.get_json()["description"]

    # A grid without geographic CRS has nothing to convert from
    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", "test.og_lrgd3d")
    response = client.post(CONVERT_ROUTE, json={"id": grid["id"], **UTM})
    assert response.status_code == 400
    assert "Assign a geographic CRS" in response.get_json()["description"]
