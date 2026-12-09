"""A second microservice process for the tests, saving native files of the shared project.

Started with the spawn context, it builds its own app on the database and data folders of the
tests, like another microservice sharing the project.
"""

from __future__ import annotations

# Standard library imports
import time
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
from opengeodeweb_microservice.database.connection import get_session, init_database

# Local application imports
from opengeodeweb_back import background_save, geode_functions
from opengeodeweb_back.app import create_app, register_ogw_back_blueprints
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)

if TYPE_CHECKING:
    import multiprocessing
    from multiprocessing.synchronize import Event

    import flask
    from opengeodeweb_microservice.database.background_task import BackgroundTaskKind

    from opengeodeweb_back.background_save import _BackgroundSave

SAVE_ROUTE = "/opengeodeweb_back/save_viewable_file"
GEODE_OBJECT_TYPE = "TriangulatedSurface3D"
FILENAME = "test.og_tsf3d"
NATIVE_FILE = "native.og_tsf3d"
# Longest wait for the parent to release the native save, or for an outcome to be queued
RELEASE_TIMEOUT = 60.0


def _app(config: dict[str, str]) -> flask.Flask:
    app = create_app(__name__)
    app.config.update(
        TESTING=True,
        SERVER_NAME="TEST",
        PROJECT_FOLDER_PATH=config["PROJECT_FOLDER_PATH"],
        DATA_FOLDER_PATH=config["DATA_FOLDER_PATH"],
        UPLOAD_FOLDER_PATH=config["UPLOAD_FOLDER_PATH"],
    )
    init_database(Path(config["DATABASE_PATH"]))
    register_ogw_back_blueprints(app)
    return app


def _wait_outcome_queued() -> None:
    recorder = background_save._save_recorder  # noqa: SLF001
    deadline = time.monotonic() + RELEASE_TIMEOUT
    while recorder._unrecorded == 0:  # noqa: SLF001
        if time.monotonic() >= deadline:
            msg = "the outcome of the native save was never queued"
            raise RuntimeError(msg)
        time.sleep(background_save.SAVE_POLL_INTERVAL)


def import_file(
    config: dict[str, str],
    release: Event,
    failure: str | None,
    record_delay: float,
    messages: multiprocessing.Queue[tuple[int, object]],
) -> None:
    """Import FILENAME, send (status, json) of the route, then exit once the native save ends.

    The native save waits for release, then fails with failure if given. A record_delay delays
    the recording of its outcome: the process exits while it is still queued, and only the
    drain at exit records it.
    """
    app = _app(config)
    original_save = GeodeTriangulatedSurface3D.save

    def controlled_save(self: GeodeTriangulatedSurface3D, filename: str) -> list[str]:
        if not release.wait(RELEASE_TIMEOUT):
            msg = "native save never released"
            raise TimeoutError(msg)
        if failure is not None:
            raise RuntimeError(failure)
        return original_save(self, filename)

    GeodeTriangulatedSurface3D.save = controlled_save  # type: ignore[method-assign]

    original_record = background_save._record_save_outcome  # noqa: SLF001

    def delayed_record(key: tuple[BackgroundTaskKind, str], entry: _BackgroundSave) -> None:
        time.sleep(record_delay)
        original_record(key, entry)

    background_save._record_save_outcome = delayed_record  # noqa: SLF001

    response = app.test_client().post(
        SAVE_ROUTE, json={"geode_object_type": GEODE_OBJECT_TYPE, "filename": FILENAME}
    )
    messages.put((response.status_code, response.get_json()))
    if response.status_code != 200:
        return
    data_id = response.get_json()["data"][0]["id"]
    background_save._wait_local_save(("save_native", data_id))  # noqa: SLF001
    if record_delay > 0:
        # Exits with the outcome still queued: recorded only if drained at exit
        _wait_outcome_queued()


def resave(
    config: dict[str, str],
    data_id: str,
    messages: multiprocessing.Queue[tuple[int, object]],
) -> None:
    """Save the native file of data_id again, send (200, task id), exit once saved."""
    app = _app(config)
    with app.app_context():
        geode_object = GeodeTriangulatedSurface3D.load_one(
            str(Path(config["UPLOAD_FOLDER_PATH"]) / FILENAME)
        )
        background_save.save_native_in_background(
            geode_object, data_id, geode_functions.data_file_path(data_id, NATIVE_FILE)
        )
        # Read before the commit: once saved and recorded, the entry is dropped
        task_id = background_save._saves[("save_native", data_id)].task_id  # noqa: SLF001
        get_session().commit()
        messages.put((200, task_id))
        background_save._wait_local_save(("save_native", data_id))  # noqa: SLF001
