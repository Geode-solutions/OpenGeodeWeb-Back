from __future__ import annotations

# Standard library imports
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

# Third party imports
import flask

# Local application imports
from opengeodeweb_back import geode_functions, utils_functions
from opengeodeweb_back.crs import crs_alignment, crs_area, crs_assignment, crs_listing
from opengeodeweb_back.crs.crs_error import CrsError
from opengeodeweb_back.crs.crs_fitting import fitting_crs, fitting_crs_in_area
from opengeodeweb_back.crs.crs_functions import (
    active_crs,
    check_not_linked_to_itself,
    geographic_coordinate_systems,
    georeferenceable,
    known_info,
    linked_objects,
    load_convertible_object,
    load_crs_object,
    supports_crs,
)
from opengeodeweb_back.routes.crs import schemas
from opengeodeweb_back.schema_types import CRS
from opengeodeweb_back.typed_route import typed_route

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    import opengeode_geosciences as og_geosciences
    from opengeodeweb_microservice.database.data import Data

    from opengeodeweb_back.crs.crs_functions import ConvertibleGeodeObject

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


def _saved_response(
    data_id: str, data: Data, geode_object: ConvertibleGeodeObject
) -> dict[str, Any]:
    # The front rebuilds the local actors from the new light viewables
    return _crs_response(
        utils_functions.save_all_viewables_and_return_info(
            geode_object, data, geode_functions.data_file_path(data_id)
        )
    )


def _linked_responses(
    linked: Sequence[tuple[str, Data, ConvertibleGeodeObject]],
) -> list[dict[str, Any]]:
    return [
        {"id": linked_id, **_saved_response(linked_id, linked_data, linked_object)}
        for linked_id, linked_data, linked_object in linked
    ]


@typed_route(routes, schemas.geographic_list_route)
def geographic_list(params: schemas.GeographicList) -> schemas.GeographicListResponse:
    geode_object = geode_functions.geode_object_from_string(params.geode_object_type)
    crs_list = [
        CRS(name=info.name, code=info.code, authority=info.authority)
        for info in geographic_coordinate_systems(geode_object.is_3d()).values()
    ]
    return schemas.GeographicListResponse(crs_list=crs_list)


@typed_route(routes, schemas.fitting_list_route)
def fitting_list(params: schemas.FittingList) -> schemas.FittingListResponse:
    geode_object = geode_functions.geode_object_from_string(params.geode_object_type)
    systems = geographic_coordinate_systems(geode_object.is_3d())
    with _bad_request():
        # Data that cannot be assigned a CRS, like grids, are left out when assigning too,
        # And so are data with 1D CRSs only
        loaded = [load_crs_object(data_id)[1] for data_id in params.ids if supports_crs(data_id)]
        geode_objects = [geode_object for geode_object in loaded if georeferenceable(geode_object)]
    # No list: none of the data can be checked
    if not geode_objects:
        return schemas.FittingListResponse()
    infos: Sequence[og_geosciences.GeographicCoordinateSystemInfo] = [
        systems[code] for code in fitting_crs(geode_objects) if code in systems
    ]
    if params.area is not None:
        infos = fitting_crs_in_area(geode_objects, infos, params.area)
    crs_list = [CRS(name=info.name, code=info.code, authority=info.authority) for info in infos]
    return schemas.FittingListResponse(crs_list=crs_list)


@typed_route(routes, schemas.area_route)
def area(params: schemas.Area) -> schemas.AreaResponse:
    with _bad_request():
        info = (
            crs_area.utm_crs(params.area)
            if params.crs is None
            else crs_area.known_crs(params.crs.authority, params.crs.code)
        )
        x_min, y_min, x_max, y_max = crs_area.area_bounds(params.area, info)
    return schemas.AreaResponse.from_dict(
        {
            "crs": {"name": info.name, "code": info.code, "authority": info.authority},
            "bounds": {"x_min": x_min, "y_min": y_min, "x_max": x_max, "y_max": y_max},
        }
    )


@typed_route(routes, schemas.active_route)
def active(params: schemas.Active) -> schemas.ActiveResponse:
    with _bad_request():
        _, geode_object = load_crs_object(params.id)
    default = crs_listing.default_crs(geode_object)
    info = active_crs(geode_object)
    return schemas.ActiveResponse(
        crs_name=default["name"] if default is not None else "",
        crs_info=None if info is None else CRS(**info),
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
        crs_assignment.save_native(params.id, data, geode_object)
    # The viewables hold every CRS: the viewer shows the activated one without new ones.
    # The default CRS keeps its rule: the activated CRS is shown by the front
    return schemas.SetActiveResponse.from_dict(
        {"default_crs": crs_listing.default_crs(geode_object)}
    )


@typed_route(routes, schemas.assign_geographic_route)
def assign_geographic(params: schemas.AssignGeographic) -> schemas.AssignGeographicResponse:
    linked_ids = params.linked_ids or []
    with _bad_request():
        check_not_linked_to_itself(params.id, linked_ids)
        # Data that cannot be assigned a CRS, like grids, are left as they are: the batch goes on
        unsupported = {data_id for data_id in [params.id, *linked_ids] if not supports_crs(data_id)}
        loaded = [
            (data_id, *load_crs_object(data_id))
            for data_id in [params.id, *linked_ids]
            if data_id not in unsupported
        ]
        # So are linked data with 1D CRSs only: the main data reports why it cannot be georeferenced
        unsupported.update(
            data_id
            for data_id, _, geode_object in loaded
            if data_id != params.id and not georeferenceable(geode_object)
        )
        targets = [target for target in loaded if target[0] not in unsupported]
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
        # Grids are converted too: a project CRS change moves every georeferenced data
        data, geode_object = load_convertible_object(params.id)
        linked = linked_objects(params.id, params.linked_ids, load_convertible_object)
        # Every data is converted in memory before any file is written
        crs_assignment.convert(geode_object, params.authority, params.code)
        for _, _, linked_object in linked:
            crs_assignment.convert(linked_object, params.authority, params.code)
    response = _saved_response(params.id, data, geode_object)
    if linked:
        response["linked"] = _linked_responses(linked)
    return schemas.ConvertGeographicResponse.from_dict(response)


@typed_route(routes, schemas.align_route)
def align(params: schemas.Align) -> schemas.AlignResponse:
    with _bad_request():
        data, geode_object = load_crs_object(params.id)
        info = known_info(geode_object, params.authority, params.code)
        # Linked data share the local frame of the aligned one
        linked = linked_objects(params.id, params.linked_ids, load_crs_object)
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
        response["linked"] = _linked_responses(linked)
    return schemas.AlignResponse.from_dict(response)
