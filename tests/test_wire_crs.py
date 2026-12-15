from __future__ import annotations

# Third party imports
import opengeode_geosciences as og_geosciences
import opengeode_geosciencesio as og_geosciencesio  # noqa: F401 (registers IO plugins)
import pytest

# Local application imports
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import supports_geographic_change
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D
from opengeodeweb_back.geode_objects.geode_well import GeodeWell
from opengeodeweb_back.geode_objects.geode_wire import GeodeWire

LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")


def test_well_crs_manager_is_3d() -> None:
    well = GeodeWell.load("tests/data/well_markers.wl")[0]
    assert well.crs_manager().active_coordinate_reference_system_name() == "position_3D"


def test_assign_and_convert_not_supported() -> None:
    well = GeodeWell.load("tests/data/well_markers.wl")[0]
    for change_crs in (well.assign_crs, well.convert_crs):
        with pytest.raises(CrsError, match="not supported on wires and wells yet"):
            change_crs("EPSG:2154", LAMBERT)
    assert well.crs_manager().active_coordinate_reference_system_name() == "position_3D"


def test_supports_geographic_change() -> None:
    assert not supports_geographic_change(GeodeWire.load_one("tests/data/test.og_wire"))
    assert not supports_geographic_change(GeodeWell.load("tests/data/well_markers.wl")[0])
    assert not supports_geographic_change(GeodeWell)
    assert supports_geographic_change(GeodePointSet3D)
