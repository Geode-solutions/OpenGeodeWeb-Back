from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import flask
import opengeode
import opengeode_geosciences

# Local application imports
from opengeodeweb_back import utils_functions
from opengeodeweb_back.crs import crs_assignment
from opengeodeweb_back.crs.crs_functions import CrsError
from opengeodeweb_back.geode_objects.geode_edged_curve3d import GeodeEdgedCurve3D
from opengeodeweb_back.geode_objects.geode_horizon_stack3d import GeodeHorizonStack3D
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D
from opengeodeweb_back.geode_objects.geode_polygonal_surface3d import (
    GeodePolygonalSurface3D,
)
from opengeodeweb_back.routes.create import schemas
from opengeodeweb_back.typed_route import typed_route

if TYPE_CHECKING:
    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject
    from opengeodeweb_back.schema_types import CRS

routes = flask.Blueprint("create", __name__, url_prefix="/create")


def _assign_crs(geode_object: CrsGeodeObject, crs: CRS | None) -> None:
    # The points are given in this CRS: it is assigned as is, plausible or not
    if crs is None:
        return
    try:
        crs_assignment.assign(geode_object, crs.authority, crs.code)
    except CrsError as error:
        flask.abort(400, str(error))


@typed_route(routes, schemas.point_set_route)
def point_set(params: schemas.PointSet) -> schemas.PointSetResponse:

    pointset = GeodePointSet3D()
    builder = pointset.builder()
    builder.set_name(params.name)
    for point in params.points:
        builder.create_point(opengeode.Point3D([point.x, point.y, point.z]))
    _assign_crs(pointset, params.crs)

    return schemas.PointSetResponse.from_dict(utils_functions.generate_files_from_object(pointset))


@typed_route(routes, schemas.edged_curve_route)
def edged_curve(params: schemas.EdgedCurve) -> schemas.EdgedCurveResponse:
    """Endpoint to create an edged curve in 3D space."""
    edged_curve_obj = GeodeEdgedCurve3D()
    builder = edged_curve_obj.builder()
    builder.set_name(params.name)
    for point in params.points:
        builder.create_point(opengeode.Point3D([point.x, point.y, point.z]))

    for edge in params.edges:
        builder.create_edge_with_vertices(edge[0], edge[1])

    _assign_crs(edged_curve_obj, params.crs)

    return schemas.EdgedCurveResponse.from_dict(
        utils_functions.generate_files_from_object(edged_curve_obj)
    )


@typed_route(routes, schemas.polygonal_surface_route)
def polygonal_surface(
    params: schemas.PolygonalSurface,
) -> schemas.PolygonalSurfaceResponse:
    """Endpoint to create a polygonal surface in 3D space."""
    polygonal_surface_obj = GeodePolygonalSurface3D()
    builder = polygonal_surface_obj.builder()
    builder.set_name(params.name)
    for point in params.points:
        builder.create_point(opengeode.Point3D([point.x, point.y, point.z]))

    for polygon in params.polygons:
        builder.create_polygon(polygon)

    builder.compute_polygon_adjacencies()

    _assign_crs(polygonal_surface_obj, params.crs)

    return schemas.PolygonalSurfaceResponse.from_dict(
        utils_functions.generate_files_from_object(polygonal_surface_obj)
    )


@typed_route(routes, schemas.horizon_stack_route)
def horizon_stack(params: schemas.HorizonStack) -> schemas.HorizonStackResponse:
    """Endpoint to create a horizon stack from its horizon and unit names, top to bottom."""
    if len(params.unit_names) not in (0, len(params.horizons) + 1):
        flask.abort(
            400,
            f"Expected {len(params.horizons) + 1} unit names for {len(params.horizons)} horizons,"
            f" got {len(params.unit_names)}",
        )
    horizon_stack_obj = GeodeHorizonStack3D(
        opengeode_geosciences.horizons_stack_from_top_to_bottom_names3D(
            params.horizons, params.unit_names
        )
    )
    horizon_stack_obj.builder().set_name(params.name)
    return schemas.HorizonStackResponse.from_dict(
        utils_functions.generate_files_from_object(horizon_stack_obj)
    )
