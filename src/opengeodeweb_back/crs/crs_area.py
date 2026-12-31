"""A geographic area chosen by the user: its local CRS, its bounds, and what lands in it."""

from __future__ import annotations

# Standard library imports
import math
from typing import TYPE_CHECKING

# Local application imports
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import (
    FULL_TURN,
    MAX_LONGITUDE,
    WGS84,
    area_of_use,
    convert_xy_corners,
    known_info,
    longitude_width,
    overlaps,
)
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D

if TYPE_CHECKING:
    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.schema_types import GeographicArea

UTM_ZONE_WIDTH = 6
UTM_ZONES = 60
# The user framed the area by eye: data landing up to half its size away is accepted
MARGIN_RATIO = 0.5
# Distortion makes the two halves of an area differ, but not that much
MAX_HALVES_RATIO = 3.0
# Metres or degrees: bounds closer than that only differ by the rounding of the conversion
MIN_SIZE = 1e-6


def known_crs(authority: str, code: str) -> og_geosciences.GeographicCoordinateSystemInfo:
    """The listed CRS for authority:code. Raises CrsError when PROJ does not know it."""
    return known_info(GeodePointSet3D(), authority, code)


def utm_crs(area: GeographicArea) -> og_geosciences.GeographicCoordinateSystemInfo:
    """The WGS 84 UTM zone of the centre of the area."""
    longitude = area.west + longitude_width(area.west, area.east) / 2
    # Longitude 180 is in zone 1, like -180
    zone = int((longitude + MAX_LONGITUDE) // UTM_ZONE_WIDTH) % UTM_ZONES + 1
    hemisphere = "326" if area.south + area.north >= 0 else "327"
    return known_crs("EPSG", f"{hemisphere}{zone:02}")


def _cut_in_two(area: GeographicArea, info: og_geosciences.GeographicCoordinateSystemInfo) -> bool:
    """Whether the west and east sides of the area are not on each side of its centre in info.

    A CRS is cut along a meridian: the two sides of an area over it land far from each other.
    Distances are compared, not x: some CRSs have axes going west or south.
    """
    latitude = (area.south + area.north) / 2
    longitude = area.west + longitude_width(area.west, area.east) / 2
    if longitude > MAX_LONGITUDE:
        longitude -= FULL_TURN
    west, center, *_ = convert_xy_corners((area.west, latitude, longitude, latitude), WGS84, info)
    _, east, *_ = convert_xy_corners((longitude, latitude, area.east, latitude), WGS84, info)
    halves = (math.dist(west, center), math.dist(center, east))
    return max(halves) > min(math.dist(west, east), MAX_HALVES_RATIO * min(halves))


def area_bounds(
    area: GeographicArea, info: og_geosciences.GeographicCoordinateSystemInfo
) -> tuple[float, float, float, float]:
    """(x_min, y_min, x_max, y_max) of the four corners of the area in info.

    Raises CrsError when info cannot represent the area in one piece.
    """
    message = f"{info.authority_code()} cannot represent the area"
    try:
        corners = convert_xy_corners((area.west, area.south, area.east, area.north), WGS84, info)
        cut = _cut_in_two(area, info)
    except RuntimeError as error:  # PROJ rejects coordinates outside the CRS domain
        raise CrsError(message) from error
    xs = [x for x, _ in corners]
    ys = [y for _, y in corners]
    bounds = (min(xs), min(ys), max(xs), max(ys))
    x_min, y_min, x_max, y_max = bounds
    if (
        cut
        or not all(math.isfinite(value) for value in (*xs, *ys))
        or min(x_max - x_min, y_max - y_min) < MIN_SIZE
    ):
        raise CrsError(message)
    return bounds


def used_in_area(info: og_geosciences.GeographicCoordinateSystemInfo, area: GeographicArea) -> bool:
    """Whether PROJ declares the CRS usable in a part of the area, or does not say where it is."""
    declared = area_of_use(info.authority, info.code)
    return not declared or any(
        overlaps((area.south, area.north), (area.west, area.east), extent) for extent in declared
    )


def lands_in_area(
    bounds: tuple[float, float, float, float],
    info: og_geosciences.GeographicCoordinateSystemInfo,
    area: GeographicArea,
) -> bool:
    """Whether the bounds, read in info, overlap the area grown by its margin."""
    try:
        corners = convert_xy_corners(bounds, info, WGS84)
    except RuntimeError:
        return False
    if not all(math.isfinite(value) for corner in corners for value in corner):
        return False
    longitudes = [longitude for longitude, _ in corners]
    latitudes = [latitude for _, latitude in corners]
    if max(longitudes) - min(longitudes) > MAX_LONGITUDE:
        # On both sides of the antimeridian: from 0 to 360 the longitudes are continuous there
        longitudes = [longitude % FULL_TURN for longitude in longitudes]
    width = longitude_width(area.west, area.east)
    x_margin = width * MARGIN_RATIO
    y_margin = (area.north - area.south) * MARGIN_RATIO
    return overlaps(
        (min(latitudes), max(latitudes)),
        (min(longitudes), max(longitudes)),
        (
            area.south - y_margin,
            area.north + y_margin,
            area.west - x_margin,
            area.west + width + x_margin,
        ),
    )
