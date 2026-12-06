from __future__ import annotations

# Standard library imports
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import flask
import werkzeug
from opengeodeweb_microservice.database.data import Data
from opengeodeweb_microservice.database.data_types import (
    GeodeObjectType,
    geode_object_type,
)

# Local application imports
from .geode_objects import geode_objects

if TYPE_CHECKING:
    from .geode_objects.geode_object import GeodeObject
    from .routes.schemas.allowed_objects import AllowedObject


logger = logging.getLogger(__name__)

# The native file is saved in background, possibly by another microservice process
# sharing the data folder: wait for it, bounded, before loading
NATIVE_FILE_WAIT_TIMEOUT = 120.0
NATIVE_FILE_POLL_INTERVAL = 0.1


def _wait_native_file(file_absolute_path: str) -> None:
    path = Path(file_absolute_path)
    deadline = time.monotonic() + NATIVE_FILE_WAIT_TIMEOUT
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(NATIVE_FILE_POLL_INTERVAL)


def data_file_path(data_id: str, filename: str | None = None) -> str:
    data_folder_path = flask.current_app.config["DATA_FOLDER_PATH"]
    data_path = Path(data_folder_path) / data_id
    if filename is not None:
        return str(data_path / filename)
    return str(data_path)


def geode_object_from_string(value: str) -> type[GeodeObject]:
    return geode_objects[geode_object_type(value)]


def load_geode_object(data_id: str) -> GeodeObject:
    # Local import: utils_functions imports this module
    from .utils_functions import wait_native_saved  # noqa: PLC0415

    data = Data.get(data_id)
    if not data:
        flask.abort(404, f"Data with id {data_id} not found")

    wait_native_saved(data_id)
    file_absolute_path = data_file_path(data_id, data.native_file)
    _wait_native_file(file_absolute_path)
    logger.debug(
        "Loading file: %s (exists: %s)",
        file_absolute_path,
        Path(file_absolute_path).exists(),
    )
    return geode_object_from_string(data.geode_object_type).load_one(file_absolute_path)


def get_data_info(data_id: str) -> Data:
    data = Data.get(data_id)
    if not data:
        flask.abort(404, f"Data with id {data_id} not found")
    return data


def upload_file_path(filename: str) -> str:
    upload_folder = Path(flask.current_app.config["UPLOAD_FOLDER_PATH"]).resolve()
    segments = [werkzeug.utils.secure_filename(segment) for segment in filename.split("/")]
    safe_segments = [segment for segment in segments if segment]
    if not safe_segments:
        flask.abort(400, f"Invalid filename: {filename}")
    return str(upload_folder.joinpath(*safe_segments))


def geode_object_output_extensions(
    geode_object: GeodeObject,
) -> dict[GeodeObjectType, dict[str, bool]]:
    results: dict[GeodeObjectType, dict[str, bool]] = {}
    for mixin_geode_object in geode_objects[geode_object.geode_object_type()].__mro__:
        output_extensions_method = getattr(mixin_geode_object, "output_extensions", None)
        if output_extensions_method is None:
            continue
        output_extensions = output_extensions_method.__func__(mixin_geode_object)
        if output_extensions is None:
            continue
        object_output_extensions: dict[str, bool] = {}
        is_saveable_method = mixin_geode_object.is_saveable  # type: ignore[attr-defined]
        for output_extension in output_extensions:
            bool_is_saveable = is_saveable_method(geode_object, f"test.{output_extension}")
            object_output_extensions[output_extension] = bool_is_saveable
        if hasattr(mixin_geode_object, "geode_object_type"):
            results[mixin_geode_object.geode_object_type()] = object_output_extensions
    return results


def objects_to_load(allowed: dict[str, AllowedObject]) -> list[GeodeObjectType]:
    """Pick the one type to load per content family so the whole file is loaded.

    Per family: keep loadable candidates, then highest is_loadable, then highest
    object_priority. Any remaining tie makes the whole choice ambiguous ([]).
    """
    families: dict[str, list[tuple[str, AllowedObject]]] = {}
    for object_type, allowed_object in allowed.items():
        if allowed_object.is_loadable > 0:
            families.setdefault(allowed_object.loadable_family, []).append(
                (object_type, allowed_object)
            )
    winners: list[GeodeObjectType] = []
    for candidates in families.values():
        best_loadable = max(candidate.is_loadable for _, candidate in candidates)
        best = [c for c in candidates if c[1].is_loadable == best_loadable]
        best_priority = max(candidate.object_priority for _, candidate in best)
        best = [c for c in best if c[1].object_priority == best_priority]
        if len(best) != 1:
            return []
        winners.append(geode_object_type(best[0][0]))
    return winners
