from __future__ import annotations

# Standard library imports
import contextlib
import functools
import logging
import math
import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Third party imports
import numpy as np
import opengeode as og
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.background_save import wait_saved
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.geode_objects.crs_coordinates import (
    crs_manager_of_dimension,
    manager_dimension,
)
from opengeodeweb_back.geode_objects.geode_brep import GeodeBRep
from opengeodeweb_back.geode_objects.geode_edged_curve2d import GeodeEdgedCurve2D
from opengeodeweb_back.geode_objects.geode_edged_curve3d import GeodeEdgedCurve3D
from opengeodeweb_back.geode_objects.geode_light_regular_grid2d import GeodeLightRegularGrid2D
from opengeodeweb_back.geode_objects.geode_light_regular_grid3d import GeodeLightRegularGrid3D
from opengeodeweb_back.geode_objects.geode_point_set2d import GeodePointSet2D
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D
from opengeodeweb_back.geode_objects.geode_section import GeodeSection
from opengeodeweb_back.geode_objects.geode_solid_mesh3d import GeodeSolidMesh3D
from opengeodeweb_back.geode_objects.geode_surface_mesh2d import GeodeSurfaceMesh2D
from opengeodeweb_back.geode_objects.geode_surface_mesh3d import GeodeSurfaceMesh3D
from opengeodeweb_back.geode_objects.geode_wire import GeodeWire

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import numpy.typing as npt
    from opengeodeweb_microservice.database.data import Data

    from opengeodeweb_back.geode_objects.crs_coordinates import CrsManager, Mesh, WireMesh
    from opengeodeweb_back.geode_objects.geode_object import GeodeObject

logger = logging.getLogger(__name__)


ORIGINAL_CRS = "points"
# Georeferenced coordinates are 2D or 3D, but CRS managers are typed for any dimension
Point = og.Point1D | og.Point2D | og.Point3D
Crs = (
    og.CoordinateReferenceSystem1D | og.CoordinateReferenceSystem2D | og.CoordinateReferenceSystem3D
)
# OpenGeode orders EPSG:4326 coordinates as (longitude, latitude), the usual GIS order
WGS84 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4326", "WGS 84")
WEB_MERCATOR = og_geosciences.GeographicCoordinateSystemInfo(
    "EPSG", "3857", "WGS 84 / Pseudo-Mercator"
)
MAX_LATITUDE = 90.0
MAX_LONGITUDE = 180.0
FULL_TURN = 360.0

# TEMPORARY workaround, to remove once OpenGeode sets it itself (and ships a PyInstaller hook):
# PROJ looks for its database next to the loaded libproj, which packaged apps (PyInstaller)
# Load from elsewhere, so point it to the one opengeode ships
os.environ.setdefault("PROJ_DATA", str(Path(og.__file__).parent / "share" / "proj"))

CRS_GEODE_OBJECTS = (
    GeodeBRep,
    GeodeSection,
    GeodePointSet2D,
    GeodePointSet3D,
    GeodeEdgedCurve2D,
    GeodeEdgedCurve3D,
    GeodeSurfaceMesh2D,
    GeodeSurfaceMesh3D,
    GeodeSolidMesh3D,
    # GeodeWell is a GeodeWire
    GeodeWire,
)

CrsGeodeObject = (
    GeodeBRep
    | GeodeSection
    | GeodePointSet2D
    | GeodePointSet3D
    | GeodeEdgedCurve2D
    | GeodeEdgedCurve3D
    | GeodeSurfaceMesh2D
    | GeodeSurfaceMesh3D
    | GeodeSolidMesh3D
    | GeodeWire
)

# Light regular grids hold their CRS in a grid CRS manager, not in a mesh CRS manager.
# Their CRS is read and converted, but cannot be assigned: a grid CRS is set by its file
GRID_GEODE_OBJECTS = (GeodeLightRegularGrid2D, GeodeLightRegularGrid3D)

GridGeodeObject = GeodeLightRegularGrid2D | GeodeLightRegularGrid3D

# Data a CRS conversion can move
ConvertibleGeodeObject = CrsGeodeObject | GridGeodeObject


@functools.cache
def geographic_coordinate_systems(
    is_3d: bool,  # noqa: FBT001 positional so the cache key stays simple
) -> dict[str, og_geosciences.GeographicCoordinateSystemInfo]:
    """Known geographic CRS by "AUTHORITY:CODE", built once: the list has thousands of entries."""
    infos = (
        og_geosciences.GeographicCoordinateSystem3D.geographic_coordinate_systems()
        if is_3d
        else og_geosciences.GeographicCoordinateSystem2D.geographic_coordinate_systems()
    )
    # A height-only CRS cannot place X and Y: converting them fails afterwards
    vertical = vertical_coordinate_systems()
    return {info.authority_code(): info for info in infos if info.authority_code() not in vertical}


def known_geographic_info(
    geode_object: ConvertibleGeodeObject, authority: str, code: str
) -> og_geosciences.GeographicCoordinateSystemInfo | None:
    """The listed CRS for authority:code, None when PROJ does not know it."""
    return geographic_coordinate_systems(geode_object.is_3d()).get(f"{authority}:{code}")


def geographic_info(
    crs_manager: (og.CoordinateReferenceSystemManager2D | og.CoordinateReferenceSystemManager3D),
) -> og_geosciences.GeographicCoordinateSystemInfo | None:
    return crs_geographic_info(crs_manager.active_coordinate_reference_system())


def crs_geographic_info(
    crs: Crs | og.GridCoordinateReferenceSystem2D | og.GridCoordinateReferenceSystem3D,
) -> og_geosciences.GeographicCoordinateSystemInfo | None:
    """The geographic info of any CRS, of a mesh or of a grid, None when it is not geographic."""
    if isinstance(
        crs,
        og_geosciences.GeographicCoordinateSystem2D
        | og_geosciences.GeographicCoordinateSystem3D
        | og_geosciences.GeographicGridCoordinateSystem2D
        | og_geosciences.GeographicGridCoordinateSystem3D,
    ):
        return crs.info()
    return None


def grid_geographic_info(
    grid: GridGeodeObject,
) -> og_geosciences.GeographicCoordinateSystemInfo | None:
    """The geographic info of the active grid CRS, None when none is active or not geographic."""
    manager = grid.grid_crs_manager()
    # Deleting the active grid CRS leaves none active: reading it would raise
    if not manager.active_coordinate_reference_system_name():
        return None
    return crs_geographic_info(manager.active_coordinate_reference_system())


def _active_geographic_info(
    geode_object: GeodeObject,
) -> og_geosciences.GeographicCoordinateSystemInfo | None:
    if isinstance(geode_object, GRID_GEODE_OBJECTS):
        return grid_geographic_info(geode_object)
    if isinstance(geode_object, CRS_GEODE_OBJECTS):
        return geographic_info(geode_object.crs_manager())
    return None


def active_crs(geode_object: GeodeObject) -> dict[str, str] | None:
    """{authority, code, name} of the active geographic CRS, None otherwise."""
    try:
        info = _active_geographic_info(geode_object)
    except (CrsError, ValueError, RuntimeError) as error:
        # The CRS is extra information: a data with 1D CRSs only, a model without component
        # mesh, or a CRS the geosciences library cannot read, must not fail the data response
        logger.warning("Cannot read the active CRS: %s", error)
        return None
    if info is None:
        return None
    return {"authority": info.authority, "code": info.code, "name": info.name}


def convert_xy_corners(
    bounds: tuple[float, float, float, float],
    source: og_geosciences.GeographicCoordinateSystemInfo,
    target: og_geosciences.GeographicCoordinateSystemInfo,
) -> list[tuple[float, float]]:
    """The four corners of bounds, given in source, converted to target.

    Raises RuntimeError when PROJ rejects coordinates outside either CRS domain.
    """
    x_min, y_min, x_max, y_max = bounds
    corners = GeodePointSet3D()
    builder = corners.builder()
    for x, y in ((x_min, y_min), (x_max, y_min), (x_min, y_max), (x_max, y_max)):
        builder.create_point(og.Point3D([x, y, 0.0]))
    corners.assign_crs(source.authority_code(), source)
    # Assigning then converting to the same CRS name is rejected by OpenGeode
    if source.authority_code() != target.authority_code():
        corners.convert_crs(target.authority_code(), target)
    points = (corners.point_set.point(index) for index in range(4))
    return [(point.value(0), point.value(1)) for point in points]


def convert_xy(
    xy: npt.NDArray[np.float64],
    source: og_geosciences.GeographicCoordinateSystemInfo,
    target: og_geosciences.GeographicCoordinateSystemInfo,
) -> npt.NDArray[np.float64]:
    """Many positions, one (x, y) per row, given in source and converted to target.

    The two CRS must differ. Raises RuntimeError as convert_xy_corners.
    """
    positions = GeodePointSet3D()
    positions.builder().create_points(np.column_stack((xy, np.zeros(len(xy)))))
    positions.assign_crs(source.authority_code(), source)
    positions.convert_crs(target.authority_code(), target)
    return positions.point_set.points_array()[:, :2]


# Extents (south, north, west, east) PROJ declares for every CRS
AREAS_OF_USE_QUERY = """
SELECT usage.object_auth_name, usage.object_code,
extent.south_lat, extent.north_lat, extent.west_lon, extent.east_lon
FROM usage JOIN extent
ON extent.auth_name = usage.extent_auth_name AND extent.code = usage.extent_code
WHERE usage.object_table_name IN ('projected_crs', 'geodetic_crs', 'compound_crs')
"""


def _query_proj_database(query: str) -> list[tuple[Any, ...]] | None:
    """Rows from the PROJ database opengeode ships, None when it cannot be read.

    The bindings do not expose this information.
    """
    database = (Path(os.environ["PROJ_DATA"]) / "proj.db").resolve()
    try:
        with contextlib.closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as connection:
            rows: list[tuple[Any, ...]] = connection.execute(query).fetchall()
    except sqlite3.Error as error:
        logger.warning("Cannot read the PROJ database: %s", error)
        return None
    return rows


@functools.cache
def _areas_of_use() -> dict[tuple[str, str], list[tuple[float, float, float, float]]]:
    """Extents by (authority, code), read at once: a query per CRS opens the database each time."""
    areas: dict[tuple[str, str], list[tuple[float, float, float, float]]] = {}
    for authority, code, *extent in _query_proj_database(AREAS_OF_USE_QUERY) or []:
        # Some extents of proj.db have no bounds: they say nothing about where the CRS is used
        if None not in extent:
            south, north, west, east = map(float, extent)
            areas.setdefault((authority, str(code)), []).append((south, north, west, east))
    return areas


def area_of_use(authority: str, code: str) -> list[tuple[float, float, float, float]]:
    """Extents where PROJ declares the CRS usable, empty when unknown."""
    return _areas_of_use().get((authority, code), [])


@functools.cache
def vertical_coordinate_systems() -> frozenset[str]:
    """Height or depth only CRS PROJ knows, as "AUTHORITY:CODE"."""
    rows = _query_proj_database("SELECT auth_name, code FROM vertical_crs") or []
    return frozenset(f"{authority}:{code}" for authority, code in rows)


@functools.cache
def geocentric_coordinate_systems() -> frozenset[str]:
    """CRS PROJ knows whose X, Y, Z start at the centre of the Earth, as "AUTHORITY:CODE"."""
    rows = (
        _query_proj_database("SELECT auth_name, code FROM geodetic_crs WHERE type = 'geocentric'")
        or []
    )
    return frozenset(f"{authority}:{code}" for authority, code in rows)


def longitude_width(west: float, east: float) -> float:
    """Degrees from west to east, going eastward: west > east crosses the antimeridian."""
    return east - west if west <= east else east - west + FULL_TURN


def overlaps(
    latitudes: tuple[float, float],
    longitudes: tuple[float, float],
    area: tuple[float, float, float, float],
) -> bool:
    """Whether two extents meet, each one possibly crossing the antimeridian."""
    south, north, west, east = area
    if latitudes[1] < south or latitudes[0] > north:
        return False
    # On a circle, two arcs meet when one starts within the other
    start, end = longitudes
    return (west - start) % FULL_TURN <= longitude_width(start, end) or (
        start - west
    ) % FULL_TURN <= longitude_width(west, east)


def georeferenced_managers(geode_object: CrsGeodeObject) -> list[CrsManager]:
    """The CRS manager of every mesh in the dimension a georeferencing changes, as crs_manager.

    Meshes without a CRS of that dimension, like the corners of a wire, are left out.
    """
    dimension = manager_dimension(geode_object.crs_manager())
    managers = (crs_manager_of_dimension(mesh, dimension) for mesh in geode_object.crs_meshes())
    return [manager for manager in managers if manager.nb_coordinate_reference_systems() > 0]


def georeferences_the_points(geode_object: CrsGeodeObject) -> bool:
    """Whether georeferencing changes the CRS of the points, not one stored beside them.

    The viewables are written in the points, with the other CRSs as named arrays.
    """
    dimension = manager_dimension(geode_object.crs_manager())
    return all(
        manager_dimension(mesh.main_coordinate_reference_system_manager()) == dimension
        for mesh in geode_object.crs_meshes()
    )


def _extent_points(geode_object: CrsGeodeObject) -> Sequence[Point]:
    """Points with the same XY extent as the data, in the CRS a georeferencing changes."""
    # Empty meshes, like blocks of a model built from surfaces, have no bounding box
    meshes = [mesh for mesh in geode_object.crs_meshes() if mesh.nb_vertices() > 0]
    if georeferences_the_points(geode_object):
        boxes = [mesh.bounding_box() for mesh in meshes]
        return [point for box in boxes for point in (box.min(), box.max())]
    points: list[Point] = []
    dimension = manager_dimension(geode_object.crs_manager())
    for mesh in meshes:
        manager = crs_manager_of_dimension(mesh, dimension)
        if manager.nb_coordinate_reference_systems() > 0:
            crs = manager.active_coordinate_reference_system()
            points.extend(crs.point(vertex) for vertex in range(mesh.nb_vertices()))
    return points


def xy_bounds(geode_object: CrsGeodeObject) -> tuple[float, float, float, float] | None:
    """(x_min, y_min, x_max, y_max) of the data in the CRS a georeferencing changes.

    None without any finite coordinate.
    """
    points = _extent_points(geode_object)
    if not points:
        return None
    bounds = (
        min(point.value(0) for point in points),
        min(point.value(1) for point in points),
        max(point.value(0) for point in points),
        max(point.value(1) for point in points),
    )
    return bounds if all(math.isfinite(value) for value in bounds) else None


def coordinates_implausible(
    geode_object: CrsGeodeObject, info: og_geosciences.GeographicCoordinateSystemInfo
) -> bool:
    """Whether the data XY extent, read in info, misses the area where info is used."""
    bounds = xy_bounds(geode_object)
    if bounds is None:
        return True
    try:
        corners = convert_xy_corners(bounds, info, WGS84)
    except RuntimeError:
        return True
    longitudes = [longitude for longitude, _ in corners]
    latitudes = [latitude for _, latitude in corners]
    # Written as "not within" so NaN counts as outside
    if not all(abs(value) <= MAX_LATITUDE for value in latitudes) or not all(
        abs(value) <= MAX_LONGITUDE for value in longitudes
    ):
        return True
    areas = area_of_use(info.authority, info.code)
    if not areas:
        return False
    latitude_range = (min(latitudes), max(latitudes))
    longitude_range = (min(longitudes), max(longitudes))
    # Partial overlap is enough: models often go a little beyond the declared area
    return not any(overlaps(latitude_range, longitude_range, area) for area in areas)


# Frames are fitted on a sample of the vertices: large meshes would be slow to scan in Python
MAX_FRAME_VERTICES = 10_000
MIN_FRAME_POINTS = 3


def _xy(crs: Crs, vertex: int) -> list[float]:
    point = crs.point(vertex)
    return [point.value(0), point.value(1)]


def _cross(origin: list[float], first: list[float], second: list[float]) -> float:
    return (first[0] - origin[0]) * (second[1] - origin[1]) - (first[1] - origin[1]) * (
        second[0] - origin[0]
    )


def _frames(
    mesh: Mesh | WireMesh, crs_manager: CrsManager
) -> tuple[og.CoordinateSystem2D, og.CoordinateSystem2D] | None:
    """The same three vertices as frames in the active and in the original CRS."""
    nb_vertices = mesh.nb_vertices()
    if nb_vertices < MIN_FRAME_POINTS or not crs_manager.coordinate_reference_system_exists(
        ORIGINAL_CRS
    ):
        return None
    active = crs_manager.active_coordinate_reference_system()
    original = crs_manager.find_coordinate_reference_system(ORIGINAL_CRS)
    vertices = range(0, nb_vertices, max(1, nb_vertices // MAX_FRAME_VERTICES))
    points = {vertex: _xy(active, vertex) for vertex in vertices}
    origin = points[0]
    # The farthest vertex, then the one spanning the largest triangle: the best conditioned frame
    first = max(
        vertices,
        key=lambda vertex: math.dist(origin, points[vertex]),
    )
    second = max(
        vertices,
        key=lambda vertex: abs(_cross(origin, points[first], points[vertex])),
    )
    span = math.dist(origin, points[first]) ** 2
    if span == 0 or abs(_cross(origin, points[first], points[second])) <= span * 1e-9:
        return None

    def frame(crs: Crs) -> og.CoordinateSystem2D:
        return og.CoordinateSystem2D(
            og.Point2D(_xy(crs, 0)),
            [og.Point2D(_xy(crs, first)), og.Point2D(_xy(crs, second))],
        )

    return frame(active), frame(original)


def _active_and_original_frames(
    geode_object: CrsGeodeObject,
) -> tuple[og.CoordinateSystem2D, og.CoordinateSystem2D] | None:
    for mesh, crs_manager in zip(
        geode_object.crs_meshes(), georeferenced_managers(geode_object), strict=True
    ):
        frames = _frames(mesh, crs_manager)
        if frames is not None:
            return frames
    return None


def original_coordinates(
    geode_object: CrsGeodeObject, points: list[og.Point2D]
) -> list[og.Point2D] | None:
    """Points given in the active CRS, expressed in the original coordinates.

    An alignment is affine: three vertices known in both CRS invert it (approximately when the
    data was converted since). None when no mesh has three non-colinear vertices.
    """
    frames = _active_and_original_frames(geode_object)
    if frames is None:
        return None
    active, original = frames
    return [original.global_coordinates(active.coordinates(point)) for point in points]


def active_coordinates(
    geode_object: CrsGeodeObject, points: list[og.Point2D]
) -> list[og.Point2D] | None:
    """The inverse of `original_coordinates`."""
    frames = _active_and_original_frames(geode_object)
    if frames is None:
        return None
    active, original = frames
    return [active.global_coordinates(original.coordinates(point)) for point in points]


def coordinate_system(points: list[og.Point2D]) -> og.CoordinateSystem2D:
    origin, first, second = points
    return og.CoordinateSystem2D(origin, [first, second])


def _load_object(data_id: str) -> tuple[Data, GeodeObject]:
    data = geode_functions.get_data_info(data_id)
    wait_saved("save_native", data_id)
    geode_object = geode_functions.geode_object_from_string(data.geode_object_type).load_one(
        geode_functions.data_file_path(data_id, data.native_file)
    )
    return data, geode_object


def _unsupported(data_id: str) -> CrsError:
    return CrsError(f"{data_id} does not support coordinate reference systems")


def load_crs_object(data_id: str) -> tuple[Data, CrsGeodeObject]:
    data, geode_object = _load_object(data_id)
    if not isinstance(geode_object, CRS_GEODE_OBJECTS):
        raise _unsupported(data_id)
    return data, geode_object


def load_convertible_object(data_id: str) -> tuple[Data, ConvertibleGeodeObject]:
    """The data, which may also be a grid: grids support CRS conversion only."""
    data, geode_object = _load_object(data_id)
    if not isinstance(geode_object, (*CRS_GEODE_OBJECTS, *GRID_GEODE_OBJECTS)):
        raise _unsupported(data_id)
    return data, geode_object


def supports_crs(data_id: str) -> bool:
    """Whether the data type can be assigned a CRS, read from its type without loading the data."""
    data = geode_functions.get_data_info(data_id)
    return issubclass(
        geode_functions.geode_object_from_string(data.geode_object_type), CRS_GEODE_OBJECTS
    )


def check_not_linked_to_itself(data_id: str, linked_ids: list[str]) -> None:
    if data_id in linked_ids:
        msg = "The data cannot also be linked to itself"
        raise CrsError(msg)


def georeferenceable(geode_object: CrsGeodeObject) -> bool:
    """Whether the data has a 2D or 3D CRS: a data with 1D CRSs only cannot be georeferenced."""
    try:
        geode_object.crs_manager()
    except CrsError:
        return False
    return True


def linked_objects[LoadedObject: GeodeObject](
    data_id: str,
    linked_ids: list[str] | None,
    load: Callable[[str], tuple[Data, LoadedObject]],
) -> list[tuple[str, Data, LoadedObject]]:
    """Data sharing the change of the main one, all loaded before any file is written."""
    linked_ids = linked_ids or []
    check_not_linked_to_itself(data_id, linked_ids)
    return [(linked_id, *load(linked_id)) for linked_id in linked_ids]


def known_info(
    geode_object: ConvertibleGeodeObject, authority: str, code: str
) -> og_geosciences.GeographicCoordinateSystemInfo:
    # PROJ crashes the process on an unknown CRS: only accept listed ones, with their own name
    info = known_geographic_info(geode_object, authority, code)
    if info is None:
        msg = f"Unknown CRS {authority}:{code}"
        raise CrsError(msg)
    return info
