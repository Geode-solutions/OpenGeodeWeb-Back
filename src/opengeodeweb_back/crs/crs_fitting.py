"""The CRS whose area of use contains the coordinates of some data."""

from __future__ import annotations

# Standard library imports
import functools
import json
from pathlib import Path
from typing import TYPE_CHECKING

# Local application imports
from opengeodeweb_back.crs.crs_functions import query_proj_database, xy_bounds

if TYPE_CHECKING:
    from collections.abc import Iterable

    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject

# Written by scripts/generate_crs_bounds.py
CRS_BOUNDS_PATH = Path(__file__).parent / "crs_bounds.json"

# The CRS giving X and Y: itself, or the horizontal part of a compound CRS. Geocentric CRS have no
# Horizontal X and Y, and the CRS of other planets (IAU) cannot fit data on Earth
HORIZONTAL_CRS_QUERY = """
SELECT auth_name, code, auth_name, code FROM projected_crs WHERE auth_name != 'IAU_2015'
UNION ALL
SELECT auth_name, code, auth_name, code FROM geodetic_crs
WHERE auth_name != 'IAU_2015' AND type IN ('geographic 2D', 'geographic 3D')
UNION ALL
SELECT auth_name, code, horiz_crs_auth_name, horiz_crs_code FROM compound_crs
WHERE auth_name != 'IAU_2015'
"""


def horizontal_coordinate_systems() -> dict[str, str]:
    """For each CRS on Earth, as "AUTHORITY:CODE", the one its X and Y are in."""
    rows = query_proj_database(HORIZONTAL_CRS_QUERY, ()) or []
    return {
        f"{authority}:{code}": f"{horizontal_authority}:{horizontal_code}"
        for authority, code, horizontal_authority, horizontal_code in rows
    }


@functools.cache
def crs_bounds() -> dict[str, list[tuple[float, float, float, float]]]:
    """Boxes (x_min, y_min, x_max, y_max) of the areas of use, smallest area first.

    No box when the area of use is unknown, or when PROJ cannot convert it to the CRS.
    """
    boxes: dict[str, list[tuple[float, float, float, float]]] = json.loads(
        CRS_BOUNDS_PATH.read_text()
    )
    return boxes


def fitting_crs(geode_objects: Iterable[CrsGeodeObject]) -> list[str]:
    """CRS, as "AUTHORITY:CODE", fitting the extent of every data, smallest area of use first."""
    extents = [xy_bounds(geode_object) for geode_object in geode_objects]

    def fits(extent: tuple[float, float, float, float] | None, code: str) -> bool:
        if extent is None:
            return False
        x_min, y_min, x_max, y_max = extent
        # Partial overlap is enough, like the check made once the CRS is assigned
        return any(
            x_min <= box[2] and x_max >= box[0] and y_min <= box[3] and y_max >= box[1]
            for box in crs_bounds()[code]
        )

    return [code for code in crs_bounds() if all(fits(extent, code) for extent in extents)]
