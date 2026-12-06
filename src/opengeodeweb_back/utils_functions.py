from __future__ import annotations

# Standard library imports
import base64
import contextlib
import hashlib
import logging
import queue
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fastjsonschema  # type: ignore[import-untyped]

# Third party imports
import flask
import opengeode as og
from defusedxml.ElementTree import parse
from opengeodeweb_microservice.database.background_task import BackgroundTask
from opengeodeweb_microservice.database.connection import (
    DatabaseNotInitializedError,
    get_session,
)
from opengeodeweb_microservice.database.data import Data
from opengeodeweb_microservice.schemas import ErrorResponse, SchemaDict
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, SessionTransaction

# Local application imports
from . import geode_functions
from .crs.crs_functions import active_crs
from .geode_objects import geode_objects
from .geode_objects.geode_model import GeodeModel
from .geode_objects.geode_vertex_set import GeodeVertexSet

logger = logging.getLogger(__name__)

# Native files are saved in background: the viewer only needs the viewables.
# Several files can be imported at once, hence the default pool size.
_native_executor = ThreadPoolExecutor(thread_name_prefix="native_save")
_native_saves_lock = threading.Lock()
# Windows refuses to replace a file a reader has open: the replace is retried meanwhile
NATIVE_REPLACE_RETRY_INTERVAL = 0.05
NATIVE_REPLACE_TIMEOUT = 10.0
# Delay before recording a save outcome again while SQLite reports the database locked
NATIVE_SAVE_POLL_INTERVAL = 0.1

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opengeodeweb_microservice.database.data_types import GeodeObjectType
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


def validate_request(request: flask.Request, schema: SchemaDict) -> dict[str, Any]:
    json_data = request.get_json(force=True, silent=True)

    if json_data is None:
        json_data = {}
    try:
        validate = fastjsonschema.compile(schema)
        validate(json_data)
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
    logger.error("Unexpected error: %s", exception, exc_info=exception)
    error = ErrorResponse(code=500, name="Internal Server Error", description=str(exception))
    return flask.make_response(error.to_dict(), 500)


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
            viewer_id = uuid_to_flat_index[geode_id]
            boundaries = model.boundaries(component_id)
            boundaries_uuid = [boundary.id.string() for boundary in boundaries]
            internals = model.internals(component_id)
            internals_uuid = [internal.id.string() for internal in internals]
            mesh_component_object = {
                "viewer_id": viewer_id,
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


def _replace_native(temp_path: Path, native_path: str) -> None:
    deadline = time.monotonic() + NATIVE_REPLACE_TIMEOUT
    while True:
        try:
            temp_path.replace(native_path)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(NATIVE_REPLACE_RETRY_INTERVAL)
        else:
            return


def write_native(geode_object: GeodeObject, native_path: str) -> list[str]:
    """Save the native file atomically: readers see the previous file or the new one.

    The file is saved next to native_path, under a temporary name keeping the native
    extension (OpenGeode picks the format from it), then replaces native_path.
    """
    path = Path(native_path)
    temp_path = path.with_name(f".native-{uuid.uuid4().hex}{path.suffix}")
    try:
        saved = geode_object.save(str(temp_path))
        _replace_native(temp_path, native_path)
    except BaseException:
        # A file left behind must not hide the error of the save
        with contextlib.suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise
    return [native_path if file == str(temp_path) else file for file in saved]


@dataclass
class _NativeSave:
    """A background native save of this process, recorded in the database as task_id."""

    future: Future[list[str]]
    task_id: str


_native_saves: dict[str, _NativeSave] = {}
# Saves started in the transaction of a session, recorded once it ends
_SESSION_NATIVE_SAVES = "opengeodeweb_back.native_saves"


def _save_native(geode_object: GeodeObject, data_id: str, native_path: str) -> list[str]:
    """Write the native file, retrying a failure once."""
    try:
        return write_native(geode_object, native_path)
    except Exception:
        logger.warning("Native save of %s failed, retrying", data_id, exc_info=True)
    try:
        return write_native(geode_object, native_path)
    except Exception:
        logger.exception("Native file of %s could not be saved", data_id)
        raise


def _save_native_in_background(geode_object: GeodeObject, data_id: str, native_path: str) -> None:
    """Save the native file without blocking the request.

    A pending task is added in the session of the caller: committed with the request, it tells
    every process that the file is being written. It is deleted once saved, or marked failed.
    The save only uses the captured geode object: no app context nor DB session.
    The Werkzeug debug reloader may kill a save mid-write (dev only).
    """
    task = BackgroundTask.start(data_id, "save_native")

    def save_native(previous: _NativeSave | None) -> list[str]:
        if previous is not None:
            # A re-save of the same data supersedes the previous one, whatever its outcome,
            # but never writes the same file at the same time. No deadlock: FIFO order puts
            # the previous save ahead in the queue or running.
            wait([previous.future])
        return _save_native(geode_object, data_id, native_path)

    # One critical section: two re-saves of the same data cannot chain on the same previous
    with _native_saves_lock:
        previous = _native_saves.get(data_id)
        entry = _NativeSave(_native_executor.submit(save_native, previous), task.id)
        _native_saves[data_id] = entry
    get_session().info.setdefault(_SESSION_NATIVE_SAVES, []).append((data_id, entry))


@event.listens_for(Session, "after_commit")
def _record_committed_native_saves(session: Session) -> None:
    # A savepoint release is no commit of the tasks
    if session.in_nested_transaction():
        return
    for data_id, entry in session.info.pop(_SESSION_NATIVE_SAVES, []):
        # Runs here if the save is already done: the recorder thread writes the outcome
        entry.future.add_done_callback(
            lambda _, data_id=data_id, entry=entry: _native_save_recorder.put(data_id, entry)
        )


@event.listens_for(Session, "after_transaction_end")
def _forget_uncommitted_native_saves(session: Session, transaction: SessionTransaction) -> None:
    # Saves left here were not committed (rollback or close): their tasks do not exist
    if transaction.parent is not None:
        return
    for data_id, entry in session.info.pop(_SESSION_NATIVE_SAVES, []):
        entry.future.add_done_callback(
            lambda _, data_id=data_id, entry=entry: _drop_native_save(data_id, entry)
        )


def _record_native_save_outcome(data_id: str, entry: _NativeSave) -> None:
    error = entry.future.exception()
    if error is not None:
        # The entry stays: waits of this process get the error from its future
        BackgroundTask.fail(entry.task_id, str(error))
        return
    BackgroundTask.finish(entry.task_id)
    _drop_native_save(data_id, entry)


class _NativeSaveRecorder:
    """Records the outcome of committed saves in the database, in order, on one daemon thread.

    Neither the request nor the save pool waits for the database write lock.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[str, _NativeSave]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def put(self, data_id: str, entry: _NativeSave) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="native_save_recorder", daemon=True
                )
                self._thread.start()
        self._queue.put((data_id, entry))

    def _run(self) -> None:
        while True:
            data_id, entry = self._queue.get()
            try:
                self._record(data_id, entry)
            except Exception:
                logger.exception("Native save task of %s could not be recorded", data_id)

    @staticmethod
    def _record(data_id: str, entry: _NativeSave) -> None:
        # Another connection holds the write lock until it commits: never give up on that.
        # Each refusal comes after the 5 s busy timeout of pysqlite: one attempt every ~5.1 s
        while True:
            try:
                _record_native_save_outcome(data_id, entry)
            except OperationalError as error:
                if "database is locked" not in str(error):
                    raise
                time.sleep(NATIVE_SAVE_POLL_INTERVAL)
            else:
                return


_native_save_recorder = _NativeSaveRecorder()


def _drop_native_save(data_id: str, entry: _NativeSave) -> None:
    with _native_saves_lock:
        if _native_saves.get(data_id) is entry:
            del _native_saves[data_id]


def discard_native_save(data_id: str) -> None:
    """Wait for the native save of data_id, if any, and forget it whatever its outcome."""
    with _native_saves_lock:
        entry = _native_saves.get(data_id)
    if entry is None:
        return
    try:
        entry.future.result()
    except Exception:
        logger.warning("Discarded failed native save of %s", data_id, exc_info=True)
    _drop_native_save(data_id, entry)


def remove_data_folder(
    data_id: str, folder: str | Path | None = None, *, ignore_errors: bool = False
) -> None:
    """Remove the folder of data_id once its native save is done (by default its data folder)."""
    discard_native_save(data_id)
    if folder is None:
        folder = geode_functions.data_file_path(data_id)
    shutil.rmtree(folder, ignore_errors=ignore_errors)


def _native_save_error(data_id: str) -> BaseException | None:
    """Wait for the latest save of data_id in this process, and for any superseding it meanwhile.

    The error of the last save waited for, if it failed. The entry is not awaited to be dropped:
    that happens only once its transaction is committed.
    """
    waited: _NativeSave | None = None
    while True:
        with _native_saves_lock:
            entry = _native_saves.get(data_id)
        if entry is None or entry is waited:
            break
        wait([entry.future])
        waited = entry
    return None if waited is None else waited.future.exception()


def wait_native_saved(data_id: str) -> None:
    """Wait for the background native save of data_id in this process, if any."""
    error = _native_save_error(data_id)
    if error is not None:
        flask.abort(500, f"Native file of {data_id} could not be saved: {error}")


def wait_all_native_saved() -> None:
    """Wait for every background native save of this process.

    Aborts once, naming every data whose native file could not be saved.
    """
    with _native_saves_lock:
        pending = list(_native_saves)
    errors = {data_id: _native_save_error(data_id) for data_id in pending}
    failed = [f"{data_id} ({error})" for data_id, error in errors.items() if error]
    if failed:
        flask.abort(500, f"Native files could not be saved: {', '.join(failed)}")


def save_all_viewables_and_return_info(
    geode_object: GeodeObject,
    data: Data,
    data_path: str,
) -> dict[str, Any]:
    with ThreadPoolExecutor() as executor:
        tasks: list[tuple[Callable[[str], Any], str]] = []
        if geode_object.is_viewable():
            tasks.extend(
                [
                    (geode_object.save_viewable, str(Path(data_path) / "viewable")),
                    (
                        geode_object.save_light_viewable,
                        str(Path(data_path) / "light_viewable"),
                    ),
                ]
            )

        results = list(executor.map(lambda args: args[0](args[1]), tasks))
        if geode_object.is_viewable():
            viewable_path = results[0]
            light_path = results[1]
            binary_light_viewable = Path(light_path).read_bytes()
            binary_light_viewable_str = base64.b64encode(binary_light_viewable).decode("ascii")
            data.viewable_file = Path(viewable_path).name
            data.light_viewable_file = Path(light_path).name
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
        _save_native_in_background(geode_object, data.id, str(Path(data_path) / data.native_file))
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
