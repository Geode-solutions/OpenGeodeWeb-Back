from __future__ import annotations

# Third party imports
import opengeode_geosciences as og_geosciences
import pytest

# Local application imports
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import active_crs, require_position
from opengeodeweb_back.geode_objects.geode_well import GeodeWell
from opengeodeweb_back.geode_objects.geode_wire import GeodeWire

LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")


def test_well_crs_manager_is_3d() -> None:
    well = GeodeWell.load_one("tests/data/test.og_well")
    assert well.crs_manager().active_coordinate_reference_system_name() == "position_3D"


def test_assign_wire_holding_a_3d_crs_on_one_line() -> None:
    wire = GeodeWire.load_one("tests/data/test.og_wire")
    require_position(wire)
    wire.assign_crs("EPSG:2154", LAMBERT)
    assert wire.active_crs_names() == {"EPSG:2154"}
    assert active_crs(wire) == {"authority": "EPSG", "code": "2154", "name": LAMBERT.name}


def test_without_position() -> None:
    well = GeodeWell.load_one("tests/data/test.og_well")
    well.delete_crs("position_3D")
    assert active_crs(well) is None
    with pytest.raises(CrsError, match="no 3D position"):
        require_position(well)
