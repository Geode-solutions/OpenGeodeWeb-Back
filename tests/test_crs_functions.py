from __future__ import annotations

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences
import pytest

# Local application imports
from opengeodeweb_back.crs import crs_functions
from opengeodeweb_back.geode_objects.geode_light_regular_grid2d import GeodeLightRegularGrid2D
from opengeodeweb_back.geode_objects.geode_light_regular_grid3d import GeodeLightRegularGrid3D

LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")


def test_convert_xy_corners_to_wgs84_is_longitude_then_latitude() -> None:
    bounds = (651000.0, 6862000.0, 652000.0, 6863000.0)
    corners = crs_functions.convert_xy_corners(bounds, LAMBERT, crs_functions.WGS84)
    # Paris, around 2.3 E, 48.9 N
    assert corners[0] == pytest.approx((2.3321836844072203, 48.856172858823854))


def light_regular_grid3d() -> og.LightRegularGrid3D:
    return og.LightRegularGrid3D(og.Point3D([651000.0, 6862000.0, 0.0]), [2, 2, 2], [1.0, 1.0, 1.0])


def test_active_crs_of_light_regular_grid3d_is_its_grid_crs() -> None:
    grid = light_regular_grid3d()
    og_geosciences.assign_light_regular_grid_geographic_coordinate_system_info3D(
        grid, LAMBERT.authority_code(), LAMBERT
    )
    assert crs_functions.active_crs(GeodeLightRegularGrid3D(grid)) == {
        "authority": "EPSG",
        "code": "2154",
        "name": "RGF93 v1 / Lambert-93",
    }


def test_active_crs_of_light_regular_grid2d_is_its_grid_crs() -> None:
    grid = og.LightRegularGrid2D(og.Point2D([651000.0, 6862000.0]), [2, 2], [1.0, 1.0])
    og_geosciences.assign_light_regular_grid_geographic_coordinate_system_info2D(
        grid, LAMBERT.authority_code(), LAMBERT
    )
    assert crs_functions.active_crs(GeodeLightRegularGrid2D(grid)) == {
        "authority": "EPSG",
        "code": "2154",
        "name": "RGF93 v1 / Lambert-93",
    }


def test_active_crs_of_light_regular_grid_without_geographic_crs_is_none() -> None:
    assert crs_functions.active_crs(GeodeLightRegularGrid3D(light_regular_grid3d())) is None
