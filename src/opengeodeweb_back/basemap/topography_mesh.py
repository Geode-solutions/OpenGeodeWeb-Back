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
    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.basemap.topography_sources import HeightGrid


def build_topography(
    grid: HeightGrid, crs: og_geosciences.GeographicCoordinateSystemInfo
) -> GeodeTriangulatedSurface3D:
    """Surface through the heights, in crs, with a hole where a height is missing.

    Raises NoTopographyError when the heights are too sparse for any triangle.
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
    # Counterclockwise seen from above: the normals look up
    triangles = np.column_stack(
        (south_west, south_east, north_east, south_west, north_east, north_west)
    ).reshape(-1, 3)

    surface = GeodeTriangulatedSurface3D()
    builder = surface.builder()
    builder.set_name(f"Topography ({grid.name})")
    builder.create_points(points)
    builder.create_triangles(triangles)
    builder.compute_polygon_adjacencies()
    convert_from_web_mercator(surface, crs)
    return surface
