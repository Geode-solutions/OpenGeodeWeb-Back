from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back import test_utils
from tests.crs_helpers import LAMBERT, active_crs, first_point

if TYPE_CHECKING:
    from flask.testing import FlaskClient


def test_create_point(client: FlaskClient, point_data: test_utils.JsonData) -> None:
    """Test the creation of a point with valid data."""
    route: str = "/opengeodeweb_back/create/point_set"

    # Test with all required data
    response = client.post(route, json=point_data)
    assert response.status_code == 200

    # Verify response data
    response_data = response.get_json()
    assert "viewable_file" in response_data
    assert "id" in response_data
    assert "name" in response_data
    assert "native_file" in response_data
    assert "viewer_object_type" in response_data
    assert "geode_object_type" in response_data

    assert response_data["name"] == point_data["name"]
    assert response_data["viewer_object_type"] == "mesh"
    assert response_data["geode_object_type"] == "PointSet3D"

    # Test with missing parameters
    test_utils.test_route_wrong_params(client, route, point_data)


def test_create_point_set_multiple(client: FlaskClient) -> None:
    """Test the creation of a point set with multiple points."""
    route: str = "/opengeodeweb_back/create/point_set"
    data = {
        "name": "multiple_points",
        "points": [
            {"x": 1.0, "y": 2.0, "z": 3.0},
            {"x": 4.0, "y": 5.0, "z": 6.0},
            {"x": 7.0, "y": 8.0, "z": 9.0},
        ],
    }
    response = client.post(route, json=data)
    assert response.status_code == 200

    response_data = response.get_json()
    assert response_data["name"] == data["name"]
    assert response_data["geode_object_type"] == "PointSet3D"


def test_create_point_with_invalid_data(client: FlaskClient) -> None:
    """Test the point creation endpoint with invalid data."""
    route: str = "/opengeodeweb_back/create/point_set"

    # Test with non-numeric coordinates
    invalid_data: test_utils.JsonData = {
        "name": "invalid_point",
        "points": [{"x": "not_a_number", "y": 2.0, "z": 3.0}],
    }
    response = client.post(route, json=invalid_data)
    assert response.status_code == 400

    # Test with missing coordinates
    invalid_data = {"name": "invalid_point", "points": [{"y": 2.0, "z": 3.0}]}
    response = client.post(route, json=invalid_data)
    assert response.status_code == 400


def test_create_curve(client: FlaskClient, curve_data: test_utils.JsonData) -> None:
    """Test the creation of a curve with valid data."""
    route: str = "/opengeodeweb_back/create/edged_curve"

    # Test with all required data
    response = client.post(route, json=curve_data)
    assert response.status_code == 200

    # Verify response data
    response_data = response.get_json()
    assert "viewable_file" in response_data
    assert "id" in response_data
    assert "name" in response_data
    assert "native_file" in response_data
    assert "viewer_object_type" in response_data
    assert "geode_object_type" in response_data

    assert response_data["name"] == curve_data["name"]
    assert response_data["viewer_object_type"] == "mesh"
    assert response_data["geode_object_type"] == "EdgedCurve3D"

    # Test with missing parameters
    test_utils.test_route_wrong_params(client, route, curve_data)


def test_create_polygonal_surface(client: FlaskClient, surface_data: test_utils.JsonData) -> None:
    """Test the creation of a polygonal surface with valid data."""
    route: str = "/opengeodeweb_back/create/polygonal_surface"

    # Test with all required data
    response = client.post(route, json=surface_data)
    assert response.status_code == 200

    # Verify response data
    response_data = response.get_json()
    assert "viewable_file" in response_data
    assert "id" in response_data
    assert "name" in response_data
    assert "native_file" in response_data
    assert "viewer_object_type" in response_data
    assert "geode_object_type" in response_data

    assert response_data["name"] == surface_data["name"]
    assert response_data["viewer_object_type"] == "mesh"
    assert response_data["geode_object_type"] == "PolygonalSurface3D"

    # Test with missing parameters
    test_utils.test_route_wrong_params(client, route, surface_data)


@pytest.mark.parametrize(
    ("route", "data_fixture"),
    [
        ("point_set", "point_data"),
        ("edged_curve", "curve_data"),
        ("polygonal_surface", "surface_data"),
    ],
)
def test_create_with_crs(
    client: FlaskClient, request: pytest.FixtureRequest, route: str, data_fixture: str
) -> None:
    """The CRS is assigned even if the coordinates are out of its area, and saved with the data."""
    data: test_utils.JsonData = request.getfixturevalue(data_fixture)
    response = client.post(f"/opengeodeweb_back/create/{route}", json={**data, "crs": LAMBERT})
    assert response.status_code == 200

    response_data = response.get_json()
    assert response_data["crs"]["code"] == LAMBERT["code"]
    saved_crs = active_crs(client, response_data["id"])
    assert saved_crs is not None
    assert saved_crs["code"] == LAMBERT["code"]


def test_create_with_crs_keeps_coordinates(
    client: FlaskClient, point_data: test_utils.JsonData
) -> None:
    """The CRS is assigned, not converted."""
    response = client.post(
        "/opengeodeweb_back/create/point_set", json={**point_data, "crs": LAMBERT}
    )
    assert response.status_code == 200
    assert first_point(client, response.get_json()["id"]) == [1.0, 2.0, 3.0]


def test_create_without_crs(client: FlaskClient, point_data: test_utils.JsonData) -> None:
    response = client.post("/opengeodeweb_back/create/point_set", json=point_data)
    assert response.status_code == 200
    assert response.get_json().get("crs") is None


def test_create_with_unknown_crs(client: FlaskClient, point_data: test_utils.JsonData) -> None:
    unknown_crs = {"authority": "EPSG", "code": "0", "name": "unknown"}
    response = client.post(
        "/opengeodeweb_back/create/point_set", json={**point_data, "crs": unknown_crs}
    )
    assert response.status_code == 400


def test_create_horizon_stack(client: FlaskClient, horizon_stack_data: test_utils.JsonData) -> None:
    """Test the creation of a horizon stack from scratch, then read it back top to bottom."""
    route: str = "/opengeodeweb_back/create/horizon_stack"

    response = client.post(route, json=horizon_stack_data)
    assert response.status_code == 200

    response_data = response.get_json()
    assert response_data["name"] == horizon_stack_data["name"]
    assert response_data["geode_object_type"] == "HorizonStack3D"
    assert response_data["is_viewable"] is False

    info = client.post("/opengeodeweb_back/horizon_stack_info", json={"id": response_data["id"]})
    assert info.status_code == 200
    info_data = info.get_json()
    assert [horizon["name"] for horizon in info_data["horizons"]] == horizon_stack_data["horizons"]
    assert [unit["name"] for unit in info_data["units"]] == horizon_stack_data["unit_names"]

    test_utils.test_route_wrong_params(client, route, horizon_stack_data)


def test_create_horizon_stack_without_unit_names(client: FlaskClient) -> None:
    """Unit names are optional: an empty list creates unnamed units."""
    route: str = "/opengeodeweb_back/create/horizon_stack"
    response = client.post(route, json={"name": "stack", "horizons": ["H1"], "unit_names": []})
    assert response.status_code == 200

    info = client.post(
        "/opengeodeweb_back/horizon_stack_info", json={"id": response.get_json()["id"]}
    )
    assert info.status_code == 200
    assert len(info.get_json()["units"]) == 2


def test_create_horizon_stack_wrong_unit_count(client: FlaskClient) -> None:
    """There must be one more unit than horizons."""
    route: str = "/opengeodeweb_back/create/horizon_stack"
    response = client.post(
        route, json={"name": "stack", "horizons": ["H1", "H2"], "unit_names": ["U1", "U2"]}
    )
    assert response.status_code == 400


def test_create_horizon_stack_duplicate_horizons(client: FlaskClient) -> None:
    """Horizon names must be unique."""
    route: str = "/opengeodeweb_back/create/horizon_stack"
    response = client.post(
        route, json={"name": "stack", "horizons": ["H1", "H1"], "unit_names": []}
    )
    assert response.status_code == 400


def test_horizon_stack_info_wrong_type(
    client: FlaskClient, point_data: test_utils.JsonData
) -> None:
    """Reading the horizon stack of another object is a client error."""
    point_set = client.post("/opengeodeweb_back/create/point_set", json=point_data)
    info = client.post(
        "/opengeodeweb_back/horizon_stack_info", json={"id": point_set.get_json()["id"]}
    )
    assert info.status_code == 400
