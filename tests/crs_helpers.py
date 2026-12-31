"""Helpers of the CRS tests: point sets, grids, align requests and loaded coordinates."""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING, Any

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.geode_objects.geode_brep import GeodeBRep
from opengeodeweb_back.geode_objects.geode_light_regular_grid2d import GeodeLightRegularGrid2D
from opengeodeweb_back.geode_objects.geode_light_regular_grid3d import GeodeLightRegularGrid3D
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D

if TYPE_CHECKING:
    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

LAMBERT = {"authority": "EPSG", "code": "2154", "name": "RGF93 v1 / Lambert-93"}


def first_point(client: FlaskClient, data_id: str) -> list[float]:
    with client.application.app_context():
        geode_object = geode_functions.load_geode_object(data_id)
    assert isinstance(geode_object, GeodePointSet3D)
    point = geode_object.point_set.point(0)
    return [point.value(0), point.value(1), point.value(2)]


def create_point_set(client: FlaskClient, points: list[dict[str, float]] | None = None) -> str:
    if points is None:
        points = [
            {"x": 0, "y": 0, "z": 5},
            {"x": 10, "y": 0, "z": 5},
            {"x": 0, "y": 10, "z": 5},
        ]
    response = client.post(
        "/opengeodeweb_back/create/point_set", json={"name": "align", "points": points}
    )
    assert response.status_code == 200
    data_id: str = response.get_json()["id"]
    return data_id


def fitting_list(
    client: FlaskClient, ids: list[str], area: dict[str, float] | None = None
) -> list[dict[str, Any]] | None:
    params: dict[str, Any] = {"geode_object_type": "PointSet3D", "ids": ids}
    if area is not None:
        params["area"] = area
    response = client.post("/opengeodeweb_back/crs/fitting_list", json=params)
    assert response.status_code == 200
    crs_list: list[dict[str, Any]] | None = response.get_json().get("crs_list")
    return crs_list


def fitting_codes(
    client: FlaskClient, ids: list[str], area: dict[str, float] | None = None
) -> list[str]:
    return [
        f"{crs['authority']}:{crs['code']}" for crs in fitting_list(client, ids, area=area) or []
    ]


def geographic_area(west: float, south: float, east: float, north: float) -> dict[str, float]:
    return {"west": west, "south": south, "east": east, "north": north}


def post_align(client: FlaskClient, data_id: str, **params: object) -> TestResponse:
    return client.post("/opengeodeweb_back/crs/align", json={"id": data_id, **LAMBERT, **params})


def crs_names(client: FlaskClient, data_id: str) -> list[str]:
    with client.application.app_context():
        geode_object = geode_functions.load_geode_object(data_id)
    assert isinstance(geode_object, GeodePointSet3D)
    return sorted(geode_object.crs_manager().coordinate_reference_system_names())


def brep_points(client: FlaskClient, data_id: str) -> list[float]:
    with client.application.app_context():
        brep = geode_functions.load_geode_object(data_id)
    assert isinstance(brep, GeodeBRep)
    return [
        mesh.point(vertex).value(axis)
        for mesh in brep.crs_meshes()
        for vertex in range(mesh.nb_vertices())
        for axis in range(3)
    ]


def vertex_attribute_count(client: FlaskClient, data_id: str) -> int:
    with client.application.app_context():
        geode_object = geode_functions.load_geode_object(data_id)
    assert isinstance(geode_object, GeodePointSet3D)
    return len(geode_object.point_set.vertex_attribute_manager().attribute_ids())


def active_crs(client: FlaskClient, data_id: str) -> dict[str, str] | None:
    return (
        client.post("/opengeodeweb_back/crs/active", json={"id": data_id})
        .get_json()
        .get("crs_info")
    )


def frame(*xy: tuple[float, float]) -> list[og.Point2D]:
    return [og.Point2D([x, y]) for x, y in xy]


def raise_unreadable_crs(*_args: object) -> None:
    msg = "unreadable CRS"
    raise RuntimeError(msg)


def light_regular_grid(dimension: int) -> GeodeLightRegularGrid2D | GeodeLightRegularGrid3D:
    """A grid of 2 cells per axis near Paris, in Lambert-93 coordinates, with no geographic CRS."""
    if dimension == 2:
        return GeodeLightRegularGrid2D(
            og.LightRegularGrid2D(og.Point2D([651000.0, 6862000.0]), [2, 2], [1.0, 1.0])
        )
    return GeodeLightRegularGrid3D(
        og.LightRegularGrid3D(og.Point3D([651000.0, 6862000.0, 0.0]), [2, 2, 2], [1.0, 1.0, 1.0])
    )


def assign_grid_crs(
    grid: GeodeLightRegularGrid2D | GeodeLightRegularGrid3D,
    info: og_geosciences.GeographicCoordinateSystemInfo,
) -> None:
    if isinstance(grid, GeodeLightRegularGrid2D):
        og_geosciences.assign_light_regular_grid_geographic_coordinate_system_info2D(
            grid.light_regular_grid, info.authority_code(), info
        )
    else:
        og_geosciences.assign_light_regular_grid_geographic_coordinate_system_info3D(
            grid.light_regular_grid, info.authority_code(), info
        )


def delete_active_grid_crs(grid: GeodeLightRegularGrid2D | GeodeLightRegularGrid3D) -> None:
    """Leave the grid without active grid CRS."""
    manager = grid.light_regular_grid.grid_coordinate_reference_system_manager()
    name = manager.active_coordinate_reference_system_name()
    if isinstance(grid, GeodeLightRegularGrid2D):
        og.GridCoordinateReferenceSystemManagerBuilder2D(
            grid.light_regular_grid
        ).delete_coordinate_reference_system(name)
    else:
        og.GridCoordinateReferenceSystemManagerBuilder3D(
            grid.light_regular_grid
        ).delete_coordinate_reference_system(name)


def grid_origin(client: FlaskClient, data_id: str) -> list[float]:
    """The origin of the stored grid, in its active grid CRS."""
    with client.application.app_context():
        geode_object = geode_functions.load_geode_object(data_id)
    assert isinstance(geode_object, GeodeLightRegularGrid3D)
    origin = geode_object.light_regular_grid.grid_coordinate_system().origin()
    return [origin.value(0), origin.value(1), origin.value(2)]
