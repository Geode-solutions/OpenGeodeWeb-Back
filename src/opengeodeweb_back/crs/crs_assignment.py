"""Assigning a geographic CRS to data, and converting data to another one."""

from __future__ import annotations

# Standard library imports
import logging
from typing import TYPE_CHECKING, Any

# Third party imports
import opengeode as og

# Local application imports
from opengeodeweb_back import geode_functions, utils_functions
from opengeodeweb_back.background_save import wait_saved, write_native
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import (
    GRID_GEODE_OBJECTS,
    ORIGINAL_CRS,
    active_crs,
    coordinate_system,
    coordinates_implausible,
    geographic_info,
    georeferenced_managers,
    georeferences_the_points,
    grid_geographic_info,
    known_info,
)
from opengeodeweb_back.crs.crs_listing import default_crs

if TYPE_CHECKING:
    from collections.abc import Callable

    import opengeode_geosciences as og_geosciences
    from opengeodeweb_microservice.database.data import Data

    from opengeodeweb_back.crs.crs_functions import (
        ConvertibleGeodeObject,
        CrsGeodeObject,
        GridGeodeObject,
    )

logger = logging.getLogger(__name__)


def _check_not_active(
    active: og_geosciences.GeographicCoordinateSystemInfo | None, crs_name: str
) -> None:
    if active is not None and active.authority_code() == crs_name:
        msg = f"{crs_name} is already the active CRS"
        raise CrsError(msg)


def prepare_crs_name(geode_object: CrsGeodeObject, crs_name: str) -> None:
    crs_manager = geode_object.crs_manager()
    _check_not_active(geographic_info(crs_manager), crs_name)
    # A registered inactive CRS may hold coordinates derived from an outdated label: recompute it
    if crs_manager.coordinate_reference_system_exists(crs_name):
        geode_object.delete_crs(crs_name)


def _keep_original_coordinates(geode_object: CrsGeodeObject) -> None:
    """Assigning renames the active CRS: assign a copy so "points" survives for re-align."""
    if not all(
        manager.active_coordinate_reference_system_name() == ORIGINAL_CRS
        for manager in georeferenced_managers(geode_object)
    ):
        return
    identity = coordinate_system([og.Point2D([0, 0]), og.Point2D([1, 0]), og.Point2D([0, 1])])
    geode_object.create_crs("assigned", identity, identity)


def assign(
    geode_object: CrsGeodeObject, authority: str, code: str
) -> og_geosciences.GeographicCoordinateSystemInfo:
    info = known_info(geode_object, authority, code)
    prepare_crs_name(geode_object, info.authority_code())
    _keep_original_coordinates(geode_object)
    geode_object.assign_crs(info.authority_code(), info)
    return info


def assign_all(
    targets: list[tuple[str, Data, CrsGeodeObject]],
    authority: str,
    code: str,
    *,
    only_plausible: bool,
) -> dict[str, dict[str, Any]]:
    """Assign the CRS to every target and save them. Per id: implausible, and crs if assigned.

    Without only_plausible, the plausibility is a warning only: the label is kept.
    """
    # Checked before any change: with only_plausible, an implausible data is left as it is
    implausible = {
        target_id: coordinates_implausible(
            target_object, known_info(target_object, authority, code)
        )
        for target_id, _, target_object in targets
    }
    assigned = {
        target_id for target_id, _, _ in targets if not (only_plausible and implausible[target_id])
    }
    # Every data is assigned in memory before any file is written
    for target_id, _, target_object in targets:
        if target_id in assigned:
            assign(target_object, authority, code)
    light_viewables: dict[str, str] = {}
    for target_id, target_data, target_object in targets:
        if target_id not in assigned:
            continue
        if georeferences_the_points(target_object):
            # Assigning only relabels the points: the viewables are unchanged
            save_native(target_id, target_data, target_object)
        else:
            # The viewables name the arrays of the other CRSs after them, and assigning renames one
            saved = utils_functions.save_all_viewables_and_return_info(
                target_object, target_data, geode_functions.data_file_path(target_id)
            )
            light_viewables[target_id] = saved["binary_light_viewable"]
    entries: dict[str, dict[str, Any]] = {}
    for target_id, _, target_object in targets:
        entry: dict[str, Any] = {"implausible": implausible[target_id]}
        if target_id in assigned:
            entry["crs"] = active_crs(target_object)
            # Assigning renames the active CRS
            entry["default_crs"] = default_crs(target_object)
            if target_id in light_viewables:
                entry["binary_light_viewable"] = light_viewables[target_id]
        entries[target_id] = entry
    return entries


def save_native(data_id: str, data: Data, geode_object: CrsGeodeObject) -> None:
    """Write the native file only, for CRS changes that leave the viewables unchanged."""
    # A background save of the same data, started meanwhile, must not write with it
    wait_saved("save_native", data_id)
    write_native(geode_object, geode_functions.data_file_path(data_id, data.native_file))


def _run_conversion(conversion: Callable[[], None], crs_name: str) -> None:
    try:
        conversion()
    except RuntimeError as error:
        # Usually PROJ rejecting coordinates outside the source or target CRS domain: the
        # Message tells, and the log keeps the trace for any other OpenGeode error
        logger.exception("Conversion to %s failed", crs_name)
        msg = f"Coordinates cannot be converted to {crs_name}: {error}"
        raise CrsError(msg) from error


def _check_geographic(
    active: og_geosciences.GeographicCoordinateSystemInfo | None,
) -> og_geosciences.GeographicCoordinateSystemInfo:
    if active is None:
        msg = "Assign a geographic CRS before converting"
        raise CrsError(msg)
    return active


def _convert_grid(grid: GridGeodeObject, authority: str, code: str) -> None:
    active = _check_geographic(grid_geographic_info(grid))
    info = known_info(grid, authority, code)
    crs_name = info.authority_code()
    _check_not_active(active, crs_name)
    if grid.grid_crs_manager().coordinate_reference_system_exists(crs_name):
        # A grid CRS is never relabeled, grids cannot be assigned one: a registered one keeps
        # Its exact grid geometry, where converting again would add the conversion error
        grid.set_active_grid_crs(crs_name)
        return
    _run_conversion(lambda: grid.convert_grid_crs(crs_name, info), crs_name)


def convert(geode_object: ConvertibleGeodeObject, authority: str, code: str) -> None:
    if isinstance(geode_object, GRID_GEODE_OBJECTS):
        _convert_grid(geode_object, authority, code)
        return
    _check_geographic(geographic_info(geode_object.crs_manager()))
    info = known_info(geode_object, authority, code)
    crs_name = info.authority_code()
    prepare_crs_name(geode_object, crs_name)
    _run_conversion(lambda: geode_object.convert_crs(crs_name, info), crs_name)
