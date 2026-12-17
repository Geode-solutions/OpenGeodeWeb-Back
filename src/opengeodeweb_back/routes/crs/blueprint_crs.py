from __future__ import annotations

# Standard library imports
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

# Third party imports
import flask

# Local application imports
from opengeodeweb_back import geode_functions, utils_functions
from opengeodeweb_back.crs import crs_alignment, crs_assignment, crs_listing
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_functions import (
    CRS_GEODE_OBJECTS,
    geographic_coordinate_systems,
    geographic_info,
    known_info,
    lacks_position,
    linked_objects,
    load_crs_object,
    require_position,
    supports_crs,
)
from opengeodeweb_back.routes.crs import schemas
from opengeodeweb_back.schema_types import CRS
from opengeodeweb_back.typed_route import typed_route

if TYPE_CHECKING:
    from collections.abc import Generator

    from opengeodeweb_microservice.database.data import Data

    from opengeodeweb_back.crs.crs_functions import CrsGeodeObject

routes = flask.Blueprint("crs", __name__, url_prefix="/crs")


@contextmanager
def _bad_request() -> Generator[None]:
    # The CRS package reports what the data cannot follow: a request error, the data unchanged
    try:
        yield
    except CrsError as error:
        flask.abort(400, str(error))


def _crs_response(saved: dict[str, Any]) -> dict[str, Any]:
    # Only the fields the front refreshes after a CRS change
    return {
        key: saved[key] for key in ("crs", "default_crs", "binary_light_viewable") if key in saved
    }


def _saved_response(data_id: str, data: Data, geode_object: CrsGeodeObject) -> dict[str, Any]:
    # The front rebuilds the local actors from the new light viewables
    return _crs_response(
        utils_functions.save_all_viewables_and_return_info(
            geode_object, data, geode_functions.data_file_path(data_id)
        )
    )


@typed_route(routes, schemas.geographic_list_route)
def geographic_list(params: schemas.GeographicList) -> schemas.GeographicListResponse:
    geode_object = geode_functions.geode_object_from_string(params.geode_object_type)
    crs_list = [
        CRS(name=info.name, code=info.code, authority=info.authority)
        for info in geographic_coordinate_systems(geode_object.is_3d()).values()
    ]
    return schemas.GeographicListResponse(crs_list=crs_list)


@typed_route(routes, schemas.active_route)
def active(params: schemas.Active) -> schemas.ActiveResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, CRS_GEODE_OBJECTS):
        flask.abort(400, f"{params.id} does not support coordinate reference systems")
    if lacks_position(geode_object):
        # Its measured depths, in a 1D CRS, are never geographic
        default = crs_listing.default_crs(geode_object)
        return schemas.ActiveResponse(crs_name=default["name"] if default is not None else "")
    crs_manager = geode_object.crs_manager()
    info = geographic_info(crs_manager)
    crs_info = (
        None if info is None else CRS(authority=info.authority, code=info.code, name=info.name)
    )
    return schemas.ActiveResponse(
        crs_name=crs_manager.active_coordinate_reference_system_name(),
        crs_info=crs_info,
    )


@typed_route(routes, schemas.crs_list_route)
def list_crs(params: schemas.CRSList) -> schemas.CRSListResponse:
    with _bad_request():
        _, geode_object = load_crs_object(params.id)
    return schemas.CRSListResponse.from_dict(
        {
            "crs_list": crs_listing.crs_entries(geode_object),
            "default_crs": crs_listing.default_crs(geode_object),
        }
    )


@typed_route(routes, schemas.set_active_route)
def set_active(params: schemas.SetActive) -> schemas.SetActiveResponse:
    with _bad_request():
        data, geode_object = load_crs_object(params.id)
        crs_listing.set_active(geode_object, params.dimension, params.crs_name)
    # The displayed points are read in the active CRS of that dimension: the viewables follow
    if params.dimension == crs_listing.displayed_dimension(geode_object):
        response = _saved_response(params.id, data, geode_object)
    else:
        crs_assignment.save_native(params.id, data, geode_object)
        response = {"default_crs": crs_listing.default_crs(geode_object)}
    return schemas.SetActiveResponse.from_dict(response)


@typed_route(routes, schemas.assign_geographic_route)
def assign_geographic(params: schemas.AssignGeographic) -> schemas.AssignGeographicResponse:
    linked_ids = params.linked_ids or []
    with _bad_request():
        if params.id in linked_ids:
            msg = "The data cannot also be linked to itself"
            raise CrsError(msg)
        # Data that cannot hold a CRS, like grids, are left as they are instead of failing the batch
        unsupported = {data_id for data_id in [params.id, *linked_ids] if not supports_crs(data_id)}
        targets = [
            (data_id, *load_crs_object(data_id))
            for data_id in [params.id, *linked_ids]
            if data_id not in unsupported
        ]
        # Wires and wells without 3D position neither
        unsupported |= {
            data_id for data_id, _, geode_object in targets if lacks_position(geode_object)
        }
        targets = [target for target in targets if target[0] not in unsupported]
        entries = (
            crs_assignment.assign_all(
                targets, params.authority, params.code, only_plausible=bool(params.only_plausible)
            )
            if targets
            else {}
        )
    entries.update({data_id: {"unsupported": True} for data_id in unsupported})
    response = entries[params.id]
    if linked_ids:
        response["linked"] = [{"id": linked_id, **entries[linked_id]} for linked_id in linked_ids]
    return schemas.AssignGeographicResponse.from_dict(response)


@typed_route(routes, schemas.convert_geographic_route)
def convert_geographic(params: schemas.ConvertGeographic) -> schemas.ConvertGeographicResponse:
    with _bad_request():
        data, geode_object = load_crs_object(params.id)
        require_position(geode_object)
        linked = linked_objects(params.id, params.linked_ids)
        for _, _, linked_object in linked:
            require_position(linked_object)
        # Every data is converted in memory before any file is written
        crs_assignment.convert(geode_object, params.authority, params.code)
        for _, _, linked_object in linked:
            crs_assignment.convert(linked_object, params.authority, params.code)
    response = _saved_response(params.id, data, geode_object)
    if linked:
        response["linked"] = [
            {"id": linked_id, **_saved_response(linked_id, linked_data, linked_object)}
            for linked_id, linked_data, linked_object in linked
        ]
    return schemas.ConvertGeographicResponse.from_dict(response)


@typed_route(routes, schemas.align_route)
def align(params: schemas.Align) -> schemas.AlignResponse:
    with _bad_request():
        data, geode_object = load_crs_object(params.id)
        require_position(geode_object)
        info = known_info(geode_object, params.authority, params.code)
        # Linked data share the local frame of the aligned one
        linked = linked_objects(params.id, params.linked_ids)
        for _, _, linked_object in linked:
            require_position(linked_object)
        target_points = crs_alignment.points(params.target_points)
        alignment = crs_alignment.Alignment(
            *crs_alignment.coordinate_systems(
                crs_alignment.source_points_in_original_coordinates(
                    geode_object, params.source_points
                ),
                target_points,
            ),
            info,
        )
        # All computed before the aligned data moves
        linked_alignments = [
            (
                linked_object,
                crs_alignment.Alignment(
                    *crs_alignment.coordinate_systems(
                        crs_alignment.linked_source_points(
                            geode_object, linked_object, params.source_points
                        ),
                        target_points,
                    ),
                    info,
                ),
            )
            for _, _, linked_object in linked
        ]
        crs_alignment.apply_alignment(geode_object, alignment)
        for linked_object, linked_alignment in linked_alignments:
            crs_alignment.apply_alignment(linked_object, linked_alignment)
    response = _saved_response(params.id, data, geode_object)
    if linked:
        response["linked"] = [
            {"id": linked_id, **_saved_response(linked_id, linked_data, linked_object)}
            for linked_id, linked_data, linked_object in linked
        ]
    return schemas.AlignResponse.from_dict(response)
