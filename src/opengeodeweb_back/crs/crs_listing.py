"""The CRSs a data holds in each dimension, and the one of each dimension that is active."""

from __future__ import annotations

# Standard library imports
from collections import Counter
from typing import TYPE_CHECKING, Any

# Third party imports
import opengeode as og

# Local application imports
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import CRS_GEODE_OBJECTS, crs_geographic_info
from opengeodeweb_back.geode_objects.crs_coordinates import crs_manager_of_dimension

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject
    from opengeodeweb_back.geode_objects.crs_coordinates import Mesh, WireMesh
    from opengeodeweb_back.geode_objects.geode_object import GeodeObject

# Listed from the dimension of the scene down to the native coordinates of 1D meshes
DIMENSIONS = (3, 2, 1)
MANAGER_DIMENSIONS = {
    og.CoordinateReferenceSystemManager1D: 1,
    og.CoordinateReferenceSystemManager2D: 2,
    og.CoordinateReferenceSystemManager3D: 3,
}


def crs_entries(geode_object: CrsGeodeObject) -> list[dict[str, Any]]:
    """Every CRS of the data by dimension, union over its meshes: model components may differ.

    A CRS is active when it is the active one of its dimension on every mesh holding it.
    """
    entries: dict[tuple[int, str], dict[str, Any]] = {}
    for mesh in geode_object.crs_meshes():
        for dimension in DIMENSIONS:
            manager = crs_manager_of_dimension(mesh, dimension)
            if manager.nb_coordinate_reference_systems() == 0:
                continue
            active_name = manager.active_coordinate_reference_system_name()
            for name in manager.coordinate_reference_system_names():
                entry = entries.get((dimension, name))
                if entry is None:
                    entry = {"name": name, "dimension": dimension, "active": True}
                    info = crs_geographic_info(manager.find_coordinate_reference_system(name))
                    if info is not None:
                        entry["crs_info"] = {
                            "authority": info.authority,
                            "code": info.code,
                            "name": info.name,
                        }
                    entries[dimension, name] = entry
                entry["active"] = entry["active"] and name == active_name
    return [entries[key] for key in sorted(entries, key=lambda key: (-key[0], key[1]))]


def _active_name(meshes: Sequence[Mesh | WireMesh], dimension: int) -> str | None:
    # Model components may differ: the name active on most of them
    names = Counter(
        manager.active_coordinate_reference_system_name()
        for manager in (crs_manager_of_dimension(mesh, dimension) for mesh in meshes)
        if manager.nb_coordinate_reference_systems() > 0
    )
    return names.most_common(1)[0][0] if names else None


def _manager_dimension(
    manager: og.CoordinateReferenceSystemManager1D
    | og.CoordinateReferenceSystemManager2D
    | og.CoordinateReferenceSystemManager3D,
) -> int:
    # Subclasses of the managers too: this runs on every data response, so it never raises
    for manager_type, dimension in MANAGER_DIMENSIONS.items():
        if isinstance(manager, manager_type):
            return dimension
    return 3


def default_crs(geode_object: GeodeObject) -> dict[str, Any] | None:
    """The CRS the data is shown in: the active 3D one if any, else the active main one."""
    if not isinstance(geode_object, CRS_GEODE_OBJECTS):
        return None
    meshes = geode_object.crs_meshes()
    if not meshes:
        return None
    main_dimension = _manager_dimension(meshes[0].main_coordinate_reference_system_manager())
    for dimension in dict.fromkeys((3, main_dimension)):
        name = _active_name(meshes, dimension)
        if name is not None:
            return {"name": name, "dimension": dimension}
    return None


def displayed_dimension(geode_object: CrsGeodeObject) -> int:
    """The dimension of the CRS the displayed points are read in: 3D for wires too."""
    return 3 if geode_object.is_3d() else 2


def set_active(geode_object: CrsGeodeObject, dimension: int, crs_name: str) -> None:
    """Activate the CRS on every mesh holding it in that dimension; the others are left as is."""
    if not any(
        crs_manager_of_dimension(mesh, dimension).coordinate_reference_system_exists(crs_name)
        for mesh in geode_object.crs_meshes()
    ):
        msg = f"No {dimension}D CRS named {crs_name}"
        raise CrsError(msg)
    geode_object.set_active_crs_of_dimension(crs_name, dimension)
