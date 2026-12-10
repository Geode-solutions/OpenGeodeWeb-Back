"""Helpers shared by the tests of the background native saves."""

from __future__ import annotations

# Standard library imports
import contextlib
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask, BackgroundTaskKind
from opengeodeweb_microservice.database.data import Data
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import background_save, geode_functions, test_utils, utils_functions
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from flask.testing import FlaskClient
    from opengeodeweb_microservice.database.background_task import BackgroundTaskState
    from werkzeug.test import TestResponse

    from opengeodeweb_back.geode_objects.geode_object import GeodeObject

ROUTE_TIMEOUT = 10.0
# Larger than ROUTE_TIMEOUT: a blocked route fails the test before the save gives up
TIMEOUT = 25.0
STILL_RUNNING_DELAY = 0.5
# Owner of the tasks committed as if by another process
OTHER_OWNER = "other-process"
GEODE_OBJECT_TYPE = "TriangulatedSurface3D"
FILENAME = "test.og_tsf3d"
NATIVE_FILE = "native.og_tsf3d"
ASSIGN_ROUTE = "/opengeodeweb_back/crs/assign_geographic"
LAMBERT = {"authority": "EPSG", "code": "2154", "name": "RGF93 v1 / Lambert-93"}
SAVE_ROUTE = "/opengeodeweb_back/save_viewable_file"
EXPORT_ROUTE = "/opengeodeweb_back/export_project"
IMPORT_ROUTE = "/opengeodeweb_back/import_project"
PARTIAL_BYTES = b"partial native file"


@dataclass
class Background[T]:
    """A call running in a thread, whose result is awaited with a timeout."""

    thread: threading.Thread
    outcome: dict[str, Any] = field(default_factory=dict)

    def is_running_after(self, delay: float) -> bool:
        self.thread.join(delay)
        return self.thread.is_alive()

    def result(self, timeout: float = ROUTE_TIMEOUT) -> T:
        self.thread.join(timeout)
        if self.thread.is_alive():
            pytest.fail(f"still running after {timeout}s")
        if "error" in self.outcome:
            raise self.outcome["error"]
        value: T = self.outcome["value"]
        return value


def _close_thread_session() -> None:
    registry = connection._state.scoped_session_registry  # noqa: SLF001
    if registry is not None:
        registry.remove()


def in_thread[T](threads: list[threading.Thread], function: Callable[[], T]) -> Background[T]:
    """Run function in a thread, appended to threads for the fixture to join it."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = function()
        except BaseException as error:  # noqa: BLE001
            outcome["error"] = error
        finally:
            _close_thread_session()

    thread = threading.Thread(target=run, daemon=True)
    threads.append(thread)
    thread.start()
    return Background(thread, outcome)


def join_and_forget_saves(threads: list[threading.Thread]) -> None:
    """Fixture teardown: no thread, pending nor failed save of any kind leaks into the next test."""
    for thread in threads:
        thread.join(TIMEOUT)
    # The saves of this process only: tasks left pending on purpose would be waited for
    with background_save._saves_lock:  # noqa: SLF001
        local = list(background_save._saves)  # noqa: SLF001
    for key in local:
        background_save._wait_local_save(key)  # noqa: SLF001
    # A save started on this thread and never committed would hold the database write lock
    _close_thread_session()
    # Outcomes still queued would be recorded during the next test (bounded wait)
    background_save.drain_save_records()
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask))
    background_save._saves.clear()  # noqa: SLF001
    background_save._save_tasks.clear()  # noqa: SLF001


TaskRow = tuple[str, str, str | None]


def skip_light_viewable_saves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Imports save no light viewable: only their native saves are under test."""
    monkeypatch.setattr(utils_functions, "save_light_viewable_in_background", lambda *_args: None)


def task_rows(data_id: str) -> list[TaskRow]:
    """(id, state, error) of the tasks of data_id, read on a connection of its own."""
    with connection.new_session() as session:
        query = select(BackgroundTask).where(BackgroundTask.data_id == data_id)
        return [(task.id, task.state, task.error) for task in session.scalars(query)]


def wait_task_rows(data_id: str, expected: Callable[[list[TaskRow]], bool]) -> list[TaskRow]:
    deadline = time.monotonic() + TIMEOUT
    while True:
        rows = task_rows(data_id)
        if expected(rows):
            return rows
        if time.monotonic() >= deadline:
            pytest.fail(f"unexpected tasks of {data_id}: {rows}")
        time.sleep(background_save.SAVE_POLL_INTERVAL)


def commit_task(
    data_id: str,
    state: BackgroundTaskState,
    error: str | None = None,
    *,
    owner: str = OTHER_OWNER,
) -> str:
    """Commit a save_native task of data_id, like another process does; its id."""
    with connection.new_session() as session, session.begin():
        task = BackgroundTask(
            data_id=data_id,
            kind="save_native",
            owner=owner,
            state=state,
            error=error,
            updated_at=time.time(),
        )
        session.add(task)
        session.flush()
        return task.id


def owner_lock_file(client: FlaskClient, owner: str) -> Path:
    """Lock file held by the process owner while it runs."""
    data_folder_path = Path(client.application.config["DATA_FOLDER_PATH"]).resolve()
    return data_folder_path / ".owners" / f"{owner}.lock"


@contextlib.contextmanager
def owner_running(client: FlaskClient, owner: str = OTHER_OWNER) -> Generator[Path]:
    """The lock file of owner held, by another open file of this process, as if owner ran."""
    path = owner_lock_file(client, owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        assert background_save._try_lock(fd)  # noqa: SLF001
        yield path
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def _sqlite_error(run: Callable[[Path], object]) -> OperationalError:
    """The OperationalError raised by run on a fresh database file, as SQLAlchemy raises it."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            run(Path(folder) / "error.db")
        except sqlite3.OperationalError as error:
            return OperationalError("statement", {}, error)
    pytest.fail("no SQLite error raised")


def database_locked_error() -> OperationalError:
    """A real "database is locked" (SQLITE_BUSY): another connection holds the write lock."""

    def run(path: Path) -> None:
        with (
            contextlib.closing(sqlite3.connect(path, isolation_level=None)) as lock,
            contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other,
        ):
            lock.execute("BEGIN IMMEDIATE")
            other.execute("BEGIN IMMEDIATE")

    return _sqlite_error(run)


def table_locked_error() -> OperationalError:
    """A real "database table is locked" (SQLITE_LOCKED): its table is being read."""

    def run(path: Path) -> None:
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute("CREATE TABLE t (x)")
            database.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])
            # Closed before the file is removed: Windows keeps a file of an open statement open
            with contextlib.closing(database.execute("SELECT x FROM t")) as cursor:
                cursor.fetchone()
                database.execute("DROP TABLE t")

    return _sqlite_error(run)


def no_table_error() -> OperationalError:
    """A real "no such table": an OperationalError that is no lock."""

    def run(path: Path) -> None:
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute("SELECT x FROM missing")

    return _sqlite_error(run)


def refusing_read(error: OperationalError) -> Callable[[object, object], list[BackgroundTask]]:
    """A read_committed of BackgroundTask always refused with error."""

    def read(_kind: object, _data_ids: object) -> list[BackgroundTask]:
        raise error

    return read


def local_entry(
    data_id: str, kind: BackgroundTaskKind = "save_native"
) -> background_save._BackgroundSave | None:
    """The save of a kind of data_id registered in this process, if any."""
    with background_save._saves_lock:  # noqa: SLF001
        return background_save._saves.get((kind, data_id))  # noqa: SLF001


def registered(data_id: str) -> background_save._BackgroundSave:
    found = local_entry(data_id)
    assert found is not None, f"no native save of {data_id} is registered"
    return found


def wait_entry_dropped(data_id: str) -> None:
    deadline = time.monotonic() + TIMEOUT
    while local_entry(data_id) is not None:
        if time.monotonic() >= deadline:
            pytest.fail(f"the native save of {data_id} is still registered")
        time.sleep(background_save.SAVE_POLL_INTERVAL)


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


@dataclass
class RecordedTasks:
    """Calls of BackgroundTask.record_finished and record_failed, by task id."""

    condition: threading.Condition = field(default_factory=threading.Condition)
    finished: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Finish attempts refused because the database was locked
    locked: list[str] = field(default_factory=list)

    def wait_for(self, predicate: Callable[[], bool]) -> None:
        with self.condition:
            assert self.condition.wait_for(predicate, TIMEOUT), self


@dataclass
class ImportedData:
    """An imported data whose native file is saved."""

    id: str
    native_path: Path
    content: bytes = field(init=False)

    def __post_init__(self) -> None:
        self.content = self.native_path.read_bytes()

    def temporary_files(self) -> list[Path]:
        return sorted(self.native_path.parent.glob(".native-*"))


@dataclass
class MidWriteSave:
    """Native saves write partial bytes to their file, then block until released."""

    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    # Raised instead of completing the save, if set
    error: Exception | None = None
    filenames: list[str] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)


def surface_of_file(name: str | None = None) -> GeodeTriangulatedSurface3D:
    """The surface of FILENAME, renamed if name is given."""
    surface = GeodeTriangulatedSurface3D.load_one(str(Path(__file__).parent / "data" / FILENAME))
    if name is not None:
        surface.builder().set_name(name)
    return surface


def loaded_name(native_path: Path) -> str | None:
    return GeodeTriangulatedSurface3D.load_one(str(native_path)).identifier.name()


def load_in_app(client: FlaskClient, data_id: str) -> GeodeObject:
    with client.application.app_context():
        return geode_functions.load_geode_object(data_id)


def data_folder(client: FlaskClient, data_id: str) -> Path:
    return Path(client.application.config["DATA_FOLDER_PATH"]) / data_id


def abort_description(function: Callable[[], object]) -> str:
    """Description of the 500 abort raised by function."""
    with pytest.raises(HTTPException) as error:
        function()
    assert error.value.code == 500
    return str(error.value.description)


def start_import(client: FlaskClient, state: NativeSave) -> Background[TestResponse]:
    return in_thread(
        state.threads,
        lambda: client.post(
            SAVE_ROUTE,
            json={"geode_object_type": GEODE_OBJECT_TYPE, "filename": FILENAME},
        ),
    )


def imported_item(client: FlaskClient, state: NativeSave) -> dict[str, Any]:
    """Import while the native save is blocked: the route must answer anyway."""
    response = start_import(client, state).result()
    assert response.status_code == 200, response.get_json()
    item: dict[str, Any] = response.get_json()["data"][0]
    assert len(response.get_json()["data"]) == 1
    assert item["native_file"] == NATIVE_FILE
    return item


def failed_item(client: FlaskClient, state: NativeSave) -> dict[str, Any]:
    """Import whose save fails twice in its job, the failure recorded."""
    state.release_all()
    item = imported_item(client, state)
    assert registered(item["id"]).future.exception(TIMEOUT) is not None
    assert background_save.drain_save_records()
    assert [row[1:] for row in task_rows(item["id"])] == [("failed", "disk exploded")]
    assert state.entered == 2
    return item


def saved_item(client: FlaskClient, state: NativeSave) -> dict[str, Any]:
    """Import, its native save done but its outcome maybe not recorded yet."""
    state.release_all()
    item = imported_item(client, state)
    assert registered(item["id"]).future.exception(TIMEOUT) is None
    return item


def import_with_failed_save(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> str:
    """Import whose native save fails, its failure recorded; the data id."""

    def failing_save(_self: GeodeTriangulatedSurface3D, _filename: str) -> list[str]:
        msg = "disk exploded here"
        raise RuntimeError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(GeodeTriangulatedSurface3D, "save", failing_save)
        response = client.post(
            SAVE_ROUTE, json={"geode_object_type": GEODE_OBJECT_TYPE, "filename": FILENAME}
        )
        assert response.status_code == 200, response.get_json()
        data_id: str = response.get_json()["data"][0]["id"]
        waited = background_save._wait_local_save(("save_native", data_id))  # noqa: SLF001
        assert waited is not None
        assert waited.outcome() is not None
    assert background_save.drain_save_records()
    assert [row[1:] for row in task_rows(data_id)] == [("failed", "disk exploded here")]
    return data_id


def export(client: FlaskClient, tmp_path: Path) -> Path:
    """Export the project into tmp_path: the .vease file."""
    filename = "runtime_state.vease"
    response = client.post(EXPORT_ROUTE, json={"snapshot": {}, "filename": filename})
    assert response.status_code == 200, response.get_json()
    response.direct_passthrough = False
    vease = tmp_path / filename
    vease.write_bytes(response.get_data())
    response.close()
    (Path(client.application.config["DATA_FOLDER_PATH"]) / filename).unlink(missing_ok=True)
    return vease


def import_failing_after_first_object(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestResponse, list[str]]:
    """Import two_surfaces.ts, whose viewables fail for the second object; the created ids."""
    save_all = utils_functions.save_all_viewables_and_return_info
    created: list[str] = []

    def failing_save(geode_object: GeodeObject, data: Data, data_path: str) -> dict[str, Any]:
        created.append(data.id)
        if len(created) == 2:
            msg = "viewables exploded"
            raise RuntimeError(msg)
        return save_all(geode_object, data, data_path)

    monkeypatch.setattr(utils_functions, "save_all_viewables_and_return_info", failing_save)
    test_utils.check_upload_file(client, "two_surfaces.ts")
    response = client.post(
        SAVE_ROUTE, json={"geode_object_type": GEODE_OBJECT_TYPE, "filename": "two_surfaces.ts"}
    )
    assert response.status_code == 500
    assert len(created) == 2
    return response, created


def assert_nothing_left(client: FlaskClient, created: list[str]) -> None:
    with client.application.app_context():
        for data_id in created:
            assert not Path(geode_functions.data_file_path(data_id)).exists()
            assert Data.get(data_id) is None


def _project_database(path: Path, *, with_tasks: bool) -> None:
    with contextlib.closing(sqlite3.connect(path)) as database:
        database.execute(
            "CREATE TABLE datas (id TEXT PRIMARY KEY, geode_id TEXT, geode_object_type TEXT, "
            "viewer_object_type TEXT, viewer_elements_type TEXT, native_file TEXT, "
            "viewable_file TEXT, light_viewable_file TEXT)"
        )
        if with_tasks:
            database.execute(
                "CREATE TABLE background_tasks (id TEXT PRIMARY KEY, data_id TEXT NOT NULL, "
                "kind TEXT NOT NULL, state TEXT NOT NULL, error TEXT, updated_at FLOAT NOT NULL)"
            )
            database.execute(
                "INSERT INTO background_tasks VALUES "
                "('pending-task', 'a', 'save_native', 'pending', NULL, 0), "
                "('failed-task', 'b', 'save_native', 'failed', 'boom', 0)"
            )
        database.commit()


def import_project(client: FlaskClient, tmp_path: Path, *, with_tasks: bool) -> None:
    database = tmp_path / "imported_project.db"
    _project_database(database, with_tasks=with_tasks)
    vease = tmp_path / "imported.vease"
    with zipfile.ZipFile(vease, "w") as zip_file:
        zip_file.write(database, "project.db")
    with vease.open("rb") as file:
        response = client.post(
            IMPORT_ROUTE,
            data={"file": (file, "imported.vease")},
            content_type="multipart/form-data",
        )
    assert response.status_code == 200, response.get_json()


def imported_tasks(project_folder: Path) -> list[tuple[str, ...]]:
    with contextlib.closing(sqlite3.connect(project_folder / "project.db")) as database:
        return database.execute("SELECT id FROM background_tasks").fetchall()


def task_owners(data_id: str) -> list[str]:
    with connection.new_session() as session:
        query = select(BackgroundTask.owner).where(BackgroundTask.data_id == data_id)
        return list(session.scalars(query))


def task_owner(data_id: str) -> str:
    with connection.new_session() as session:
        query = select(BackgroundTask.owner).where(
            BackgroundTask.data_id == data_id, BackgroundTask.kind == "save_native"
        )
        return session.scalars(query).one()
