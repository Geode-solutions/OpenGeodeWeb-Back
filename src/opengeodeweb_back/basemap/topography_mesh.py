from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_mesh import convert_from_web_mercator
from opengeodeweb_back.basemap.topography_sources import NoTopographyError
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)

if TYPE_CHECKING:
    import numpy.typing as npt
    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.basemap.topography_sources import HeightGrid


# Metres a conversion may move a height by: some CRS do, slightly
HEIGHT_TOLERANCE = 1.0


class HeightsChangedError(Exception):
    """The Z of the CRS is not the supplied height."""


def _looks_down(points: npt.NDArray[np.float64], triangles: npt.NDArray[np.int64]) -> bool:
    """Whether the triangles are clockwise in XY, from the sum of their signed areas."""
    first, second, third = (points[triangles[:, corner], :2] for corner in range(3))
    u, v = second - first, third - first
    return bool(np.sum(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]) < 0)


def build_topography(
    grid: HeightGrid, crs: og_geosciences.GeographicCoordinateSystemInfo
) -> GeodeTriangulatedSurface3D:
    """Surface through the heights, in crs, with a hole where a height is missing.

    Raises NoTopographyError when the heights are too sparse for any triangle, and
    HeightsChangedError when crs does not keep the heights.
    """
    present = ~np.isnan(grid.heights)
    # Squares between four neighbouring cell centres, by their north-west corner
    squares = present[:-1, :-1] & present[:-1, 1:] & present[1:, :-1] & present[1:, 1:]
    if not squares.any():
        msg = "Too few heights in this area for a surface"
        raise NoTopographyError(msg)
    # Only the corners of the squares: no vertex is left without a triangle
    used = np.zeros_like(present)
    used[:-1, :-1] |= squares
    used[:-1, 1:] |= squares
    used[1:, :-1] |= squares
    used[1:, 1:] |= squares
    vertices = np.zeros(used.shape, dtype=np.int64)
    vertices[used] = np.arange(np.count_nonzero(used))

    x_min, y_min, x_max, y_max = grid.bounds_3857
    rows, columns = np.nonzero(used)
    nb_rows, nb_columns = used.shape
    points = np.column_stack(
        (
            x_min + (columns + 0.5) * (x_max - x_min) / nb_columns,
            # The north row first
            y_max - (rows + 0.5) * (y_max - y_min) / nb_rows,
            grid.heights[used],
        )
    )
    north_west, north_east = vertices[:-1, :-1][squares], vertices[:-1, 1:][squares]
    south_west, south_east = vertices[1:, :-1][squares], vertices[1:, 1:][squares]
    # Counterclockwise seen from above, in Web Mercator
    triangles = np.column_stack(
        (south_west, south_east, north_east, south_west, north_east, north_west)
    ).reshape(-1, 3)

    surface = GeodeTriangulatedSurface3D()
    builder = surface.builder()
    builder.set_name(f"Topography ({grid.name})")
    builder.create_points(points)
    convert_from_web_mercator(surface, crs)
    converted = surface.triangulated_surface.points_array()
    if np.abs(converted[:, 2] - points[:, 2]).max() > HEIGHT_TOLERANCE:
        msg = f"The CRS {crs.authority_code()} does not keep the heights"
        raise HeightsChangedError(msg)
    # Axes running south or west may mirror the triangles: the normals must still look up
    if _looks_down(converted, triangles):
        triangles = triangles[:, ::-1]
    builder.create_triangles(triangles)
    builder.compute_polygon_adjacencies()
    return surface
