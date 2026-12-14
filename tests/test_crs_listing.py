from __future__ import annotations

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back.crs import crs_listing
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.geode_objects.geode_point_set2d import GeodePointSet2D
from opengeodeweb_back.geode_objects.geode_well import GeodeWell
from opengeodeweb_back.geode_objects.geode_wire import GeodeWire


def test_well_entries() -> None:
    well = GeodeWell.load_one("tests/data/test.og_well")
    assert crs_listing.crs_entries(well) == [
        {"name": "position_3D", "dimension": 3, "active": True},
        {"name": "points", "dimension": 1, "active": True},
    ]
    assert crs_listing.default_crs(well) == {"name": "position_3D", "dimension": 3}


def test_well_without_3d() -> None:
    well = GeodeWell.load_one("tests/data/well_no_3d.og_well")
    assert crs_listing.crs_entries(well) == [{"name": "points", "dimension": 1, "active": True}]
    # The native 1D coordinates: the well is not georeferenced
    assert crs_listing.default_crs(well) == {"name": "points", "dimension": 1}


def test_default_crs_of_2d_mesh() -> None:
    point_set = GeodePointSet2D()
    assert crs_listing.crs_entries(point_set) == [
        {"name": "points", "dimension": 2, "active": True}
    ]
    assert crs_listing.default_crs(point_set) == {"name": "points", "dimension": 2}


def test_set_active_on_well() -> None:
    well = GeodeWell.load_one("tests/data/test.og_well")
    crs_listing.set_active(well, 3, "position_3D")
    crs_listing.set_active(well, 1, "points")
    assert crs_listing.default_crs(well) == {"name": "position_3D", "dimension": 3}
    with pytest.raises(CrsError, match="No 3D CRS named points"):
        crs_listing.set_active(well, 3, "points")
    with pytest.raises(CrsError, match="No 2D CRS named position_3D"):
        crs_listing.set_active(well, 2, "position_3D")
    # Without any 3D CRS, no 3D one can be activated
    with pytest.raises(CrsError, match="No 3D CRS named position_3D"):
        crs_listing.set_active(
            GeodeWell.load_one("tests/data/well_no_3d.og_well"), 3, "position_3D"
        )


def test_wire_set_active_and_delete_crs() -> None:
    wire = GeodeWire.load_one("tests/data/test.og_wire")
    wire.set_active_crs("position_3D")
    assert wire.crs_manager().active_coordinate_reference_system_name() == "position_3D"
    # Deleting a CRS the wire does not hold leaves it unchanged
    wire.delete_crs("unknown")
    assert crs_listing.crs_entries(wire) == [
        {"name": "position_3D", "dimension": 3, "active": True},
        {"name": "points", "dimension": 1, "active": True},
    ]
