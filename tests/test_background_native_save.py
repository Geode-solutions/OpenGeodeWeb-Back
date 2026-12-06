"""The native file of an import is saved in background, after the route answered."""

from __future__ import annotations

# Standard library imports
import contextlib
import logging
import os
import sqlite3
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import geode_functions, test_utils, utils_functions
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from tests.native_save_helpers import TIMEOUT, in_thread, join_and_forget_native_saves

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

    from opengeodeweb_back.geode_objects.geode_object import GeodeObject
    from tests.native_save_helpers import Background

GEODE_OBJECT_TYPE = "TriangulatedSurface3D"
FILENAME = "test.og_tsf3d"
NATIVE_FILE = "native.og_tsf3d"
ASSIGN_ROUTE = "/opengeodeweb_back/crs/assign_geographic"
LAMBERT = {"authority": "EPSG", "code": "2154", "name": "RGF93 v1 / Lambert-93"}
SAVE_ROUTE = "/opengeodeweb_back/save_viewable_file"
EXPORT_ROUTE = "/opengeodeweb_back/export_project"
BASEMAP_BUILD_ROUTE = "/opengeodeweb_back/basemap/build"
BASEMAP_DELETE_ROUTE = "/opengeodeweb_back/basemap/delete"
STILL_RUNNING_DELAY = 0.5


@dataclass
class NativeSave:
    """Blocks every native save of a TriangulatedSurface3D until let through."""

    condition: threading.Condition = field(default_factory=threading.Condition)
    # Every save, current and future, is let through
    released: bool = False
    # Saves let through before release_all, in the order they started
    allowed: int = 0
    entered: int = 0
    error: Exception | None = None
    # How many saves fail with error, every one if None
    failures: int | None = None
    # Seconds a released save stays in progress, to widen the window of a write race
    hold: float = 0.0
    active: int = 0
    max_active: int = 0
    threads: list[threading.Thread] = field(default_factory=list)

    def release_all(self) -> None:
        with self.condition:
            self.released = True
            self.condition.notify_all()

    def allow(self, count: int) -> None:
        with self.condition:
            self.allowed += count
            self.condition.notify_all()

    def wait_entered(self, count: int) -> bool:
        with self.condition:
            return self.condition.wait_for(lambda: self.entered >= count, TIMEOUT)


@pytest.fixture
def native_save(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> Generator[NativeSave]:
    state = NativeSave()
    original_save = GeodeTriangulatedSurface3D.save

    def blocked_save(self: GeodeTriangulatedSurface3D, filename: str) -> list[str]:
        with state.condition:
            index = state.entered
            state.entered += 1
            state.condition.notify_all()
            if not state.condition.wait_for(
                lambda: state.released or index < state.allowed, TIMEOUT
            ):
                msg = "native save never released"
                raise TimeoutError(msg)
            failing = state.error is not None and state.failures != 0
            if failing and state.failures is not None:
                state.failures -= 1
            state.active += 1
            state.max_active = max(state.max_active, state.active)
        try:
            time.sleep(state.hold)
            if failing and state.error is not None:
                raise state.error
            return original_save(self, filename)
        finally:
            with state.condition:
                state.active -= 1

    monkeypatch.setattr(GeodeTriangulatedSurface3D, "save", blocked_save)
    test_utils.check_upload_file(client, FILENAME)
    try:
        yield state
    finally:
        state.release_all()
        join_and_forget_native_saves(client, state.threads)


@dataclass
class RecordedTasks:
    """Calls of BackgroundTask.finish and fail, by task id."""

    condition: threading.Condition = field(default_factory=threading.Condition)
    finished: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Finish attempts refused because the database was locked
    locked: list[str] = field(default_factory=list)

    def wait_for(self, predicate: Callable[[], bool]) -> None:
        with self.condition:
            assert self.condition.wait_for(predicate, TIMEOUT), self


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> RecordedTasks:
    calls = RecordedTasks()
    original_finish = BackgroundTask.finish
    original_fail = BackgroundTask.fail

    def finish(task_id: str) -> None:
        try:
            original_finish(task_id)
        except OperationalError as error:
            if "database is locked" in str(error):
                with calls.condition:
                    calls.locked.append(task_id)
                    calls.condition.notify_all()
            raise
        with calls.condition:
            calls.finished.append(task_id)
            calls.condition.notify_all()

    def fail(task_id: str, error: str) -> None:
        original_fail(task_id, error)
        with calls.condition:
            calls.failed.append(task_id)
            calls.condition.notify_all()

    monkeypatch.setattr(BackgroundTask, "finish", staticmethod(finish))
    monkeypatch.setattr(BackgroundTask, "fail", staticmethod(fail))
    return calls


TaskRow = tuple[str, str, str | None]


def _task_rows(data_id: str) -> list[TaskRow]:
    """(id, state, error) of the tasks of data_id, read on a connection of its own."""
    with connection.new_session() as session:
        query = select(BackgroundTask).where(BackgroundTask.data_id == data_id)
        return [(task.id, task.state, task.error) for task in session.scalars(query)]


def _wait_task_rows(data_id: str, expected: Callable[[list[TaskRow]], bool]) -> list[TaskRow]:
    deadline = time.monotonic() + TIMEOUT
    while True:
        rows = _task_rows(data_id)
        if expected(rows):
            return rows
        if time.monotonic() >= deadline:
            pytest.fail(f"unexpected tasks of {data_id}: {rows}")
        time.sleep(utils_functions.NATIVE_SAVE_POLL_INTERVAL)


def _entry(data_id: str) -> utils_functions._NativeSave | None:
    with utils_functions._native_saves_lock:  # noqa: SLF001
        return utils_functions._native_saves.get(data_id)  # noqa: SLF001


def _registered(data_id: str) -> utils_functions._NativeSave:
    entry = _entry(data_id)
    assert entry is not None, f"no native save of {data_id} is registered"
    return entry


def _wait_entry_dropped(data_id: str) -> None:
    deadline = time.monotonic() + TIMEOUT
    while _entry(data_id) is not None:
        if time.monotonic() >= deadline:
            pytest.fail(f"the native save of {data_id} is still registered")
        time.sleep(utils_functions.NATIVE_SAVE_POLL_INTERVAL)


def _import(client: FlaskClient, state: NativeSave) -> Background[TestResponse]:
    return in_thread(
        state.threads,
        lambda: client.post(
            SAVE_ROUTE,
            json={"geode_object_type": GEODE_OBJECT_TYPE, "filename": FILENAME},
        ),
    )


def _imported_item(client: FlaskClient, state: NativeSave) -> dict[str, Any]:
    """Import while the native save is blocked: the route must answer anyway."""
    response = _import(client, state).result()
    assert response.status_code == 200, response.get_json()
    item: dict[str, Any] = response.get_json()["data"][0]
    assert len(response.get_json()["data"]) == 1
    assert item["native_file"] == NATIVE_FILE
    return item


def _load_in_app(client: FlaskClient, data_id: str) -> GeodeObject:
    with client.application.app_context():
        return geode_functions.load_geode_object(data_id)


def test_route_answers_before_native_save(client: FlaskClient, native_save: NativeSave) -> None:
    """(a) save_viewable_file answers while the native save is still blocked."""
    item = _imported_item(client, native_save)
    assert not native_save.released
    assert native_save.wait_entered(1)
    assert isinstance(item["binary_light_viewable"], str)


def test_native_file_saved_after_wait(client: FlaskClient, native_save: NativeSave) -> None:
    """(b) After wait_native_saved, the native file exists and loads."""
    item = _imported_item(client, native_save)
    native_save.release_all()
    with client.application.app_context():
        utils_functions.wait_native_saved(item["id"])
        native_path = Path(geode_functions.data_file_path(item["id"], NATIVE_FILE))
        assert native_path.is_file()
        GeodeTriangulatedSurface3D.load_one(str(native_path))
        assert isinstance(geode_functions.load_geode_object(item["id"]), GeodeTriangulatedSurface3D)


def test_load_waits_for_native_save(client: FlaskClient, native_save: NativeSave) -> None:
    """(c) load_geode_object does not return before the native save is done."""
    item = _imported_item(client, native_save)
    load = in_thread(native_save.threads, lambda: _load_in_app(client, item["id"]))
    assert load.is_running_after(STILL_RUNNING_DELAY), "load returned before the native save"
    native_save.release_all()
    assert isinstance(load.result(), GeodeTriangulatedSurface3D)


def test_failed_native_save_aborts_load(
    client: FlaskClient, native_save: NativeSave, caplog: pytest.LogCaptureFixture
) -> None:
    """(d) A failed native save makes load_geode_object abort with 500, and is logged."""
    native_save.error = RuntimeError("disk exploded")
    item = _imported_item(client, native_save)
    with caplog.at_level(logging.ERROR):
        native_save.release_all()
        # The save logs its error before its future fails, so before the load answers
        with pytest.raises(HTTPException) as error:
            _load_in_app(client, item["id"])
    assert error.value.code == 500
    assert "could not be saved" in str(error.value.description)
    assert "disk exploded" in caplog.text
    # A failed save keeps failing the same way
    with pytest.raises(HTTPException) as error:
        _load_in_app(client, item["id"])
    assert error.value.code == 500


def test_concurrent_imports_save_in_parallel(client: FlaskClient, native_save: NativeSave) -> None:
    """(e) Two imports run their native saves in parallel."""
    # One import after the other: each answers while its native save is blocked, so both saves
    # are pending at once. Concurrent requests would write the SQLite database from two threads
    # at once, which corrupts it on Windows CI
    for _ in range(2):
        assert _import(client, native_save).result().status_code == 200
    assert native_save.wait_entered(2), "both native saves should run at once"
    native_save.release_all()
    with client.application.app_context():
        utils_functions.wait_all_native_saved()


def test_export_contains_pending_native_file(
    client: FlaskClient, native_save: NativeSave, tmp_path: Path
) -> None:
    """(f) export_project waits for pending native saves and exports their files."""
    item = _imported_item(client, native_save)
    filename = "background_native_save.vease"
    export = in_thread(
        native_save.threads,
        lambda: client.post(EXPORT_ROUTE, json={"snapshot": {}, "filename": filename}),
    )
    assert export.is_running_after(STILL_RUNNING_DELAY), "export did not wait for the save"
    native_save.release_all()
    response = export.result()
    assert response.status_code == 200
    response.direct_passthrough = False
    vease = tmp_path / filename
    vease.write_bytes(response.get_data())
    response.close()
    (Path(client.application.config["DATA_FOLDER_PATH"]) / filename).unlink(missing_ok=True)
    with zipfile.ZipFile(vease) as zip_file:
        native_bytes = zip_file.read(f"{item['id']}/{NATIVE_FILE}")
    native_copy = tmp_path / NATIVE_FILE
    native_copy.write_bytes(native_bytes)
    GeodeTriangulatedSurface3D.load_one(str(native_copy))


def test_crs_assignment_waits_for_native_save(client: FlaskClient, native_save: NativeSave) -> None:
    """(g) A CRS assignment waits for the native save, then its change is in the final file."""
    item = _imported_item(client, native_save)
    assign = in_thread(
        native_save.threads,
        lambda: client.post(ASSIGN_ROUTE, json={"id": item["id"], **LAMBERT}),
    )
    assert assign.is_running_after(STILL_RUNNING_DELAY), (
        "assignment did not wait for the native save"
    )
    native_save.release_all()
    response = assign.result()
    assert response.status_code == 200, response.get_json()
    with client.application.app_context():
        utils_functions.wait_all_native_saved()
        geode_object = _load_in_app(client, item["id"])
    assert isinstance(geode_object, GeodeTriangulatedSurface3D)
    manager = geode_object.crs_manager()
    assert manager.active_coordinate_reference_system_name() == "EPSG:2154"


def _test_surface() -> GeodeTriangulatedSurface3D:
    return GeodeTriangulatedSurface3D.load_one(str(Path(__file__).parent / "data" / FILENAME))


def test_failed_native_save_is_retried(
    client: FlaskClient, native_save: NativeSave, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed background save is retried once by the save itself, which then succeeds."""
    native_save.error = RuntimeError("transient lock")
    native_save.failures = 1
    item = _imported_item(client, native_save)
    entry = _registered(item["id"])
    with caplog.at_level(logging.WARNING):
        native_save.release_all()
        assert entry.future.exception(TIMEOUT) is None
    assert native_save.failures == 0, "the background save should have failed"
    assert native_save.entered == 2
    assert f"Native save of {item['id']} failed, retrying" in caplog.text
    assert "transient lock" in caplog.text
    assert isinstance(_load_in_app(client, item["id"]), GeodeTriangulatedSurface3D)
    _wait_task_rows(item["id"], lambda rows: not rows)


def test_failed_native_save_retry_fails(client: FlaskClient, native_save: NativeSave) -> None:
    """When the retry fails too, the load answers 500, and no later call retries again."""
    native_save.error = RuntimeError("disk exploded")
    native_save.failures = 2
    item = _imported_item(client, native_save)
    native_save.release_all()
    response = client.post(ASSIGN_ROUTE, json={"id": item["id"], **LAMBERT})
    assert response.status_code == 500
    assert response.get_json()["description"] == (
        f"Native file of {item['id']} could not be saved: disk exploded"
    )
    assert native_save.failures == 0
    assert native_save.entered == 2
    # The save failed for good: the next call fails the same way, without saving again
    response = client.post(ASSIGN_ROUTE, json={"id": item["id"], **LAMBERT})
    assert response.status_code == 500
    assert native_save.entered == 2


def test_export_names_every_failed_native_save(
    client: FlaskClient, native_save: NativeSave, tmp_path: Path
) -> None:
    """export_project waits for every save, then answers 500 naming each failed data."""
    native_save.error = RuntimeError("disk exploded")
    item = _imported_item(client, native_save)
    other_id = "other-failing-data"
    utils_functions._save_native_in_background(  # noqa: SLF001
        _test_surface(), other_id, str(tmp_path / NATIVE_FILE)
    )
    native_save.release_all()
    response = client.post(
        EXPORT_ROUTE, json={"snapshot": {}, "filename": "failed_native_save.vease"}
    )
    assert response.status_code == 500
    description = response.get_json()["description"]
    assert item["id"] in description
    assert other_id in description


def test_resaves_of_one_data_never_overlap(client: FlaskClient, native_save: NativeSave) -> None:
    """Two re-saves of one data, requested at once, write its native file one at a time."""
    item = _imported_item(client, native_save)
    with client.application.app_context():
        native_path = geode_functions.data_file_path(item["id"], NATIVE_FILE)
    geode_object = _test_surface()
    start = threading.Barrier(2)

    def resave() -> None:
        start.wait(TIMEOUT)
        utils_functions._save_native_in_background(  # noqa: SLF001
            geode_object, item["id"], native_path
        )

    resaves = [in_thread(native_save.threads, resave) for _ in range(2)]
    for call in resaves:
        call.result()
    native_save.hold = 0.2
    native_save.release_all()
    with client.application.app_context():
        utils_functions.wait_native_saved(item["id"])
    assert native_save.entered == 3
    assert native_save.max_active == 1


def test_basemap_delete_waits_for_native_save(
    client: FlaskClient,
    native_save: NativeSave,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Deleting a basemap whose native save is pending waits for it, then removes it all."""
    any_tile = Path(__file__).parent / "data" / "basemap_tiles" / "1" / "0" / "0.png"
    monkeypatch.setenv("BASEMAP_TILE_URL", any_tile.as_uri())
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(tmp_path))
    build = client.post(
        BASEMAP_BUILD_ROUTE,
        json={
            "maps": ["satellite"],
            "bounds": {
                "x_min": 650_000.0,
                "y_min": 6_860_000.0,
                "x_max": 655_000.0,
                "y_max": 6_865_000.0,
            },
            "crs": LAMBERT,
            "z": 0.0,
        },
    )
    assert build.status_code == 200, build.get_json()
    data_id = build.get_json()["id"]
    with client.application.app_context():
        folder = Path(geode_functions.data_file_path(data_id))
    delete = in_thread(
        native_save.threads, lambda: client.post(BASEMAP_DELETE_ROUTE, json={"id": data_id})
    )
    assert delete.is_running_after(STILL_RUNNING_DELAY), "delete did not wait for the native save"
    native_save.release_all()
    response = delete.result()
    assert response.status_code == 200, response.get_json()
    assert not folder.exists()
    with utils_functions._native_saves_lock:  # noqa: SLF001
        assert data_id not in utils_functions._native_saves  # noqa: SLF001


def test_import_commits_pending_task(client: FlaskClient, native_save: NativeSave) -> None:
    """The import route commits a pending task, visible from another connection and thread."""
    item = _imported_item(client, native_save)
    rows = in_thread(native_save.threads, lambda: _task_rows(item["id"])).result()
    entry = _registered(item["id"])
    assert rows == [(entry.task_id, "pending", None)]


def test_saved_task_is_deleted(client: FlaskClient, native_save: NativeSave) -> None:
    """Once saved, the task row of the data and its local entry disappear."""
    item = _imported_item(client, native_save)
    native_save.release_all()
    _wait_task_rows(item["id"], lambda rows: not rows)
    _wait_entry_dropped(item["id"])
    assert isinstance(_load_in_app(client, item["id"]), GeodeTriangulatedSurface3D)


def test_failed_task_keeps_error(client: FlaskClient, native_save: NativeSave) -> None:
    """A save failing twice leaves a failed task with its error; the local load answers 500."""
    native_save.error = RuntimeError("disk exploded")
    item = _imported_item(client, native_save)
    entry = _registered(item["id"])
    native_save.release_all()
    rows = _wait_task_rows(item["id"], lambda rows: [row[1] for row in rows] == ["failed"])
    assert rows == [(entry.task_id, "failed", "disk exploded")]
    assert native_save.entered == 2
    # Failed entries stay: the error is still known in this process
    assert _entry(item["id"]) is entry
    with pytest.raises(HTTPException) as error:
        _load_in_app(client, item["id"])
    assert error.value.code == 500
    assert error.value.description == (
        f"Native file of {item['id']} could not be saved: disk exploded"
    )


@pytest.mark.parametrize(
    "ending", [("rollback", False), ("rollback", True), ("close", False), ("close", True)]
)
def test_uncommitted_save_records_nothing(
    client: FlaskClient,
    native_save: NativeSave,
    recorded: RecordedTasks,
    tmp_path: Path,
    ending: tuple[str, bool],
) -> None:
    """A save whose transaction ends without commit writes no task, and is forgotten once done."""
    end, failing = ending
    if failing:
        native_save.error = RuntimeError("disk exploded")
    data_id = uuid.uuid4().hex
    with client.application.app_context():
        session = connection.get_session()
        utils_functions._save_native_in_background(  # noqa: SLF001
            _test_surface(), data_id, str(tmp_path / NATIVE_FILE)
        )
        entry = _registered(data_id)
        getattr(session, end)()
    assert _task_rows(data_id) == []
    # Kept while the save runs: waits of this process still see it
    assert _entry(data_id) is entry
    native_save.release_all()
    assert (entry.future.exception(TIMEOUT) is not None) == failing
    _wait_entry_dropped(data_id)
    assert _task_rows(data_id) == []
    with recorded.condition:
        assert entry.task_id not in recorded.finished
        assert entry.task_id not in recorded.failed


def test_resave_supersedes_task(
    client: FlaskClient, native_save: NativeSave, recorded: RecordedTasks
) -> None:
    """A re-save replaces the task of the data; the first save ending does not remove it."""
    item = _imported_item(client, native_save)
    first = _registered(item["id"])
    with client.application.app_context():
        native_path = geode_functions.data_file_path(item["id"], NATIVE_FILE)
        utils_functions._save_native_in_background(  # noqa: SLF001
            _test_surface(), item["id"], native_path
        )
        connection.get_session().commit()
    second = _registered(item["id"])
    assert second is not first
    assert _task_rows(item["id"]) == [(second.task_id, "pending", None)]
    native_save.allow(1)
    recorded.wait_for(lambda: first.task_id in recorded.finished)
    assert not second.future.done()
    assert _task_rows(item["id"]) == [(second.task_id, "pending", None)]
    assert _entry(item["id"]) is second
    native_save.release_all()
    _wait_task_rows(item["id"], lambda rows: not rows)
    _wait_entry_dropped(item["id"])
    assert recorded.finished.count(second.task_id) == 1


def test_finish_waits_for_database_lock(
    client: FlaskClient, native_save: NativeSave, recorded: RecordedTasks
) -> None:
    """A save ending while another connection writes is recorded once the lock is released."""
    item = _imported_item(client, native_save)
    entry = _registered(item["id"])
    with contextlib.closing(
        sqlite3.connect(os.environ["TEST_DB_PATH"], isolation_level=None)
    ) as lock:
        lock.execute("BEGIN IMMEDIATE")
        native_save.release_all()
        assert entry.future.exception(TIMEOUT) is None
        recorded.wait_for(lambda: entry.task_id in recorded.locked)
        rows = lock.execute(
            "SELECT state FROM background_tasks WHERE id = ?", (entry.task_id,)
        ).fetchall()
        assert rows == [("pending",)]
        assert _entry(item["id"]) is entry
        lock.execute("ROLLBACK")
    _wait_task_rows(item["id"], lambda rows: not rows)
    _wait_entry_dropped(item["id"])
    assert entry.task_id in recorded.finished
