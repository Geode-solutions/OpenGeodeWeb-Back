"""The CRS whose area of use contains the coordinates of some data."""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back.crs.crs_functions import xy_bounds

if TYPE_CHECKING:
    from collections.abc import Iterable

    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject


def fitting_crs(geode_objects: Iterable[CrsGeodeObject]) -> list[str]:
    """CRS, as "AUTHORITY:CODE", fitting the extent of every data, smallest area of use first."""
    extents = []
    for geode_object in geode_objects:
        bounds = xy_bounds(geode_object)
        # Data without any finite coordinate fit no CRS
        if bounds is None:
            return []
        x_min, y_min, x_max, y_max = bounds
        extent = og.BoundingBox2D()
        extent.add_point(og.Point2D([x_min, y_min]))
        extent.add_point(og.Point2D([x_max, y_max]))
        extents.append(extent)
    # OpenGeode computes the areas of use once per process, on the first call
    infos = og_geosciences.GeographicCoordinateSystemInfo.fitting_geographic_coordinate_systems(
        extents
    )
    return [info.authority_code() for info in infos]
