from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back import test_utils
from opengeodeweb_back.crs import crs_area, crs_fitting
from tests.crs_helpers import LAMBERT, create_point_set, fitting_codes, geographic_area

if TYPE_CHECKING:
    import opengeode_geosciences as og_geosciences
    from flask.testing import FlaskClient

    from opengeodeweb_back.schema_types import GeographicArea

AREA_ROUTE = "/opengeodeweb_back/crs/area"

PAU = geographic_area(-1.0, 43.0, 0.0, 43.6)
PUKEKOHE = geographic_area(174.5, -37.6, 175.3, -36.9)
HOUSTON = geographic_area(-96.0, 29.3, -94.8, 30.2)
# Across the antimeridian
FIJI = geographic_area(179.0, -18.5, -179.0, -17.0)

LAMBERT_POINT: list[dict[str, float]] = [{"x": 430000, "y": 6250000, "z": 0}]
NZTM_POINT: list[dict[str, float]] = [{"x": 1765000, "y": 5882000, "z": 0}]


@pytest.mark.parametrize(
    ("area", "code"), [(PAU, "32630"), (PUKEKOHE, "32760"), (HOUSTON, "32615"), (FIJI, "32701")]
)
def test_area_gives_its_utm_zone(client: FlaskClient, area: dict[str, float], code: str) -> None:
    response = client.post(AREA_ROUTE, json={"area": area})
    assert response.status_code == 200
    crs = response.get_json()["crs"]
    assert (crs["authority"], crs["code"]) == ("EPSG", code)
    assert crs["name"] == f"WGS 84 / UTM zone {int(code[-2:])}{'N' if code[2] == '6' else 'S'}"


def test_area_params(client: FlaskClient) -> None:
    test_utils.test_route_wrong_params(client, AREA_ROUTE, {"area": PAU, "crs": LAMBERT})


def test_area_across_the_antimeridian_stays_small(client: FlaskClient) -> None:
    bounds = client.post(AREA_ROUTE, json={"area": FIJI}).get_json()["bounds"]
    assert 0 < bounds["x_max"] - bounds["x_min"] < 300_000
    assert 0 < bounds["y_max"] - bounds["y_min"] < 300_000


def test_area_in_a_given_crs(client: FlaskClient) -> None:
    response = client.post(AREA_ROUTE, json={"area": PAU, "crs": LAMBERT})
    assert response.status_code == 200
    assert response.get_json()["crs"] == LAMBERT
    bounds = response.get_json()["bounds"]
    assert bounds["x_min"] < 430_000 < bounds["x_max"]
    assert bounds["y_min"] < 6_250_000 < bounds["y_max"]


def test_area_errors(client: FlaskClient) -> None:
    unknown = {"authority": "EPSG", "code": "999999", "name": "Unknown"}
    response = client.post(AREA_ROUTE, json={"area": PAU, "crs": unknown})
    assert response.status_code == 400
    assert "Unknown CRS EPSG:999999" in response.get_json()["description"]


@pytest.mark.parametrize("code", ["3857", "4326"])
def test_area_cut_in_two_by_the_crs(client: FlaskClient, code: str) -> None:
    # The two sides of the antimeridian are at the two ends of these CRSs
    crs = {"authority": "EPSG", "code": code, "name": "Cut at the antimeridian"}
    response = client.post(AREA_ROUTE, json={"area": FIJI, "crs": crs})
    assert response.status_code == 400
    assert f"EPSG:{code}" in response.get_json()["description"]
    # An area on one side only is kept
    assert client.post(AREA_ROUTE, json={"area": PUKEKOHE, "crs": crs}).status_code == 200


@pytest.mark.parametrize("code", ["32701", "2193"])
def test_area_across_the_antimeridian_in_a_given_crs(client: FlaskClient, code: str) -> None:
    crs = {"authority": "EPSG", "code": code, "name": "Continuous at the antimeridian"}
    response = client.post(AREA_ROUTE, json={"area": FIJI, "crs": crs})
    assert response.status_code == 200
    bounds = response.get_json()["bounds"]
    assert 0 < bounds["x_max"] - bounds["x_min"] < 300_000


@pytest.mark.parametrize("latitude", [80.0, 90.0])
def test_world_wide_area(client: FlaskClient, latitude: float) -> None:
    # Both sides are the same meridian: the bounds would have no width
    world = geographic_area(-180.0, -latitude, 180.0, latitude)
    assert client.post(AREA_ROUTE, json={"area": world}).status_code == 400


def test_fitting_list_in_an_area(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    converted: list[str] = []

    def lands_in_area(
        bounds: tuple[float, float, float, float],
        info: og_geosciences.GeographicCoordinateSystemInfo,
        area: GeographicArea,
    ) -> bool:
        converted.append(info.code)
        return crs_area.lands_in_area(bounds, info, area)

    monkeypatch.setattr(crs_fitting, "lands_in_area", lands_in_area)
    data_id = create_point_set(client, LAMBERT_POINT)
    every_code = fitting_codes(client, [data_id])
    assert len(every_code) > 100
    codes = fitting_codes(client, [data_id], area=PAU)
    # Converting is slow: only a small part of the candidates is converted
    assert 0 < len(converted) < len(every_code) / 2
    assert len(codes) < 20
    assert "EPSG:2154" in codes
    # The same numbers in the UTM zone of the area are in Scotland
    assert "EPSG:32630" in every_code
    assert "EPSG:32630" not in codes
    assert codes == [code for code in every_code if code in codes]

    test_utils.test_route_wrong_params(
        client,
        "/opengeodeweb_back/crs/fitting_list",
        {"geode_object_type": "PointSet3D", "ids": [data_id], "area": PAU},
    )


def test_fitting_list_in_new_zealand(client: FlaskClient) -> None:
    codes = fitting_codes(client, [create_point_set(client, NZTM_POINT)], area=PUKEKOHE)
    assert "EPSG:2193" in codes
    assert len(codes) < 20


def test_fitting_list_across_the_antimeridian(client: FlaskClient) -> None:
    # In the Fiji Map Grid: west of the antimeridian, east of it, and on both sides
    west: dict[str, float] = {"x": 2_100_000, "y": 3_900_000, "z": 0}
    east: dict[str, float] = {"x": 2_160_000, "y": 3_950_000, "z": 0}
    for points in ([west], [east], [west, east]):
        data_id = create_point_set(client, points)
        codes = fitting_codes(client, [data_id], area=FIJI)
        assert "EPSG:3460" in codes
        assert len(codes) < 20


def test_fitting_list_without_match_in_the_area(client: FlaskClient) -> None:
    data_id = create_point_set(client, LAMBERT_POINT)
    assert fitting_codes(client, [data_id], area=HOUSTON) == fitting_codes(client, [data_id])
