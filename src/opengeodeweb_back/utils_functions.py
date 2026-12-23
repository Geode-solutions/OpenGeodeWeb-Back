from __future__ import annotations

# Standard library imports
import base64
import contextlib
import hashlib
import logging
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fastjsonschema  # type: ignore[import-untyped]

# Third party imports
import flask
import opengeode as og
from defusedxml.ElementTree import parse
from opengeodeweb_microservice.database.connection import (
    DatabaseNotInitializedError,
    get_session,
)
from opengeodeweb_microservice.database.data import Data
from opengeodeweb_microservice.schemas import ErrorResponse, SchemaDict

# Local application imports
from . import geode_functions
from .background_save import (
    forget_saves,
    save_light_viewable_in_background,
    save_native_in_background,
    wait_saved,
)
from .crs.crs_functions import active_crs
from .crs.crs_listing import default_crs
from .exception_description import exception_description
from .geode_objects import geode_objects
from .geode_objects.geode_model import GeodeModel
from .geode_objects.geode_vertex_set import GeodeVertexSet

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
    from werkzeug.exceptions import HTTPException

    from .geode_objects.geode_object import GeodeObject


def increment_request_counter(current_app: flask.Flask) -> None:
    if "REQUEST_COUNTER" in current_app.config:
        request_counter = int(current_app.config.get("REQUEST_COUNTER", 0))
        request_counter += 1
        current_app.config.update(REQUEST_COUNTER=request_counter)


def decrement_request_counter(current_app: flask.Flask) -> None:
    if "REQUEST_COUNTER" in current_app.config:
        request_counter = int(current_app.config.get("REQUEST_COUNTER", 0))
        request_counter -= 1
        current_app.config.update(REQUEST_COUNTER=request_counter)


def update_last_request_time(current_app: flask.Flask) -> None:
    if "LAST_REQUEST_TIME" in current_app.config:
        current_app.config.update(LAST_REQUEST_TIME=time.time())


def terminate_session(exception: BaseException | None) -> None:
    # The database is closed while import_project replaces the project files, and may be
    # reopened during the request: the session to end is the one of the current database
    with contextlib.suppress(DatabaseNotInitializedError):
        session = get_session()
        if exception is None:
            session.commit()
        else:
            session.rollback()
        session.close()


def before_request(current_app: flask.Flask) -> None:
    # No session here: requests that do not use the database (ping) must answer while
    # import_project has it closed, the others fail on their own get_session()
    increment_request_counter(current_app)
    flask.g.start_time = time.perf_counter()


def teardown_request(current_app: flask.Flask, exception: BaseException | None = None) -> None:
    decrement_request_counter(current_app)
    update_last_request_time(current_app)
    terminate_session(exception)
    if flask.has_request_context():
        if hasattr(flask.g, "start_time"):
            duration = time.perf_counter() - flask.g.start_time
            logger.info("Request to %s completed in %.3fs", flask.request.endpoint, duration)
        else:
            logger.info("Request to %s completed", flask.request.endpoint)


def kill_task(current_app: flask.Flask) -> bool:
    request_counter = int(current_app.config.get("REQUEST_COUNTER", 0))
    last_ping_time = float(current_app.config.get("LAST_PING_TIME", 0))
    last_request_time = float(current_app.config.get("LAST_REQUEST_TIME", 0))
    minutes_before_timeout = float(current_app.config.get("MINUTES_BEFORE_TIMEOUT", 0))
    current_time = time.time()
    minutes_since_last_request = (current_time - last_request_time) / 60
    minutes_since_last_ping = (current_time - last_ping_time) / 60
    logger.debug(
        "kill_task: request_counter=%s minutes_before_timeout=%s "
        "minutes_since_last_ping=%s minutes_since_last_request=%s",
        request_counter,
        minutes_before_timeout,
        minutes_since_last_ping,
        minutes_since_last_request,
    )
    if request_counter > 1:
        return False
    if minutes_before_timeout == 0:
        return False
    if minutes_since_last_ping > minutes_before_timeout:
        return True
    return minutes_since_last_request > minutes_before_timeout


def versions(list_packages: list[str]) -> list[dict[str, str]]:
    return [
        {"package": package, "version": metadata.distribution(package).version}
        for package in list_packages
    ]


# Compiled request validators, by schema identity. The schema is stored too:
# it keeps its id from being reused.
_request_validators: dict[int, tuple[SchemaDict, Callable[[Any], Any]]] = {}


def _request_validator(schema: SchemaDict) -> Callable[[Any], Any]:
    cached = _request_validators.get(id(schema))
    if cached is None:
        cached = (schema, fastjsonschema.compile(schema))
        _request_validators[id(schema)] = cached
    return cached[1]


def validate_request(request: flask.Request, schema: SchemaDict) -> dict[str, Any]:
    json_data = request.get_json(force=True, silent=True)

    if json_data is None:
        json_data = {}
    try:
        _request_validator(schema)(json_data)
    except fastjsonschema.JsonSchemaException as e:
        error_msg = str(e)
        logger.warning("Validation failed: %s", error_msg)
        flask.abort(400, error_msg)
    return json_data


def set_interval(
    function: Callable[[flask.Flask], None], seconds: float, args: flask.Flask
) -> threading.Timer:
    def function_wrapper() -> None:
        set_interval(function, seconds, args)
        function(args)

    timer = threading.Timer(seconds, function_wrapper)
    timer.daemon = True
    timer.start()
    return timer


def extension_from_filename(filename: str) -> str:
    return Path(filename).suffix[1:]


def send_file(upload_folder: str, saved_files: list[str], new_file_name: str) -> flask.Response:
    if len(saved_files) == 1:
        mimetype = "application/octet-binary"
    else:
        mimetype = "application/zip"
        new_file_name = Path(new_file_name).stem + ".zip"
        with zipfile.ZipFile(Path(upload_folder).resolve() / new_file_name, "w") as zip_file:
            for saved_file_path in saved_files:
                zip_file.write(
                    saved_file_path,
                    Path(saved_file_path).name,
                )

    response = flask.send_from_directory(
        directory=Path(upload_folder).resolve(),
        path=new_file_name,
        as_attachment=True,
        mimetype=mimetype,
    )
    response.headers["new-file-name"] = new_file_name
    response.headers["Access-Control-Expose-Headers"] = "new-file-name"

    return response


def handle_exception(exception: HTTPException) -> flask.Response:
    logger.error("Error: %s", exception)
    code = exception.code or 500
    error = ErrorResponse(
        code=code,
        name=exception.name,
        description=exception.description or "An error occurred",
    )
    response = flask.jsonify(error.to_dict())
    response.content_type = "application/json"
    response.status_code = code
    return response


def handle_unexpected_exception(exception: Exception) -> flask.Response:
    description = exception_description(exception)
    # A C++ data error usually comes from the data given by the user
    if isinstance(exception, og.OpenGeodeDataError):
        logger.warning("Data error: %s", description, exc_info=exception)
        code, name = 400, "Bad Request"
    else:
        logger.error("Unexpected error: %s", description, exc_info=exception)
        code, name = 500, "Internal Server Error"
    error = ErrorResponse(code=code, name=name, description=description)
    return flask.make_response(error.to_dict(), code)


def create_data_folder_from_id(data_id: str) -> str:
    base_data_folder = flask.current_app.config["DATA_FOLDER_PATH"]
    data_path = Path(base_data_folder) / data_id
    data_path.mkdir(parents=True, exist_ok=True)
    return str(data_path)


def _file_digest(file_path: str) -> str:
    with Path(file_path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _seeded_uuid(seed: str) -> og.uuid:
    return og.uuid(str(uuid.uuid5(uuid.NAMESPACE_OID, seed)))


def _seeded_uuids(seed: str, nb_objects: int) -> list[og.uuid]:
    """One distinct, deterministic uuid per object of a file holding several objects."""
    return [_seeded_uuid(f"{seed}:{index}") for index in range(1, nb_objects + 1)]


def content_based_uuid(file_path: str) -> og.uuid:
    return _seeded_uuid(_file_digest(file_path))


def content_based_uuids(file_path: str, nb_objects: int) -> list[og.uuid]:
    return _seeded_uuids(_file_digest(file_path), nb_objects)


def _uuid_to_flat_index(data_id: str, viewable_file: str | None) -> dict[str, int]:
    uuid_to_flat_index: dict[str, int] = {}
    if viewable_file:
        vtm_file_path = geode_functions.data_file_path(data_id, viewable_file)
        tree = parse(vtm_file_path)
        root = tree.find("vtkMultiBlockDataSet")
        if root is None:
            flask.abort(500, "Failed to read viewable file")
        for current_index, elem in enumerate(root.iter()):
            if "uuid" in elem.attrib and elem.tag == "DataSet":
                uuid_to_flat_index[elem.attrib["uuid"]] = current_index
    return uuid_to_flat_index


def _uuid_to_component_file(data_id: str, vtm_file: str) -> dict[str, Path]:
    """File of each mesh component listed in vtm_file, by component uuid."""
    vtm_file_path = Path(geode_functions.data_file_path(data_id, vtm_file))
    root = parse(vtm_file_path).find("vtkMultiBlockDataSet")
    if root is None:
        flask.abort(500, f"Failed to read {vtm_file}")
    return {
        elem.attrib["uuid"]: vtm_file_path.parent / elem.attrib["file"]
        for elem in root.iter("DataSet")
        if "uuid" in elem.attrib and "file" in elem.attrib
    }


def _has_points(component_file: Path) -> bool:
    """Read in the header of a VTK XML file, without its data."""
    with component_file.open("rb") as file:
        for line in file:
            if b"<Piece" in line:
                return b'NumberOfPoints="0"' not in line
    return False


def _uuid_to_light_viewable(
    data_id: str, light_viewable_file: str, viewable_file: str | None
) -> dict[str, str]:
    """Base64 light viewable of each mesh component the viewer draws, by component uuid.

    A block without mesh has a light viewable (its surfaces), but nothing in the viewer: sent, it
    would cover the surfaces of the model in the light view only.
    """
    component_files = _uuid_to_component_file(data_id, viewable_file) if viewable_file else {}
    return {
        component_id: base64.b64encode(light_file.read_bytes()).decode("ascii")
        for component_id, light_file in _uuid_to_component_file(
            data_id, light_viewable_file
        ).items()
        if component_id not in component_files or _has_points(component_files[component_id])
    }


def _mesh_components(model: GeodeModel, uuid_to_flat_index: dict[str, int]) -> list[dict[str, Any]]:
    model_mesh_components = model.mesh_components()
    mesh_components = []
    for mesh_component, ids in model_mesh_components.items():
        component_type = mesh_component.get()
        for component_id in ids:
            component = model.component(component_id)
            geode_id = component_id.string()
            component_name = component.name()
            if not component_name:
                component_name = geode_id
            block_id = uuid_to_flat_index[geode_id]
            boundaries = model.boundaries(component_id)
            boundaries_uuid = [boundary.id.string() for boundary in boundaries]
            internals = model.internals(component_id)
            internals_uuid = [internal.id.string() for internal in internals]
            mesh_component_object = {
                "block_id": block_id,
                "geode_id": geode_id,
                "name": component_name,
                "type": component_type,
                "boundaries": boundaries_uuid,
                "internals": internals_uuid,
                "is_active": component.is_active(),
            }
            mesh_components.append(mesh_component_object)
    return mesh_components


def _collection_components(model: GeodeModel) -> list[dict[str, Any]]:
    model_collection_components = model.collection_components()
    collection_components = []
    for collection_component, ids in model_collection_components.items():
        component_type = collection_component.get()
        for component_id in ids:
            component = model.component(component_id)
            geode_id = component_id.string()
            component_name = component.name()
            if not component_name:
                component_name = geode_id
            items = model.items(component_id)
            items_uuid = [item.id.string() for item in items]
            collection_component_object = {
                "geode_id": geode_id,
                "name": component_name,
                "type": component_type,
                "items": items_uuid,
                "is_active": component.is_active(),
            }
            collection_components.append(collection_component_object)
    return collection_components


def model_components(data_id: str, model: GeodeModel, viewable_file: str | None) -> dict[str, Any]:
    uuid_to_flat_index = _uuid_to_flat_index(data_id, viewable_file)
    return {
        "mesh_components": _mesh_components(model, uuid_to_flat_index),
        "collection_components": _collection_components(model),
    }


# Not "light_viewable": older projects stored a bounding box under that name
LIGHT_VIEWABLE_STEM = "simplified_viewable"


def light_viewable_filename(viewer_object_type: ViewerObjectType) -> str:
    """The light viewable of a model is an index of its mesh components files."""
    extension = "vtm" if viewer_object_type == "model" else "vtp"
    return f"{LIGHT_VIEWABLE_STEM}.{extension}"


def light_viewable_response(data: Data) -> dict[str, Any]:
    """Simplified light viewable of data: one file for a mesh, one per mesh component for a model.

    Waits for its background save; a missing file (e.g. a project saved before) is saved now.
    """
    if data.light_viewable_file is None:
        flask.abort(400, f"Data {data.id} has no light viewable")
    wait_saved("save_light_viewable", data.id)
    light_path = Path(geode_functions.data_file_path(data.id, data.light_viewable_file))
    if not light_path.is_file():
        # Saved like at the import: never written twice at once, nor by two processes
        save_light_viewable_in_background(
            geode_functions.load_geode_object(data.id),
            data.id,
            str(light_path.with_suffix("")),
        )
        wait_saved("save_light_viewable", data.id)
    if data.viewer_object_type == "model":
        return {
            "mesh_components": [
                {"geode_id": geode_id, "binary_light_viewable": light_viewable}
                for geode_id, light_viewable in _uuid_to_light_viewable(
                    data.id, data.light_viewable_file, data.viewable_file
                ).items()
            ]
        }
    return {"binary_light_viewable": base64.b64encode(light_path.read_bytes()).decode("ascii")}


def remove_data_folder(
    data_id: str, folder: str | Path | None = None, *, ignore_errors: bool = False
) -> None:
    """Remove the folder of data_id once its saves are done (by default its data folder).

    The save of another process is waited for too, then the tasks of data_id are deleted in the
    session of the caller. With the database closed (import_project), only the save of this
    process is waited for.
    """
    forget_saves(data_id)
    if folder is None:
        folder = geode_functions.data_file_path(data_id)
    shutil.rmtree(folder, ignore_errors=ignore_errors)


def save_all_viewables_and_return_info(
    geode_object: GeodeObject,
    data: Data,
    data_path: str,
) -> dict[str, Any]:
    # The bounding box answers at once, the simplified light viewable follows in background
    with ThreadPoolExecutor() as executor:
        tasks: list[tuple[Callable[[str], Any], str]] = []
        if geode_object.is_viewable():
            tasks.extend(
                [
                    (geode_object.save_viewable, str(Path(data_path) / "viewable")),
                    (
                        geode_object.save_bounding_box_viewable,
                        str(Path(data_path) / "bounding_box_viewable"),
                    ),
                ]
            )

        results = list(executor.map(lambda args: args[0](args[1]), tasks))
        if geode_object.is_viewable():
            viewable_path = results[0]
            bounding_box = Path(results[1]).read_bytes()
            binary_light_viewable_str = base64.b64encode(bounding_box).decode("ascii")
            data.viewable_file = Path(viewable_path).name
            data.light_viewable_file = light_viewable_filename(geode_object.viewer_object_type())
        else:
            binary_light_viewable_str = None
            data.viewable_file = None
            data.light_viewable_file = None

        data.native_file = f"native.{geode_object.native_extension()}"

        name = geode_object.identifier.name()
        if not name:
            flask.abort(400, "Geode object has no name defined.")

        response: dict[str, Any] = {
            "native_file": data.native_file,
            "id": data.id,
            "geode_id": data.geode_id,
            "name": name,
            "viewer_object_type": data.viewer_object_type,
            "is_viewable": geode_object.is_viewable(),
            "geode_object_type": data.geode_object_type,
        }
        if geode_object.is_viewable():
            response["viewable_file"] = data.viewable_file
            response["binary_light_viewable"] = binary_light_viewable_str
        if isinstance(geode_object, GeodeVertexSet):
            response["nb_vertices"] = geode_object.vertex_set.nb_vertices()
        if isinstance(geode_object, GeodeModel):
            response |= model_components(data.id, geode_object, data.viewable_file)
        crs = active_crs(geode_object)
        if crs is not None:
            response["crs"] = crs
        displayed_crs = default_crs(geode_object)
        if displayed_crs is not None:
            response["default_crs"] = displayed_crs
        save_native_in_background(geode_object, data.id, str(Path(data_path) / data.native_file))
        if geode_object.is_viewable():
            save_light_viewable_in_background(
                geode_object, data.id, str(Path(data_path) / LIGHT_VIEWABLE_STEM)
            )
        return response


def generate_files_from_object(
    geode_object: GeodeObject,
) -> dict[str, Any]:
    data = Data.create(
        geode_id=geode_object.identifier.id().string(),
        geode_object_type=geode_object.geode_object_type(),
        viewer_object_type=geode_object.viewer_object_type(),
        viewer_elements_type=geode_object.viewer_elements_type(),
    )
    data_path = create_data_folder_from_id(data.id)
    return save_all_viewables_and_return_info(geode_object, data, data_path)


def _name_loaded_objects(objects: Sequence[GeodeObject], input_file: str) -> None:
    # Each object keeps its own name; unnamed ones are named after the file
    stem = Path(input_file).stem
    for index, geode_object in enumerate(objects, start=1):
        if geode_object.identifier.name():
            continue
        name = stem if len(objects) == 1 else f"{stem}_{index}"
        geode_object.builder().set_name(name)


def _holds_other_loadable_family(
    geode_object_type: GeodeObjectType, full_input_filename: str
) -> bool:
    family = geode_objects[geode_object_type].loadable_family()
    extension = extension_from_filename(Path(full_input_filename).name)
    return any(
        geode_object.loadable_family() != family
        and extension in geode_object.input_extensions()
        and geode_object.is_loadable(full_input_filename).value() > 0
        for geode_object in geode_objects.values()
    )


def _content_seed(geode_object_type: GeodeObjectType, full_input_filename: str) -> str:
    digest = _file_digest(full_input_filename)
    if not _holds_other_loadable_family(geode_object_type, full_input_filename):
        # Single content family: existing imports keep their ids
        return digest
    # Each content family of a mixed file is a distinct object
    return f"{digest}:{geode_objects[geode_object_type].loadable_family()}"


def _set_content_based_ids(objects: Sequence[GeodeObject], seed: str) -> None:
    if len(objects) == 1:
        # Same id as before multi object files: existing imports keep their ids
        objects[0].builder().set_id(_seeded_uuid(seed))
        return
    for geode_object, geode_id in zip(objects, _seeded_uuids(seed, len(objects)), strict=True):
        geode_object.builder().set_id(geode_id)


def _remove_created_data(created: list[Data]) -> None:
    session = get_session()
    for data in created:
        session.delete(data)
        remove_data_folder(data.id, ignore_errors=True)
    session.flush()


def generate_files_from_file(
    geode_object_type: GeodeObjectType, input_file: str
) -> list[dict[str, Any]]:
    """Create one data item per object held by the file, all or none."""
    generic_geode_object = geode_objects[geode_object_type]
    full_input_filename = geode_functions.upload_file_path(input_file)
    objects = generic_geode_object.load(full_input_filename)
    if not objects:
        flask.abort(400, f"No {geode_object_type} object found in {input_file}")
    _name_loaded_objects(objects, input_file)
    if not input_file.lower().endswith("." + objects[0].native_extension()):
        _set_content_based_ids(objects, _content_seed(geode_object_type, full_input_filename))
    created: list[Data] = []
    responses: list[dict[str, Any]] = []
    try:
        for geode_object in objects:
            data = Data.create(
                geode_id=geode_object.identifier.id().string(),
                geode_object_type=geode_object_type,
                viewer_object_type=generic_geode_object.viewer_object_type(),
                viewer_elements_type=generic_geode_object.viewer_elements_type(),
            )
            created.append(data)
            data_path = create_data_folder_from_id(data.id)
            responses.append(save_all_viewables_and_return_info(geode_object, data, data_path))
    except BaseException:
        _remove_created_data(created)
        raise
    return responses
