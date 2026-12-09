"""Native saves of another microservice sharing the project database and data folders."""

from __future__ import annotations

# Standard library imports
import contextlib
import errno
import logging
import multiprocessing
import multiprocessing.connection
import os
import sqlite3
import time
import types
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import background_task, connection
from opengeodeweb_microservice.database.background_task import BackgroundTask
from sqlalchemy import create_engine, delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

# Local application imports
from opengeodeweb_back import background_save, utils_functions
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from opengeodeweb_back.routes import blueprint_routes
from tests import native_save_child
from tests.native_save_helpers import (
    EXPORT_ROUTE,
    NATIVE_FILE,
    OTHER_OWNER,
    ROUTE_TIMEOUT,
    STILL_RUNNING_DELAY,
    TIMEOUT,
    abort_description,
    commit_task,
    data_folder,
    database_locked_error,
    import_with_failed_save,
    in_thread,
    join_and_forget_saves,
    load_in_app,
    local_entry,
    owner_lock_file,
    owner_running,
    task_rows,
)
from tests.native_save_process_helpers import CHILD_TIMEOUT, Processes, SecondProcess

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Collection, Generator
    from multiprocessing.synchronize import Event

    from flask.testing import FlaskClient
    from opengeodeweb_microservice.database.background_task import BackgroundTaskKind


OTHER_ERROR = "disk exploded in the other process"
# Longer than the exit of the second process: its outcome is still queued when it exits
EXIT_RECORD_DELAY = 2.0
# Error of a pending task whose owner stopped
STOPPED = "the microservice saving it stopped"
# Owner of the tasks committed as if by a process that stopped: it has no lock file
STOPPED_OWNER = "stopped-process"
# Wait timeout of the tests of a stopped owner: the stop is seen well before
STOPPED_WAIT_TIMEOUT = 8.0


@pytest.fixture
def processes(client: FlaskClient) -> Generator[Processes]:
    context = multiprocessing.get_context("spawn")
    app = client.application
    config = {
        "PROJECT_FOLDER_PATH": str(app.config["PROJECT_FOLDER_PATH"]),
        "DATA_FOLDER_PATH": str(Path(app.config["DATA_FOLDER_PATH"]).resolve()),
        "UPLOAD_FOLDER_PATH": str(Path(app.config["UPLOAD_FOLDER_PATH"]).resolve()),
        "DATABASE_PATH": os.environ["TEST_DB_PATH"],
    }
    started: list[SecondProcess] = []

    def spawn(
        target: Callable[..., None], arguments: Callable[[Event], tuple[object, ...]]
    ) -> SecondProcess:
        release = context.Event()
        messages: multiprocessing.Queue[tuple[int, Any]] = context.Queue()
        process = context.Process(
            target=target, args=(config, *arguments(release), messages), daemon=True
        )
        second = SecondProcess(process, release, messages)
        started.append(second)
        process.start()
        return second

    def start(failure: str | None = None, record_delay: float = 0.0) -> SecondProcess:
        return spawn(
            native_save_child.import_file, lambda release: (release, failure, record_delay)
        )

    def resave(data_id: str) -> SecondProcess:
        return spawn(native_save_child.resave, lambda _release: (data_id,))

    # This thread may hold the write lock of a transaction left open by a previous test
    connection.get_session().commit()
    state = Processes(start, resave)
    try:
        yield state
    finally:
        for second in started:
            # Setting the event of a process killed while waiting on it would block forever
            if second.process.is_alive():
                second.release.set()
            second.process.join(CHILD_TIMEOUT)
            if second.process.is_alive():
                second.process.terminate()
                second.process.join(TIMEOUT)
            second.messages.close()
        join_and_forget_saves(state.threads)


@pytest.fixture
def other_owner_running(client: FlaskClient) -> Generator[Path]:
    """OTHER_OWNER runs: its lock file is held."""
    with owner_running(client) as path:
        yield path


def task_owner(data_id: str) -> str:
    with connection.new_session() as session:
        query = select(BackgroundTask.owner).where(
            BackgroundTask.data_id == data_id, BackgroundTask.kind == "save_native"
        )
        return session.scalars(query).one()


@pytest.fixture
def no_tasks() -> Generator[list[threading.Thread]]:
    """No task nor save of earlier tests; the tasks committed by the test are removed after it."""
    threads: list[threading.Thread] = []
    join_and_forget_saves([])
    try:
        yield threads
    finally:
        join_and_forget_saves(threads)


def test_load_waits_for_save_of_other_process(client: FlaskClient, processes: Processes) -> None:
    """A load waits for the native save of the microservice that imported the data."""
    second = processes.start()
    data_id = second.imported_id()
    load = in_thread(processes.threads, lambda: load_in_app(client, data_id))
    assert load.is_running_after(STILL_RUNNING_DELAY), (
        f"load returned before the native save: {load.outcome}"
    )
    second.release.set()
    assert isinstance(load.result(), GeodeTriangulatedSurface3D)


def test_task_of_other_process_has_its_owner(client: FlaskClient, processes: Processes) -> None:
    """The task of a save of another microservice is owned by that process, not this one."""
    second = processes.start()
    data_id = second.imported_id()
    assert task_owner(data_id) not in {background_save.owner_id(), OTHER_OWNER}
    second.release.set()
    with client.application.app_context():
        background_save.wait_saved("save_native", data_id)


def test_export_waits_for_save_of_other_process(
    client: FlaskClient, processes: Processes, tmp_path: Path
) -> None:
    """export_project waits for the native saves of other microservices and exports their files."""
    second = processes.start()
    data_id = second.imported_id()
    filename = "native_save_of_other_process.vease"
    export = in_thread(
        processes.threads,
        lambda: client.post(EXPORT_ROUTE, json={"snapshot": {}, "filename": filename}),
    )
    assert export.is_running_after(STILL_RUNNING_DELAY), (
        f"export did not wait for the native save: {export.outcome}"
    )
    second.release.set()
    response = export.result()
    assert response.status_code == 200, response.get_json()
    response.direct_passthrough = False
    vease = tmp_path / filename
    vease.write_bytes(response.get_data())
    response.close()
    (Path(client.application.config["DATA_FOLDER_PATH"]) / filename).unlink(missing_ok=True)
    native_copy = tmp_path / NATIVE_FILE
    with zipfile.ZipFile(vease) as zip_file:
        native_copy.write_bytes(zip_file.read(f"{data_id}/{NATIVE_FILE}"))
    GeodeTriangulatedSurface3D.load_one(str(native_copy))


def test_failed_save_of_other_process_aborts_at_once(
    client: FlaskClient, processes: Processes
) -> None:
    """The error of another microservice's save is answered as soon as it is recorded.

    That process exits with the outcome still queued: only its drain at exit records the error.
    """
    second = processes.start(failure=OTHER_ERROR, record_delay=EXIT_RECORD_DELAY)
    second.release.set()
    data_id = second.imported_id()
    load = in_thread(processes.threads, lambda: load_in_app(client, data_id))
    description = abort_description(lambda: load.result(ROUTE_TIMEOUT))
    assert description == f"Native file of {data_id} could not be saved: {OTHER_ERROR}"
    second.process.join(CHILD_TIMEOUT)
    assert second.process.exitcode == 0
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_all_saved("save_native"))
    assert f"{data_id} ({OTHER_ERROR})" in description


def test_remove_data_folder_waits_for_save_of_other_process(
    client: FlaskClient, processes: Processes
) -> None:
    """Removing a data waits for the save of the other microservice, then removes it all."""
    second = processes.start()
    data_id = second.imported_id()
    folder = data_folder(client, data_id)
    assert folder.is_dir()

    def remove() -> None:
        with client.application.app_context():
            utils_functions.remove_data_folder(data_id)
            connection.get_session().commit()

    removal = in_thread(processes.threads, remove)
    assert removal.is_running_after(STILL_RUNNING_DELAY), (
        f"removal did not wait for the native save: {removal.outcome}"
    )
    second.release.set()
    removal.result()
    assert not folder.exists()
    assert task_rows(data_id) == []


def test_owner_lock_removed_at_exit(client: FlaskClient, processes: Processes) -> None:
    """A microservice exiting normally removes its owner lock file once its saves are recorded."""
    second = processes.start()
    data_id = second.imported_id()
    lock = owner_lock_file(client, task_owner(data_id))
    assert lock.is_file()
    second.release.set()
    second.process.join(CHILD_TIMEOUT)
    assert second.process.exitcode == 0
    assert not lock.exists()
    assert task_rows(data_id) == []


def _forked_child(connection: multiprocessing.connection.Connection) -> None:
    held = dict(background_save._owner_locks)  # noqa: SLF001
    # At exit: must not release the lock of the parent
    background_save._release_owner_locks()  # noqa: SLF001
    connection.send((background_save.owner_id(), held))
    connection.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX only")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_forked_child_has_its_own_owner(client: FlaskClient) -> None:
    """A forked child gets its own owner id and holds no owner lock: the parent keeps its own."""
    with client.application.app_context():
        background_save._hold_owner_lock()  # noqa: SLF001
    lock = owner_lock_file(client, background_save.owner_id())
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(target=_forked_child, args=(sender,))
    child.start()
    sender.close()
    try:
        assert receiver.poll(CHILD_TIMEOUT), f"no answer from the child ({child.exitcode})"
        child_owner, child_locks = receiver.recv()
    finally:
        receiver.close()
        child.join(CHILD_TIMEOUT)
    assert child.exitcode == 0
    assert child_owner != background_save.owner_id()
    assert child_locks == {}
    fd = os.open(lock, os.O_RDWR)
    try:
        assert not background_save._try_lock(fd)  # noqa: SLF001
    finally:
        os.close(fd)


def test_wait_ends_when_other_process_stops(
    client: FlaskClient, processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The save of another microservice is waited for while it runs. Killed mid-save, its stop
    is seen from its lock file: 500 at once, not after the timeout, and the file is removed."""
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", STOPPED_WAIT_TIMEOUT)
    second = processes.start()
    data_id = second.imported_id()
    lock = owner_lock_file(client, task_owner(data_id))
    locked = lock.is_file()
    start = time.monotonic()
    load = in_thread(processes.threads, lambda: load_in_app(client, data_id))
    assert load.is_running_after(STILL_RUNNING_DELAY), (
        f"load returned before the native save: {load.outcome}"
    )
    second.process.kill()
    second.process.join(CHILD_TIMEOUT)
    description = abort_description(lambda: load.result(ROUTE_TIMEOUT))
    assert description == f"Native file of {data_id} could not be saved: {STOPPED}"
    assert time.monotonic() - start < STOPPED_WAIT_TIMEOUT
    assert locked
    assert not lock.exists()
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_all_saved("save_native"))
    assert f"{data_id} ({STOPPED})" in description


@pytest.mark.usefixtures("no_tasks")
def test_pending_task_of_stopped_process(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A pending task whose owner has no lock file answers 500 at once; wait_all names it
    among the failures; a removal logs it and goes on."""
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", STOPPED_WAIT_TIMEOUT)
    data_id = uuid.uuid4().hex
    commit_task(data_id, "pending", owner=STOPPED_OWNER)
    assert not owner_lock_file(client, STOPPED_OWNER).exists()
    start = time.monotonic()
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_saved("save_native", data_id))
        assert description == f"Native file of {data_id} could not be saved: {STOPPED}"
        description = abort_description(lambda: background_save.wait_all_saved("save_native"))
        assert description == f"Native files could not be saved: {data_id} ({STOPPED})"
        folder = data_folder(client, data_id)
        folder.mkdir(parents=True)
        with caplog.at_level(logging.WARNING):
            utils_functions.remove_data_folder(data_id)
            connection.get_session().commit()
    assert time.monotonic() - start < STOPPED_WAIT_TIMEOUT
    assert f"Removing {data_id}, whose native file could not be saved: {STOPPED}" in caplog.text
    assert not folder.exists()
    assert task_rows(data_id) == []


@pytest.mark.usefixtures("no_tasks")
def test_owner_lock_not_checkable_counts_as_running(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A lock refused for another reason than another holder (e.g. a file system without
    locks) is no stop: logged once, the task is waited for until the timeout."""
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", STILL_RUNNING_DELAY)
    owner = uuid.uuid4().hex
    lock = owner_lock_file(client, owner)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()

    def no_locks(_fd: int) -> bool:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(background_save, "_try_lock", no_locks)
    data_id = uuid.uuid4().hex
    commit_task(data_id, "pending", owner=owner)
    try:
        with client.application.app_context(), caplog.at_level(logging.WARNING):
            description = abort_description(
                lambda: background_save.wait_saved("save_native", data_id)
            )
    finally:
        lock.unlink()
    assert description.startswith(f"Native file of {data_id} still pending")
    assert caplog.text.count(f"Owner lock of {owner} could not be checked") == 1


@pytest.mark.usefixtures("no_tasks")
def test_failed_task_of_other_process_aborts_load(client: FlaskClient) -> None:
    """A failed task, committed by another process, answers 500 with its error."""
    data_id = uuid.uuid4().hex
    commit_task(data_id, "failed", "boom")
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_saved("save_native", data_id))
    assert description == f"Native file of {data_id} could not be saved: boom"


@pytest.mark.usefixtures("no_tasks")
def test_pending_task_times_out(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, other_owner_running: Path
) -> None:
    """A task of a running process is waited for at most the timeout.

    Its owner runs: its lock file is held, here by another open file of this process (flock
    semantics), and the check leaves the file in place.
    """
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", 1.0)
    data_id = uuid.uuid4().hex
    commit_task(data_id, "pending")
    start = time.monotonic()
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_saved("save_native", data_id))
    assert time.monotonic() - start >= 1.0
    assert description == (
        f"Native file of {data_id} still pending after 1 s "
        "(the microservice saving it may have stopped)"
    )
    assert other_owner_running.is_file()


@pytest.mark.usefixtures("no_tasks", "other_owner_running")
def test_wait_all_names_tasks_of_other_processes(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait_all_saved aborts once, naming the failed and the timed out data."""
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", STILL_RUNNING_DELAY)
    failed_id = uuid.uuid4().hex
    pending_id = uuid.uuid4().hex
    commit_task(failed_id, "failed", "boom")
    commit_task(pending_id, "pending")
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_all_saved("save_native"))
    assert description == (
        f"Native files could not be saved: {failed_id} (boom); "
        f"Native files still pending after {STILL_RUNNING_DELAY:g} s "
        f"(the microservices saving them may have stopped): {pending_id}"
    )


@pytest.mark.usefixtures("other_owner_running")
def test_wait_all_waits_for_pending_task(
    client: FlaskClient, no_tasks: list[threading.Thread]
) -> None:
    """wait_all_saved returns once the task of another process is done."""
    data_id = uuid.uuid4().hex
    task_id = commit_task(data_id, "pending")

    def wait_all() -> None:
        with client.application.app_context():
            background_save.wait_all_saved("save_native")

    waiting = in_thread(no_tasks, wait_all)
    assert waiting.is_running_after(STILL_RUNNING_DELAY)
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask).where(BackgroundTask.id == task_id))
    waiting.result()


@pytest.mark.parametrize(
    ("state", "error", "warning"),
    [
        ("failed", "boom", "whose native file could not be saved: boom"),
        (
            "pending",
            None,
            f"whose native file save is still pending after {STILL_RUNNING_DELAY:g} s",
        ),
    ],
)
@pytest.mark.usefixtures("no_tasks", "other_owner_running")
def test_remove_data_folder_removes_unfinished_task(  # noqa: PLR0913
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    state: str,
    error: str | None,
    warning: str,
) -> None:
    """A failed or timed out task is no error for a removal: logged, then deleted."""
    monkeypatch.setattr(background_save, "SAVE_WAIT_TIMEOUT", STILL_RUNNING_DELAY)
    data_id = uuid.uuid4().hex
    folder = data_folder(client, data_id)
    folder.mkdir(parents=True)
    commit_task(data_id, "failed" if state == "failed" else "pending", error)
    with client.application.app_context(), caplog.at_level(logging.WARNING):
        utils_functions.remove_data_folder(data_id)
        connection.get_session().commit()
    assert f"Removing {data_id}, {warning}" in caplog.text
    assert not folder.exists()
    assert task_rows(data_id) == []


@pytest.mark.usefixtures("no_tasks")
def test_remove_data_folder_with_database_closed(
    client: FlaskClient,
    closed_database: Callable[[], None],
) -> None:
    """With the database closed (import_project), the folder is removed without the tasks."""
    closed_database()
    data_id = uuid.uuid4().hex
    task_id = commit_task(data_id, "pending")
    folder = data_folder(client, data_id)
    folder.mkdir(parents=True)
    connection.close_database()
    with client.application.app_context():
        utils_functions.remove_data_folder(data_id)
    assert not folder.exists()
    closed_database()
    assert task_rows(data_id) == [(task_id, "pending", None)]


def test_copy_of_database_has_no_task(tmp_path: Path) -> None:
    """The exported database has no task: they are runtime state of the exporting session."""
    source = tmp_path / "source.db"
    with contextlib.closing(sqlite3.connect(source)) as database:
        database.execute("CREATE TABLE datas (id TEXT PRIMARY KEY)")
        database.execute(
            "CREATE TABLE background_tasks (id TEXT PRIMARY KEY, data_id TEXT, kind TEXT, "
            "state TEXT, error TEXT, updated_at FLOAT)"
        )
        database.execute("INSERT INTO datas VALUES ('kept'), ('removed')")
        database.execute(
            "INSERT INTO background_tasks VALUES ('task', 'kept', 'save_native', 'pending', "
            "NULL, 0)"
        )
        database.commit()
    copy = tmp_path / "copy.db"
    data_ids, tasks = blueprint_routes._copy_database(source, copy)  # noqa: SLF001
    assert data_ids == ["kept", "removed"]
    assert tasks == [("task", "save_native", "kept")]
    blueprint_routes._remove_from_database_copy(copy, {"removed"})  # noqa: SLF001
    with contextlib.closing(sqlite3.connect(copy)) as database:
        assert database.execute("SELECT id FROM datas").fetchall() == [("kept",)]
        assert database.execute("SELECT * FROM background_tasks").fetchall() == []
    with contextlib.closing(sqlite3.connect(source)) as database:
        assert database.execute("SELECT id FROM background_tasks").fetchall() == [("task",)]


def test_copy_of_database_without_task_table(tmp_path: Path) -> None:
    """The database of an older project, without the task table, is copied as it is."""
    source = tmp_path / "source.db"
    with contextlib.closing(sqlite3.connect(source)) as database:
        database.execute("CREATE TABLE datas (id TEXT PRIMARY KEY)")
        database.execute("INSERT INTO datas VALUES ('kept')")
        database.commit()
    copy = tmp_path / "copy.db"
    assert blueprint_routes._copy_database(source, copy) == (["kept"], [])  # noqa: SLF001
    blueprint_routes._remove_from_database_copy(copy, set())  # noqa: SLF001
    with contextlib.closing(sqlite3.connect(copy)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert [name for (name,) in tables] == ["datas"]
        assert database.execute("SELECT id FROM datas").fetchall() == [("kept",)]


def test_failed_save_resaved_by_other_process(
    client: FlaskClient, processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded failure of this process ends when another microservice saves the data again."""
    data_id = import_with_failed_save(client, monkeypatch)
    processes.resave(data_id).message()
    load = in_thread(processes.threads, lambda: load_in_app(client, data_id))
    assert isinstance(load.result(), GeodeTriangulatedSurface3D)
    with client.application.app_context():
        background_save.wait_all_saved("save_native")
    assert local_entry(data_id) is None


@pytest.mark.usefixtures("no_tasks")
def test_failed_save_removed_by_other_process(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded failure of this process ends when another microservice removes its task."""
    data_id = import_with_failed_save(client, monkeypatch)
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask).where(BackgroundTask.data_id == data_id))
    with client.application.app_context():
        background_save.wait_saved("save_native", data_id)
        background_save.wait_all_saved("save_native")
    assert local_entry(data_id) is None


@pytest.mark.usefixtures("no_tasks")
def test_failure_kept_while_its_task_is_current(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded failure whose task is still the one of the data is retried, and answers 500
    when the retry fails too."""
    data_id = import_with_failed_save(client, monkeypatch)

    def failing_save(_self: GeodeTriangulatedSurface3D, _filename: str) -> list[str]:
        msg = "disk still exploded"
        raise RuntimeError(msg)

    monkeypatch.setattr(GeodeTriangulatedSurface3D, "save", failing_save)
    with client.application.app_context():
        description = abort_description(lambda: background_save.wait_saved("save_native", data_id))
    assert description == f"Native file of {data_id} could not be saved: disk still exploded"


@pytest.mark.usefixtures("other_owner_running")
def test_wait_polls_through_locked_reads(
    client: FlaskClient, no_tasks: list[threading.Thread], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads refused while another connection commits count as pending: the wait goes on."""
    database_path = os.environ["TEST_DB_PATH"]
    data_id = uuid.uuid4().hex
    task_id = commit_task(data_id, "pending")
    # A short busy timeout: each read is refused at once while the database is locked
    engine = create_engine(f"sqlite:///{database_path}", connect_args={"timeout": 0.05})
    monkeypatch.setattr(background_task, "new_session", lambda: Session(engine))
    refused: list[str] = []
    read_tasks = BackgroundTask.read_committed

    def counted_read(
        kind: BackgroundTaskKind, data_ids: Collection[str] | None
    ) -> list[BackgroundTask]:
        try:
            return read_tasks(kind, data_ids)
        except OperationalError as error:
            refused.append(str(error))
            raise

    monkeypatch.setattr(BackgroundTask, "read_committed", staticmethod(counted_read))

    def wait() -> None:
        with client.application.app_context():
            background_save.wait_saved("save_native", data_id)

    try:
        with contextlib.closing(sqlite3.connect(database_path, isolation_level=None)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            waiting = in_thread(no_tasks, wait)
            assert waiting.is_running_after(STILL_RUNNING_DELAY), waiting.outcome
            lock.execute("DELETE FROM background_tasks WHERE id = ?", (task_id,))
            lock.execute("COMMIT")
        waiting.result()
    finally:
        engine.dispose()
    assert refused
    assert all("database is locked" in error for error in refused)


@pytest.mark.usefixtures("no_tasks")
def test_wait_all_never_passes_on_unread_tasks(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks never readable until the deadline: wait_all raises, it does not pass.

    The clock jumps past the deadline right after the first refused read.
    """
    clock = iter([0.0, 0.0])
    fake_time = types.SimpleNamespace(
        monotonic=lambda: next(clock, 1e9), sleep=lambda _seconds: None
    )
    monkeypatch.setattr(background_save, "time", fake_time)

    locked = database_locked_error()

    def locked_read(_kind: object, _data_ids: object) -> list[BackgroundTask]:
        raise locked

    monkeypatch.setattr(BackgroundTask, "read_committed", staticmethod(locked_read))
    with client.application.app_context(), pytest.raises(OperationalError):
        background_save.wait_all_saved("save_native")
