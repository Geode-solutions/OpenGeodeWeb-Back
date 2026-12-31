"""The CRS whose area of use contains the coordinates of some data."""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back.crs.crs_area import lands_in_area, used_in_area
from opengeodeweb_back.crs.crs_functions import xy_bounds

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject
    from opengeodeweb_back.schema_types import GeographicArea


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


def fitting_crs_in_area(
    geode_objects: Iterable[CrsGeodeObject],
    fitting: Sequence[og_geosciences.GeographicCoordinateSystemInfo],
    area: GeographicArea,
) -> Sequence[og_geosciences.GeographicCoordinateSystemInfo]:
    """The fitting CRS placing every data in the area, in the same order. All when none does."""
    bounds = [xy_bounds(geode_object) for geode_object in geode_objects]
    in_area = [
        info
        for info in fitting
        # Converting is slow: only for the CRS used in the area
        if used_in_area(info, area)
        and all(extent is not None and lands_in_area(extent, info, area) for extent in bounds)
    ]
    return in_area or fitting
