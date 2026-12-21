from __future__ import annotations

# Third party imports
import opengeode_geosciences as og_geosciences
import pytest

# Local application imports
from opengeodeweb_back.crs import crs_functions
from tests.crs_helpers import assign_grid_crs, delete_active_grid_crs, light_regular_grid

LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")


def test_convert_xy_corners_to_wgs84_is_longitude_then_latitude() -> None:
    bounds = (651000.0, 6862000.0, 652000.0, 6863000.0)
    corners = crs_functions.convert_xy_corners(bounds, LAMBERT, crs_functions.WGS84)
    # Paris, around 2.3 E, 48.9 N
    assert corners[0] == pytest.approx((2.3321836844072203, 48.856172858823854))


GRID_DIMENSIONS = [2, 3]


@pytest.mark.parametrize("dimension", GRID_DIMENSIONS)
def test_active_crs_of_light_regular_grid_is_its_grid_crs(dimension: int) -> None:
    grid = light_regular_grid(dimension)
    assign_grid_crs(grid, LAMBERT)
    assert crs_functions.active_crs(grid) == {
        "authority": LAMBERT.authority,
        "code": LAMBERT.code,
        "name": LAMBERT.name,
    }


@pytest.mark.parametrize("dimension", GRID_DIMENSIONS)
def test_active_crs_of_light_regular_grid_without_geographic_crs_is_none(dimension: int) -> None:
    # The active grid CRS is the default one, not geographic
    assert crs_functions.active_crs(light_regular_grid(dimension)) is None


@pytest.mark.parametrize("dimension", GRID_DIMENSIONS)
def test_active_crs_of_light_regular_grid_without_active_crs_is_none(
    dimension: int, caplog: pytest.LogCaptureFixture
) -> None:
    grid = light_regular_grid(dimension)
    delete_active_grid_crs(grid)
    assert crs_functions.active_crs(grid) is None
    # A grid without CRS is not an unreadable CRS: nothing to warn about
    assert not caplog.records
