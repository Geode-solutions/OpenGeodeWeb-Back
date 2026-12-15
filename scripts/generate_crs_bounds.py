# ruff: noqa: INP001 (a script, not a package)
"""Write crs_bounds.json: the area of use of each CRS, converted into the CRS itself.

Takes about three minutes, too long for a request. Run it again when OpenGeode ships another PROJ
database (a test tells): python scripts/generate_crs_bounds.py
"""

from __future__ import annotations

# Standard library imports
import json
import math
from typing import TYPE_CHECKING

# Third party imports
import opengeode as og

# Local application imports
from opengeodeweb_back.crs.crs_fitting import CRS_BOUNDS_PATH, horizontal_coordinate_systems
from opengeodeweb_back.crs.crs_functions import WGS84, area_of_use, geographic_coordinate_systems
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D

if TYPE_CHECKING:
    import opengeode_geosciences as og_geosciences

    Box = tuple[float, float, float, float]

# Projected areas have curved sides: their corners alone would miss a part of the area
STEPS = 10
# At 180 degrees, a datum shift may move a point to the other side of the world
LONGITUDE_LIMIT = 179.999
SIGNIFICANT_DIGITS = 8


def longitude_ranges(west: float, east: float) -> list[tuple[float, float]]:
    west, east = (max(-LONGITUDE_LIMIT, min(LONGITUDE_LIMIT, value)) for value in (west, east))
    # An area across the antimeridian is cut in two
    return [(west, east)] if west <= east else [(west, LONGITUDE_LIMIT), (-LONGITUDE_LIMIT, east)]


def area_size(area: Box) -> float:
    south, north, west, east = area
    height = math.sin(math.radians(north)) - math.sin(math.radians(south))
    return height * sum(end - start for start, end in longitude_ranges(west, east))


def convert(
    points: list[tuple[float, float]], info: og_geosciences.GeographicCoordinateSystemInfo
) -> list[tuple[float, float]]:
    point_set = GeodePointSet3D()
    builder = point_set.builder()
    for x, y in points:
        builder.create_point(og.Point3D([x, y, 0.0]))
    point_set.assign_crs(WGS84.authority_code(), WGS84)
    if info.authority_code() != WGS84.authority_code():
        point_set.convert_crs(info.authority_code(), info)
    converted = (point_set.point_set.point(index) for index in range(len(points)))
    return [(point.value(0), point.value(1)) for point in converted]


def convert_inside_domain(
    points: list[tuple[float, float]], info: og_geosciences.GeographicCoordinateSystemInfo
) -> list[tuple[float, float]]:
    try:
        return convert(points, info)
    except RuntimeError as error:
        if "Cannot create" in str(error) or len(points) == 1:
            return []
    # One point outside the projection domain rejects them all: keep the others
    return [point for single in points for point in convert_inside_domain([single], info)]


def projected_box(
    area: Box, longitudes: tuple[float, float], info: og_geosciences.GeographicCoordinateSystemInfo
) -> list[float] | None:
    south, north = area[:2]
    west, east = longitudes
    grid = [
        (west + (east - west) * i / STEPS, south + (north - south) * j / STEPS)
        for i in range(STEPS + 1)
        for j in range(STEPS + 1)
    ]
    points = [
        point for point in convert_inside_domain(grid, info) if all(map(math.isfinite, point))
    ]
    if not points:
        return None
    xs, ys = zip(*points, strict=True)
    return [
        float(f"{value:.{SIGNIFICANT_DIGITS}g}") for value in (min(xs), min(ys), max(xs), max(ys))
    ]


def main() -> None:
    systems = geographic_coordinate_systems(is_3d=True)
    sized_boxes: dict[str, tuple[float, list[list[float]]]] = {}
    # A compound CRS has the X and Y of its horizontal part, which may come later
    for code, horizontal in horizontal_coordinate_systems().items():
        if code not in systems or horizontal not in systems:
            continue
        areas = area_of_use(*code.split(":"))
        boxes = [
            box
            for area in areas
            for longitudes in longitude_ranges(*area[2:])
            if (box := projected_box(area, longitudes, systems[horizontal])) is not None
        ]
        # Kept without box when PROJ cannot convert to it: a test compares the CRS with proj.db
        size = sum(area_size(area) for area in areas) if boxes else math.inf
        sized_boxes[code] = (size, boxes)
    # The smallest areas first: the order in which the fitting CRS are offered
    ordered = sorted(sized_boxes.items(), key=lambda entry: (entry[1][0], entry[0]))
    lines = [f"  {json.dumps(code)}: {json.dumps(boxes)}" for code, (_, boxes) in ordered]
    CRS_BOUNDS_PATH.write_text("{\n" + ",\n".join(lines) + "\n}\n")


if __name__ == "__main__":
    main()
