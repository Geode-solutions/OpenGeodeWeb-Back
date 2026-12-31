from __future__ import annotations

# Standard library imports
import contextlib
import logging
import lzma
import math
import os
import sqlite3
import tempfile
import time
import typing
import zipfile
import zlib
from pathlib import Path
from threading import Timer
from typing import TYPE_CHECKING, get_args

# Third party imports
import flask
import opengeode as og
import opengeode_geosciencesio as og_geosciencesio  # noqa: F401 (registers IO plugins)
import opengeode_io as og_io  # noqa: F401 (registers IO plugins)
import werkzeug
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask, BackgroundTaskKind
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.database.data import Data
from opengeodeweb_microservice.database.data_types import geode_object_type
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

# Local application imports
from opengeodeweb_back import background_save, geode_functions, utils_functions
from opengeodeweb_back.basemap import basemap_tiles
from opengeodeweb_back.geode_objects import geode_objects
from opengeodeweb_back.geode_objects.geode_brep import GeodeBRep
from opengeodeweb_back.geode_objects.geode_graph import GeodeGraph
from opengeodeweb_back.geode_objects.geode_grid2d import GeodeGrid2D
from opengeodeweb_back.geode_objects.geode_grid3d import GeodeGrid3D
from opengeodeweb_back.geode_objects.geode_horizon_stack3d import GeodeHorizonStack3D
from opengeodeweb_back.geode_objects.geode_mesh import GeodeMesh
from opengeodeweb_back.geode_objects.geode_model import GeodeModel
from opengeodeweb_back.geode_objects.geode_solid_mesh3d import GeodeSolidMesh3D
from opengeodeweb_back.geode_objects.geode_surface_mesh2d import GeodeSurfaceMesh2D
from opengeodeweb_back.geode_objects.geode_surface_mesh3d import GeodeSurfaceMesh3D
from opengeodeweb_back.routes import schemas
from opengeodeweb_back.typed_route import parse_params, raw_route, typed_route

if TYPE_CHECKING:
    from collections.abc import Generator

    from opengeodeweb_microservice.database.data_types import GeodeObjectType
    from werkzeug.datastructures import FileStorage


ComponentMesh = (
    og.Corner2D,
    og.Corner3D,
    og.Line2D,
    og.Line3D,
    og.Surface2D,
    og.Surface3D,
    og.Block3D,
)
ComponentLine = (og.Line2D, og.Line3D)
ComponentSurface = (og.Surface2D, og.Surface3D)
ComponentBlock = og.Block3D

logger = logging.getLogger(__name__)

routes = flask.Blueprint("routes", __name__, url_prefix="/opengeodeweb_back")


@typed_route(routes, schemas.allowed_files_route)
def allowed_files(_params: schemas.AllowedFiles) -> schemas.AllowedFilesResponse:
    data_extensions: set[str] = set()
    for geode_object in geode_objects.values():
        data_extensions.update(geode_object.input_extensions())
    # Time series files are applied on an existing BRep, not imported as data
    return schemas.AllowedFilesResponse(
        data_extensions=list(data_extensions),
        time_series_extensions=GeodeBRep.time_series_input_extensions(),
    )


def _write_stream(path: Path, stream: typing.IO[bytes], mode: str = "wb") -> None:
    read_buffer_size = 1024 * 1024
    with path.open(mode) as destination:
        while chunk := stream.read(read_buffer_size):
            destination.write(chunk)


def _upload_response(message: str, status: int) -> flask.Response:
    return flask.make_response(schemas.UploadFileResponse(message=message).to_dict(), status)


def _finalize_upload(filename: str) -> flask.Response:
    logger.info("File uploaded: %s", filename)
    return _upload_response("File uploaded", 201)


@raw_route(routes, schemas.upload_file_route)
def upload_file() -> flask.Response:
    upload_folder_path = flask.current_app.config["UPLOAD_FOLDER_PATH"]
    logger.debug("Upload folder: %s", upload_folder_path)
    Path(upload_folder_path).mkdir(parents=True, exist_ok=True)

    # Multipart callers (e.g. Vease) still send the whole file as a "file" form
    # part. Everything else PUTs raw bytes with ?filename= as a query param:
    # either the whole file in one request, or one of several chunks (when
    # ?chunk_index=/?total_chunks= are also present) that get appended in
    # order and assembled into the final file once the last one arrives. This
    # keeps every request under cloud hosting's hard request-size limit.
    if flask.request.mimetype == "multipart/form-data":
        file = flask.request.files["file"]
        if file.filename is None:
            flask.abort(400, "Filename is required")
        # Only the name is kept: some multipart clients send their full local path.
        # Relative paths (folder uploads) go through the raw upload below.
        file_path = Path(geode_functions.upload_file_path(Path(file.filename).name))
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file.save(file_path)
        return _finalize_upload(file_path.name)

    raw_filename = flask.request.args.get("filename")
    if not raw_filename:
        flask.abort(400, "Filename is required")
    file_path = Path(geode_functions.upload_file_path(raw_filename))
    file_path.parent.mkdir(parents=True, exist_ok=True)

    total_chunks = flask.request.args.get("total_chunks", type=int)
    if total_chunks is None:
        _write_stream(file_path, flask.request.stream)
        return _finalize_upload(file_path.name)

    chunk_index = flask.request.args.get("chunk_index", type=int)
    if chunk_index is None or not 0 <= chunk_index < total_chunks:
        flask.abort(400, "Invalid chunk_index")

    part_path = file_path.with_name(f"{file_path.name}.part")
    _write_stream(part_path, flask.request.stream, "wb" if chunk_index == 0 else "ab")
    if chunk_index < total_chunks - 1:
        return _upload_response("Chunk received", 200)

    part_path.replace(file_path)
    return _finalize_upload(file_path.name)


@typed_route(routes, schemas.time_series_allowed_objects_route)
def time_series_allowed_objects(
    params: schemas.TimeSeriesAllowedObjects,
) -> schemas.TimeSeriesAllowedObjectsResponse:
    extension = utils_functions.extension_from_filename(params.filename)
    is_readable = extension in GeodeBRep.time_series_input_extensions()
    return schemas.TimeSeriesAllowedObjectsResponse(
        allowed_objects=[GeodeBRep.geode_object_type()] if is_readable else []
    )


@typed_route(routes, schemas.allowed_objects_route)
def allowed_objects(
    params: schemas.AllowedObjects,
) -> schemas.AllowedObjectsResponse:
    file_absolute_path = geode_functions.upload_file_path(params.filename)
    file_extension = utils_functions.extension_from_filename(Path(file_absolute_path).name)
    allowed_objects: dict[str, schemas.allowed_objects.AllowedObject] = {}
    for object_type, geode_object in geode_objects.items():
        if file_extension not in geode_object.input_extensions():
            continue
        loadability_score = geode_object.is_loadable(file_absolute_path)
        priority_score = geode_object.object_priority(file_absolute_path)
        allowed_objects[object_type] = schemas.allowed_objects.AllowedObject(
            is_loadable=loadability_score.value(),
            object_priority=priority_score,
            loadable_family=geode_object.loadable_family(),
        )
    return schemas.AllowedObjectsResponse(
        allowed_objects=allowed_objects,
        objects_to_load=geode_functions.objects_to_load(allowed_objects),
    )


def _check_time_series_extension(filename: str) -> None:
    extension = utils_functions.extension_from_filename(filename)
    if extension not in GeodeBRep.time_series_input_extensions():
        flask.abort(400, f"No time series reader for .{extension}")


def _resolved_path(file_path: str, main_file: Path) -> Path:
    path = Path(file_path)
    if not path.is_absolute():
        path = main_file.parent / path
    return path.resolve()


def _path_relative_to_main_file(file_path: str, main_file: Path) -> str:
    path = _resolved_path(file_path, main_file)
    if path.is_relative_to(main_file.parent):
        return path.relative_to(main_file.parent).as_posix()
    return path.name


def _missing_files(additional_files: og.AdditionalFiles, main_file: Path) -> dict[str, typing.Any]:
    return {
        "has_missing_files": any(
            file.is_missing
            for file in [*additional_files.mandatory_files, *additional_files.optional_files]
        ),
        "mandatory_files": [
            _path_relative_to_main_file(file.filename, main_file)
            for file in additional_files.mandatory_files
            if file.is_missing
        ],
        "additional_files": [
            _path_relative_to_main_file(file.filename, main_file)
            for file in additional_files.optional_files
            if file.is_missing
        ],
    }


@typed_route(routes, schemas.data_missing_files_route)
def data_missing_files(params: schemas.DataMissingFiles) -> schemas.DataMissingFilesResponse:
    file_path = Path(geode_functions.upload_file_path(params.filename))
    geode_object = geode_functions.geode_object_from_string(params.geode_object_type)
    additional_files = geode_object.additional_files(str(file_path))
    return schemas.DataMissingFilesResponse.from_dict(_missing_files(additional_files, file_path))


@typed_route(routes, schemas.time_series_missing_files_route)
def time_series_missing_files(
    params: schemas.TimeSeriesMissingFiles,
) -> schemas.TimeSeriesMissingFilesResponse:
    file_path = Path(geode_functions.upload_file_path(params.filename))
    _check_time_series_extension(file_path.name)
    additional_files = GeodeBRep.time_series_additional_files(str(file_path))
    # Uploads always land under the time series file's folder:
    # files referenced outside of it could never be provided
    if any(
        not _resolved_path(file.filename, file_path).is_relative_to(file_path.parent)
        for file in [*additional_files.mandatory_files, *additional_files.optional_files]
    ):
        flask.abort(400, f"{file_path.name} references files outside its folder")
    return schemas.TimeSeriesMissingFilesResponse.from_dict(
        _missing_files(additional_files, file_path)
    )


@typed_route(routes, schemas.validate_route)
def validate_object(params: schemas.Validate) -> schemas.ValidateResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    validity = geode_object.validate()
    return schemas.ValidateResponse(
        is_valid=validity.nb_issues() == 0,
        nb_issues=validity.nb_issues(),
        issues=validity.invalidities,
    )


@typed_route(routes, schemas.geode_objects_and_output_extensions_route)
def geode_objects_and_output_extensions(
    params: schemas.GeodeObjectsAndOutputExtensions,
) -> schemas.GeodeObjectsAndOutputExtensionsResponse:
    file_path = geode_functions.upload_file_path(params.filename)
    loaded_objects = geode_functions.geode_object_from_string(params.geode_object_type).load(
        file_path
    )
    if not loaded_objects:
        flask.abort(400, f"No {params.geode_object_type} object found in {params.filename}")
    geode_object = loaded_objects[0]
    geode_objects_and_output_extensions = geode_functions.geode_object_output_extensions(
        geode_object
    )
    return schemas.GeodeObjectsAndOutputExtensionsResponse(
        geode_objects_and_output_extensions={
            str(object_type): extensions
            for object_type, extensions in geode_objects_and_output_extensions.items()
        }
    )


@typed_route(routes, schemas.light_viewable_route)
def light_viewable(params: schemas.LightViewable) -> schemas.LightViewableResponse:
    data = geode_functions.get_data_info(params.id)
    return schemas.LightViewableResponse.from_dict(utils_functions.light_viewable_response(data))


@typed_route(routes, schemas.save_viewable_file_route)
def save_viewable_file(
    params: schemas.SaveViewableFile,
) -> schemas.SaveViewableFileResponse:
    return schemas.SaveViewableFileResponse.from_dict(
        {
            "data": utils_functions.generate_files_from_file(
                geode_object_type=geode_object_type(params.geode_object_type),
                input_file=params.filename,
            )
        }
    )


@typed_route(routes, schemas.apply_time_series_route)
def apply_time_series(
    params: schemas.ApplyTimeSeries,
) -> schemas.ApplyTimeSeriesResponse:
    data = geode_functions.get_data_info(params.id)
    _check_time_series_extension(params.filename)
    if data.geode_object_type != GeodeBRep.geode_object_type():
        flask.abort(400, f"{data.geode_object_type} is not a BRep: time series cannot be applied")
    background_save.wait_saved("save_native", params.id)
    geode_object = GeodeBRep.load_one(geode_functions.data_file_path(params.id, data.native_file))
    # Applied in memory first: if OpenGeode fails, nothing is written.
    geode_object.load_time_series(geode_functions.upload_file_path(params.filename))
    utils_functions.save_all_viewables_and_return_info(
        geode_object, data, geode_functions.data_file_path(params.id)
    )
    return schemas.ApplyTimeSeriesResponse()


@typed_route(routes, schemas.texture_coordinates_route)
def texture_coordinates(
    params: schemas.TextureCoordinates,
) -> schemas.TextureCoordinatesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeSurfaceMesh2D | GeodeSurfaceMesh3D):
        flask.abort(400, f"{params.id} is not a GeodeSurfaceMesh")
    texture_coordinates = geode_object.texture_manager().texture_names()
    return schemas.TextureCoordinatesResponse(texture_coordinates=texture_coordinates)


def _attribute_ids_for_name(
    attribute_manager: og.AttributeManager, attribute_name: str
) -> list[og.uuid]:
    time_steps = attribute_manager.time_steps(attribute_name)
    if time_steps:
        return [time_step.attribute_id for time_step in time_steps]
    attribute_ids = attribute_manager.attribute_ids_matching_name(attribute_name)
    if not isinstance(attribute_ids, list) or not attribute_ids:
        return []
    return attribute_ids[:1]


def _is_nan_no_value(no_value: object) -> bool:
    if isinstance(no_value, float):
        return math.isnan(no_value)
    if isinstance(no_value, list):
        return bool(no_value) and all(
            isinstance(value, float) and math.isnan(value) for value in no_value
        )
    return False


def _extract_valid_values_from_attribute(
    attribute_manager: og.AttributeManager,
    attribute_id: og.uuid,
    item_index: int,
) -> tuple[list[float], bool]:
    attribute = attribute_manager.find_generic_attribute(attribute_id)
    if (
        attribute is None
        or not attribute.is_genericable()
        or not attribute.properties().transferable
    ):
        return [], False

    nb_items = attribute.nb_items()
    default_values = getattr(attribute, "default_values", None)
    no_value = default_values().no_value if default_values else None
    if no_value is None and ("Point" in attribute.type() or "Vector" in attribute.type()):
        no_value = [0.0] * nb_items

    value_getter = getattr(
        attribute,
        "value",
        lambda element_index: [
            attribute.generic_item_value(element_index, i) for i in range(nb_items)
        ],
    )

    item_value = attribute.generic_item_value
    values = [
        item_value(element_index, item_index)
        for element_index in range(attribute_manager.nb_elements())
    ]
    # A NaN no value never compares equal: the isnan filter alone removes it
    if no_value is None or _is_nan_no_value(no_value):
        valid_values = [value for value in values if not math.isnan(value)]
        return valid_values, len(valid_values) != len(values)
    valid_values = [
        value
        for element_index, value in enumerate(values)
        if not math.isnan(value) and value_getter(element_index) != no_value
    ]
    return valid_values, len(valid_values) != len(values)


def extract_valid_attribute_values(
    attribute_manager: og.AttributeManager,
    attribute_name: str,
    item_index: int,
) -> tuple[list[float], bool]:
    valid_values: list[float] = []
    has_nan = False
    for attribute_id in _attribute_ids_for_name(attribute_manager, attribute_name):
        step_values, step_has_nan = _extract_valid_values_from_attribute(
            attribute_manager, attribute_id, item_index
        )
        valid_values.extend(step_values)
        has_nan = has_nan or step_has_nan
    return valid_values, has_nan


def _common_time_steps(
    attribute_managers: list[og.AttributeManager], attribute_name: str
) -> list[float] | None:
    times = [time_step.time for time_step in attribute_managers[0].time_steps(attribute_name)]
    for attribute_manager in attribute_managers[1:]:
        other_times = [time_step.time for time_step in attribute_manager.time_steps(attribute_name)]
        if other_times != times:
            return None
    return times


def _attribute_ranges(
    attribute_managers: list[og.AttributeManager],
    attribute_name: str,
    nb_items: int,
) -> tuple[list[float], list[float], bool]:
    min_values: list[float] = []
    max_values: list[float] = []
    attribute_has_nan = False
    for item_index in range(nb_items):
        valid_values: list[float] = []
        for attribute_manager in attribute_managers:
            extracted_values, has_nan = extract_valid_attribute_values(
                attribute_manager, attribute_name, item_index
            )
            valid_values.extend(extracted_values)
            attribute_has_nan = attribute_has_nan or has_nan
        if valid_values:
            min_values.append(min(valid_values))
            max_values.append(max(valid_values))
    return min_values, max_values, attribute_has_nan


def attributes_metadata(
    manager: og.AttributeManager | list[og.AttributeManager],
) -> list[dict[str, str | int | list[float]]]:
    attribute_managers = manager if isinstance(manager, list) else [manager]
    attributes: list[dict[str, str | int | list[float]]] = []
    first_manager = attribute_managers[0]
    listed_time_series: set[str] = set()
    for attribute_id in first_manager.attribute_ids():
        attribute = first_manager.find_generic_attribute(attribute_id)
        if attribute is None:
            continue
        attribute_name = attribute.name()
        if attribute_name is None or attribute_name in listed_time_series:
            continue
        if not attribute.is_genericable() or not attribute.properties().transferable:
            continue
        time_steps = _common_time_steps(attribute_managers, attribute_name)
        if time_steps is None:
            continue
        if time_steps:
            listed_time_series.add(attribute_name)
        series_id = (
            first_manager.time_steps(attribute_name)[0].attribute_id.string()
            if time_steps
            else attribute_id.string()
        )
        attributes.append(
            {
                "attribute_name": attribute_name,
                "attribute_id": series_id,
                "nb_items": attribute.nb_items(),
                "time_steps": time_steps,
            }
        )
    return attributes


def _attribute_nb_items(attribute_manager: og.AttributeManager, attribute_name: str) -> int:
    attribute_ids = _attribute_ids_for_name(attribute_manager, attribute_name)
    if not attribute_ids:
        return 0
    attribute = attribute_manager.find_generic_attribute(attribute_ids[0])
    return attribute.nb_items() if attribute is not None else 0


def attributes_range(
    attribute_managers: list[og.AttributeManager], attribute_name: str
) -> dict[str, list[float] | bool]:
    nb_items = min(
        (
            _attribute_nb_items(attribute_manager, attribute_name)
            for attribute_manager in attribute_managers
        ),
        default=0,
    )
    min_values, max_values, no_data = _attribute_ranges(
        attribute_managers, attribute_name, nb_items
    )
    return {"min_values": min_values, "max_values": max_values, "no_data": no_data}


@typed_route(routes, schemas.vertex_attribute_names_route)
def vertex_attribute_names(
    params: schemas.VertexAttributeNames,
) -> schemas.VertexAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeMesh):
        flask.abort(400, f"{params.id} is not a GeodeMesh")
    attribute_manager = geode_object.vertex_attribute_manager()
    return schemas.VertexAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(attribute_manager)}
    )


@typed_route(routes, schemas.vertex_attribute_range_route)
def vertex_attribute_range(
    params: schemas.VertexAttributeRange,
) -> schemas.VertexAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeMesh):
        flask.abort(400, f"{params.id} is not a GeodeMesh")
    attribute_manager = geode_object.vertex_attribute_manager()
    return schemas.VertexAttributeRangeResponse.from_dict(
        attributes_range([attribute_manager], params.attribute_name)
    )


@typed_route(routes, schemas.cell_attribute_names_route)
def cell_attribute_names(
    params: schemas.CellAttributeNames,
) -> schemas.CellAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeGrid2D | GeodeGrid3D):
        flask.abort(400, f"{params.id} is not a GeodeGrid")
    attribute_manager = geode_object.cell_attribute_manager()
    return schemas.CellAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(attribute_manager)}
    )


@typed_route(routes, schemas.cell_attribute_range_route)
def cell_attribute_range(
    params: schemas.CellAttributeRange,
) -> schemas.CellAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeGrid2D | GeodeGrid3D):
        flask.abort(400, f"{params.id} is not a GeodeGrid")
    attribute_manager = geode_object.cell_attribute_manager()
    return schemas.CellAttributeRangeResponse.from_dict(
        attributes_range([attribute_manager], params.attribute_name)
    )


@typed_route(routes, schemas.polygon_attribute_names_route)
def polygon_attribute_names(
    params: schemas.PolygonAttributeNames,
) -> schemas.PolygonAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeSurfaceMesh2D | GeodeSurfaceMesh3D):
        flask.abort(400, f"{params.id} is not a GeodeSurfaceMesh")
    attribute_manager = geode_object.polygon_attribute_manager()
    return schemas.PolygonAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(attribute_manager)}
    )


@typed_route(routes, schemas.polygon_attribute_range_route)
def polygon_attribute_range(
    params: schemas.PolygonAttributeRange,
) -> schemas.PolygonAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeSurfaceMesh2D | GeodeSurfaceMesh3D):
        flask.abort(400, f"{params.id} is not a GeodeSurfaceMesh")
    attribute_manager = geode_object.polygon_attribute_manager()
    return schemas.PolygonAttributeRangeResponse.from_dict(
        attributes_range([attribute_manager], params.attribute_name)
    )


@typed_route(routes, schemas.polyhedron_attribute_names_route)
def polyhedron_attribute_names(
    params: schemas.PolyhedronAttributeNames,
) -> schemas.PolyhedronAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeSolidMesh3D):
        flask.abort(400, f"{params.id} is not a GeodeSolidMesh")
    attribute_manager = geode_object.polyhedron_attribute_manager()
    return schemas.PolyhedronAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(attribute_manager)}
    )


@typed_route(routes, schemas.polyhedron_attribute_range_route)
def polyhedron_attribute_range(
    params: schemas.PolyhedronAttributeRange,
) -> schemas.PolyhedronAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeSolidMesh3D):
        flask.abort(400, f"{params.id} is not a GeodeSolidMesh")
    attribute_manager = geode_object.polyhedron_attribute_manager()
    return schemas.PolyhedronAttributeRangeResponse.from_dict(
        attributes_range([attribute_manager], params.attribute_name)
    )


@typed_route(routes, schemas.edge_attribute_names_route)
def edge_attribute_names(
    params: schemas.EdgeAttributeNames,
) -> schemas.EdgeAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeGraph):
        flask.abort(400, f"{params.id} does not have edges")
    attribute_manager = geode_object.edge_attribute_manager()
    return schemas.EdgeAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(attribute_manager)}
    )


@typed_route(routes, schemas.edge_attribute_range_route)
def edge_attribute_range(
    params: schemas.EdgeAttributeRange,
) -> schemas.EdgeAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeGraph):
        flask.abort(400, f"{params.id} does not have edges")
    attribute_manager = geode_object.edge_attribute_manager()
    return schemas.EdgeAttributeRangeResponse.from_dict(
        attributes_range([attribute_manager], params.attribute_name)
    )


@typed_route(routes, schemas.model_component_vertex_attribute_names_route)
def model_component_vertex_attribute_names(
    params: schemas.ModelComponentVertexAttributeNames,
) -> schemas.ModelComponentVertexAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().vertex_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentMesh,
        )
    ]
    return schemas.ModelComponentVertexAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(managers)}
    )


@typed_route(routes, schemas.model_component_vertex_attribute_range_route)
def model_component_vertex_attribute_range(
    params: schemas.ModelComponentVertexAttributeRange,
) -> schemas.ModelComponentVertexAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().vertex_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentMesh,
        )
    ]
    return schemas.ModelComponentVertexAttributeRangeResponse.from_dict(
        attributes_range(managers, params.attribute_name)
    )


@typed_route(routes, schemas.model_component_edge_attribute_names_route)
def model_component_edge_attribute_names(
    params: schemas.ModelComponentEdgeAttributeNames,
) -> schemas.ModelComponentEdgeAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().edge_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentLine,
        )
    ]
    return schemas.ModelComponentEdgeAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(managers)}
    )


@typed_route(routes, schemas.model_component_edge_attribute_range_route)
def model_component_edge_attribute_range(
    params: schemas.ModelComponentEdgeAttributeRange,
) -> schemas.ModelComponentEdgeAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().edge_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentLine,
        )
    ]
    return schemas.ModelComponentEdgeAttributeRangeResponse.from_dict(
        attributes_range(managers, params.attribute_name)
    )


@typed_route(routes, schemas.model_component_polygon_attribute_names_route)
def model_component_polygon_attribute_names(
    params: schemas.ModelComponentPolygonAttributeNames,
) -> schemas.ModelComponentPolygonAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().polygon_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentSurface,
        )
    ]
    return schemas.ModelComponentPolygonAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(managers)}
    )


@typed_route(routes, schemas.model_component_polygon_attribute_range_route)
def model_component_polygon_attribute_range(
    params: schemas.ModelComponentPolygonAttributeRange,
) -> schemas.ModelComponentPolygonAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().polygon_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentSurface,
        )
    ]
    return schemas.ModelComponentPolygonAttributeRangeResponse.from_dict(
        attributes_range(managers, params.attribute_name)
    )


@typed_route(routes, schemas.model_component_polyhedron_attribute_names_route)
def model_component_polyhedron_attribute_names(
    params: schemas.ModelComponentPolyhedronAttributeNames,
) -> schemas.ModelComponentPolyhedronAttributeNamesResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().polyhedron_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentBlock,
        )
    ]
    return schemas.ModelComponentPolyhedronAttributeNamesResponse.from_dict(
        {"attributes": attributes_metadata(managers)}
    )


@typed_route(routes, schemas.model_component_polyhedron_attribute_range_route)
def model_component_polyhedron_attribute_range(
    params: schemas.ModelComponentPolyhedronAttributeRange,
) -> schemas.ModelComponentPolyhedronAttributeRangeResponse:
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    managers = [
        component.mesh().polyhedron_attribute_manager()
        for component_id in params.component_ids
        if isinstance(
            (component := geode_object.component(og.uuid(component_id))),
            ComponentBlock,
        )
    ]
    return schemas.ModelComponentPolyhedronAttributeRangeResponse.from_dict(
        attributes_range(managers, params.attribute_name)
    )


def _element_attribute_managers(
    mesh: og.VertexSet,
) -> list[tuple[str, og.AttributeManager]]:
    """Attribute managers of a component mesh, its elements before its vertices."""
    managers: list[tuple[str, og.AttributeManager]] = []
    for element_type in ("polyhedron", "polygon", "edge"):
        method = getattr(mesh, f"{element_type}_attribute_manager", None)
        if method is not None:
            managers.append((element_type, method()))
    managers.append(("vertex", mesh.vertex_attribute_manager()))
    return managers


def _physical_property_component(
    component_id: og.uuid,
    attribute_manager: og.AttributeManager,
    attribute_id: og.uuid,
    nb_items: int,
) -> schemas.model_physical_properties.PhysicalPropertyComponent:
    min_values: list[float | None] = []
    max_values: list[float | None] = []
    for item_index in range(nb_items):
        values, _ = _extract_valid_values_from_attribute(
            attribute_manager, attribute_id, item_index
        )
        # An item without any value (e.g. a free displacement axis) is None: NaN is not JSON
        min_values.append(min(values) if values else None)
        max_values.append(max(values) if values else None)
    return schemas.model_physical_properties.PhysicalPropertyComponent(
        geode_id=component_id.string(),
        min_values=min_values,
        max_values=max_values,
    )


def _physical_property(
    model: GeodeBRep,
    name: og.PhysicalPropertyName,
) -> schemas.model_physical_properties.PhysicalProperty | None:
    """The components carrying a physical property, with their value range per item.

    The attribute is searched on the element managers first, then on the vertices: the
    physical property only records the component type, not the mesh element. The first
    component carrying it sets the element: the others are only read on that element, a
    component carrying it on another one is left out.
    """
    info = model.brep.physical_property_info(name)
    component_type = info.component_type.get()
    attribute_id = info.attribute_id
    element_type: str | None = None
    attribute_name = ""
    nb_items = 1
    components: list[schemas.model_physical_properties.PhysicalPropertyComponent] = []
    for registry_type, component_ids in model.mesh_components().items():
        if registry_type.get() != component_type:
            continue
        for component_id in component_ids:
            component = model.component(component_id)
            if not isinstance(component, ComponentMesh):
                continue
            for element, attribute_manager in _element_attribute_managers(component.mesh()):
                if element_type is not None and element != element_type:
                    continue
                attribute = attribute_manager.find_generic_attribute(attribute_id)
                if attribute is None:
                    continue
                if element_type is None:
                    element_type = element
                    attribute_name = attribute.name() or name.name
                    nb_items = attribute.nb_items()
                components.append(
                    _physical_property_component(
                        component_id, attribute_manager, attribute_id, nb_items
                    )
                )
                break
    if element_type is None:
        return None
    return schemas.model_physical_properties.PhysicalProperty(
        name=name.name,
        component_type=schemas.model_physical_properties.ComponentType(component_type),
        attribute_id=attribute_id.string(),
        attribute_name=attribute_name,
        element_type=schemas.model_physical_properties.ElementType(element_type),
        nb_items=nb_items,
        components=components,
    )


@typed_route(routes, schemas.model_physical_properties_route)
def model_physical_properties(
    params: schemas.ModelPhysicalProperties,
) -> schemas.ModelPhysicalPropertiesResponse:
    """Physical properties of a model and the values of the components carrying them."""
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeModel):
        flask.abort(400, f"{params.id} is not a GeodeModel")
    physical_properties: list[schemas.model_physical_properties.PhysicalProperty] = []
    # Only BReps (and the models built on them) carry physical properties
    if isinstance(geode_object, GeodeBRep):
        for name in og.PhysicalPropertyName:
            if not geode_object.brep.has_physical_property(name):
                continue
            physical_property = _physical_property(geode_object, name)
            if physical_property is not None:
                physical_properties.append(physical_property)
    return schemas.ModelPhysicalPropertiesResponse(physical_properties=physical_properties)


@typed_route(routes, schemas.horizon_stack_info_route)
def horizon_stack_info(params: schemas.HorizonStackInfo) -> schemas.HorizonStackInfoResponse:
    """Horizons and stratigraphic units of a horizon stack, top to bottom."""
    geode_object = geode_functions.load_geode_object(params.id)
    if not isinstance(geode_object, GeodeHorizonStack3D):
        flask.abort(400, f"{params.id} is not a HorizonStack3D")
    stack = geode_object.horizon_stack
    return schemas.HorizonStackInfoResponse(
        horizons=[
            schemas.horizon_stack_info.Horizon(id=horizon.id().string(), name=horizon.name() or "")
            for horizon in stack.top_to_bottom_horizons()
        ],
        units=[
            schemas.horizon_stack_info.Unit(id=unit.id().string(), name=unit.name() or "")
            for unit in stack.top_to_bottom_units()
        ],
    )


@typed_route(routes, schemas.ping_route)
def ping(_params: schemas.Ping) -> schemas.PingResponse:
    flask.current_app.config.update(LAST_PING_TIME=time.time())
    return schemas.PingResponse(message="Flask server is running")


@typed_route(routes, schemas.kill_route)
def kill(_params: schemas.Kill) -> schemas.KillResponse:
    logger.info("Manual server kill, shutting down...")
    utils_functions.teardown_request(flask.current_app)
    Timer(0.5, _exit_once_saves_recorded).start()
    return schemas.KillResponse(message="Flask server is dead")


def _exit_once_saves_recorded() -> None:
    # Unrecorded outcomes would leave other processes waiting for tasks that never end
    background_save.drain_save_records()
    os._exit(0)


@contextlib.contextmanager
def _database_copy_transaction(database: Path) -> Generator[Session]:
    """Transaction on a copy of the project database, committed at the end."""
    engine = create_engine(f"sqlite:///{database}")
    try:
        with Session(engine) as session, session.begin():
            yield session
    finally:
        engine.dispose()


def _copy_database(
    source: Path, destination: Path
) -> tuple[list[str], list[tuple[str, BackgroundTaskKind, str]]]:
    """Consistent copy of the project database, even while it is in use.

    Returns its data ids and its save tasks (id, kind, data id). The tasks are deleted from the
    copy: runtime state of this session.
    """
    with (
        contextlib.closing(sqlite3.connect(source)) as source_connection,
        contextlib.closing(sqlite3.connect(destination)) as destination_connection,
    ):
        source_connection.backup(destination_connection)
    tasks: list[tuple[str, BackgroundTaskKind, str]] = []
    with _database_copy_transaction(destination) as session:
        data_ids = list(session.scalars(select(Data.id)))
        # Absent from the database of an older project
        if inspect(session.connection()).has_table(BackgroundTask.__tablename__):
            query = select(BackgroundTask.id, BackgroundTask.kind, BackgroundTask.data_id)
            tasks = list(session.execute(query).tuples().all())
            session.execute(delete(BackgroundTask))
    return data_ids, tasks


def _remove_from_database_copy(database: Path, data_ids: set[str]) -> None:
    """Delete the rows of data_ids from a copy of the project database."""
    with _database_copy_transaction(database) as session:
        session.execute(delete(Data).where(Data.id.in_(data_ids)))


def _file_chunks(path: Path) -> Generator[bytes]:
    # Opened by the generator: a response closed before being read opens nothing
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            yield chunk


def _without_length(response: flask.Response, path: Path) -> flask.Response:
    # Cloud Run refuses fixed-length responses over 32 MiB. waitress gives a length to the file
    # wrapper of send_file: a generator has none, it is sent in chunks
    response.close()
    response.response = _file_chunks(path)
    del response.headers["Content-Length"]
    return response


@raw_route(routes, schemas.export_project_route)
def export_project() -> flask.Response:
    params = parse_params(schemas.export_project_route)

    project_folder: str = flask.current_app.config["DATA_FOLDER_PATH"]
    Path(project_folder).mkdir(parents=True, exist_ok=True)

    filename: str = werkzeug.utils.secure_filename(Path(params.filename).name)
    if not filename.lower().endswith(".vease"):
        flask.abort(400, "Requested filename must end with .vease")
    export_vease_path = Path(project_folder) / filename

    database_root_path = Path(project_folder) / "project.db"
    with tempfile.TemporaryDirectory() as folder:
        exported_database = Path(folder) / "project.db"
        data_ids: list[str] = []
        tasks: list[tuple[str, BackgroundTaskKind, str]] = []
        if database_root_path.is_file():
            # One snapshot: data committed after the copy is not exported, and the saves waited
            # for are the ones of the copy
            data_ids, tasks = _copy_database(database_root_path, exported_database)
        # Basemaps are rebuilt from the project style: neither their rows nor their tiles
        # are exported
        basemap_ids = {data_id for data_id in data_ids if basemap_tiles.is_basemap(data_id)}
        exported_ids = [data_id for data_id in data_ids if data_id not in basemap_ids]
        # The native files and the light viewables are in the data folders: exported once saved
        for kind in get_args(BackgroundTaskKind):
            background_save.wait_saves_of(
                kind,
                exported_ids,
                {
                    task_id: data_id
                    for task_id, task_kind, data_id in tasks
                    if task_kind == kind and data_id in exported_ids
                },
            )

        with zipfile.ZipFile(export_vease_path, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            if exported_database.is_file():
                _remove_from_database_copy(exported_database, basemap_ids)
                zip_file.write(exported_database, "project.db")

            for data_id in exported_ids:
                base_dir = Path(project_folder) / data_id
                if base_dir.is_dir():
                    for file_path in base_dir.rglob("*"):
                        # A native file being written, or left by a save that crashed
                        if file_path.name.startswith(background_save.NATIVE_TEMP_FILE_PREFIX):
                            continue
                        if file_path.is_file():
                            relative_path = file_path.relative_to(base_dir)
                            zip_file.write(file_path, Path(data_id) / relative_path)

            zip_file.writestr("snapshot.json", flask.json.dumps(params.snapshot))

    response = utils_functions.send_file(project_folder, [str(export_vease_path)], filename)
    return _without_length(response, export_vease_path.resolve())


def _uploaded_vease_file() -> FileStorage:
    zip_file = flask.request.files["file"]
    if zip_file.filename is None:
        flask.abort(400, "Filename is required")
    filename = werkzeug.utils.secure_filename(Path(zip_file.filename).name)
    if not filename.lower().endswith(".vease"):
        flask.abort(400, "Uploaded file must be a .vease")
    return zip_file


def _uploaded_vease_path() -> Path:
    """File named by the JSON body, sent beforehand to upload_file."""
    filename = parse_params(schemas.import_project_route).filename
    if filename is None:
        flask.abort(400, "No .vease file provided under 'file' or 'filename'")
    if not filename.lower().endswith(".vease"):
        flask.abort(400, "Uploaded file must be a .vease")
    path = Path(geode_functions.upload_file_path(filename))
    if not path.is_file():
        flask.abort(400, f"Uploaded file not found: {filename}")
    return path


def _reset_data_folder(data_folder_path: Path) -> None:
    # 423 Locked bypass : remove stopped requests
    connection.close_database()

    try:
        if data_folder_path.exists():
            for item in data_folder_path.iterdir():
                # Not data: the owner locks of the running microservices
                if item.name == background_save.OWNERS_FOLDER:
                    continue
                if item.is_dir() and not item.is_symlink():
                    utils_functions.remove_data_folder(item.name, item)
                else:
                    item.unlink()
        else:
            data_folder_path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        flask.abort(423, "Project files are locked; cannot overwrite")


def _open_project_database(project_folder: Path) -> list[Data]:
    database_root_path = project_folder / "project.db"
    connection.init_database(database_root_path, create_tables=False)
    # Absent from the database of an older project
    BackgroundTask.ensure_table()
    # Tasks of the exporting session: none of them runs here
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask))

    try:
        with get_session() as session:
            return session.query(Data).all()
    except OperationalError:
        connection.init_database(database_root_path, create_tables=True)
        with get_session() as session:
            return session.query(Data).all()


def _regenerate_missing_viewables(rows: list[Data]) -> None:
    with get_session() as session:
        for data in rows:
            data_path = geode_functions.data_file_path(data.id)
            viewable_name = data.viewable_file
            if viewable_name:
                vpath = Path(geode_functions.data_file_path(data.id, viewable_name))
                viewable_dir = Path(data_path) / "viewable"
                has_components = viewable_dir.is_dir() and any(viewable_dir.iterdir())
                if vpath.is_file() and (data.viewer_object_type != "model" or has_components):
                    continue

            native_file = str(data.native_file or "")
            if not native_file:
                continue

            native_full = geode_functions.data_file_path(data.id, native_file)
            if not Path(native_full).is_file():
                continue

            geode_object = geode_functions.geode_object_from_string(
                data.geode_object_type
            ).load_one(native_full)
            utils_functions.save_all_viewables_and_return_info(geode_object, data, data_path)
        session.commit()


def _read_snapshot(zip_archive: zipfile.ZipFile) -> dict[str, object]:
    try:
        raw = zip_archive.read("snapshot.json").decode("utf-8")
    except KeyError:
        return {}
    snapshot = flask.json.loads(raw)
    if not isinstance(snapshot, dict):
        flask.abort(400, "Vease file snapshot is not an object")
    return snapshot


# What zipfile and json raise on a content they cannot read
UNREADABLE_VEASE_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    NotImplementedError,  # unknown compression
    RuntimeError,  # encrypted entry
    ValueError,
)


def _check_vease(vease: Path | typing.IO[bytes], project_folder: Path) -> dict[str, object]:
    """Refuses an archive which cannot be imported, returns its snapshot."""
    try:
        with zipfile.ZipFile(vease) as zip_archive:
            members = zip_archive.namelist()
            for member in members:
                if not (project_folder / member).resolve().is_relative_to(project_folder):
                    flask.abort(400, "Vease file contains unsafe paths")
            if "project.db" not in members:
                flask.abort(400, "Missing project.db at project root")
            # Reads every entry to check its CRC
            try:
                corrupt_member = zip_archive.testzip()
            # Raised by bz2 on damaged data
            except OSError:
                flask.abort(400, "Vease file is corrupt")
            if corrupt_member is not None:
                flask.abort(400, "Vease file is corrupt")
            return _read_snapshot(zip_archive)
    except UNREADABLE_VEASE_ERRORS:
        flask.abort(400, "Vease file is corrupt or not readable")


def _import_vease(vease: Path | typing.IO[bytes]) -> flask.Response:
    data_folder_path = Path(flask.current_app.config["DATA_FOLDER_PATH"])
    project_folder = data_folder_path.resolve()
    # Before the reset: a refused file leaves the open project as is
    snapshot = _check_vease(vease, project_folder)
    # Recorded meanwhile, the outcome of a save could reopen the database being replaced:
    # it is recorded after, in the imported one
    with background_save.save_records_paused():
        _reset_data_folder(data_folder_path)

        with zipfile.ZipFile(vease) as zip_archive:
            zip_archive.extractall(project_folder)
        rows = _open_project_database(project_folder)
        _regenerate_missing_viewables(rows)
    return flask.make_response(schemas.ImportProjectResponse(snapshot=snapshot).to_dict(), 200)


@raw_route(routes, schemas.import_project_route)
def import_project() -> flask.Response:
    # Cloud Run refuses requests over 32 MiB: larger projects are first sent in chunks to
    # upload_file, then named in a JSON body
    if "file" in flask.request.files:
        stream = _uploaded_vease_file().stream
        stream.seek(0)
        return _import_vease(stream)
    vease_path = _uploaded_vease_path()
    try:
        return _import_vease(vease_path)
    finally:
        vease_path.unlink(missing_ok=True)


@typed_route(routes, schemas.geode_object_inheritance_route)
def geode_object_inheritance(
    params: schemas.GeodeObjectInheritance,
) -> schemas.GeodeObjectInheritanceResponse:
    geode_object_type = params.geode_object_type
    target_class = geode_functions.geode_object_from_string(geode_object_type)

    def get_all_bases(geode_class: type) -> set[type]:
        bases = set()
        for base_class in geode_class.__bases__:
            if base_class is not object:
                bases.add(base_class)
                bases.update(get_all_bases(base_class))
        return bases

    def get_all_subclasses(geode_class: type) -> set[type]:
        subclasses: set[type] = set()
        subclass_class: type
        for subclass_class in geode_class.__subclasses__():
            subclasses.add(subclass_class)
            subclasses.update(get_all_subclasses(subclass_class))
        return subclasses

    # Extract all related Geode classes (parents and children)
    base_classes = get_all_bases(target_class)
    subclass_classes = get_all_subclasses(target_class)

    # Filter GeodeObjectType to only include registered related objects, excluding target
    parents: list[GeodeObjectType] = []
    children: list[GeodeObjectType] = []
    for geode_object_type_str, geode_class in geode_objects.items():
        if geode_class == target_class:
            continue
        if geode_class in base_classes:
            parents.append(geode_object_type_str)
        if geode_class in subclass_classes:
            children.append(geode_object_type_str)

    return schemas.GeodeObjectInheritanceResponse(parents=parents, children=children)
