"""Native files saved in background, waited for by every microservice sharing the project.

Local entry of one save (_NativeSave in _native_saves, while it is the latest save of the data):
- running: its job writes the file, retrying a failure once;
- done: dropped once its outcome is recorded;
- failed: kept, each wait of this process retries the write once (healed: done); once its
  recorded task is gone from the database (data removed or re-saved by another process), dropped
  by the next wait of this process for the data, not before;
- superseded: replaced by a re-save of the data, which waits for it (and its retries) first;
- discarded: dropped by forget_native_saves (data removed), whatever its outcome.
A save whose transaction ends without commit records nothing and is dropped once done.

Its task (a background_tasks row of the project database, read by every process, owned by
owner_id()):
- pending: added in the session of the request starting the save, committed with it;
- deleted once saved, or failed with the error (a retry records its new outcome);
- superseded: a new save of the data deletes the previous task before adding its own, so the
  previous row is gone once the new save commits; the outcome of the previous save then updates
  no row.
No row: nothing to wait for. forget_native_saves deletes the tasks of a removed data.

Owner lock: before adding its first task, a process creates <DATA_FOLDER_PATH>/.owners/<owner
id>.lock and holds an exclusive OS lock on it (flock on POSIX, msvcrt.locking on Windows) until
it exits: the OS releases it however the process ends, in any container sharing the folder. A
reader polling a pending task of another owner tries the same lock: refused, the owner runs; taken,
or no file, the owner stopped (the file is removed) and the task answers as failed. Errors other
than a refused lock (permission, file system without locks) count as running: the wait is then
bounded by NATIVE_SAVE_WAIT_TIMEOUT only. On NFS, Linux emulates flock with POSIX record locks:
two processes still exclude each other, two open files of one process do not.
Every microservice of a project must run on one host, or on a file system whose locks span its
clients (NFS with a working lock manager). Otherwise (NFS local_lock or nolock, many FUSE or blob
mounts, some SMB setups) a reader can take the lock of a live owner and answer its saves as stopped.
A process exiting normally removes its lock files once the outcomes of its saves are recorded.
A forked child inherits the lock fd of its parent (the parent then counts as running until the
child exits too) and gets its own owner id and lock files.

Threads: the request starts the save, adds its task and waits for saves (before writing to
the database); the save pool (_native_executor) writes the files; the recorder thread
(_native_save_recorder) records the outcomes of committed saves, in order, so that neither the
request nor the pool waits for the database write lock.
"""

from __future__ import annotations

# Standard library imports
import atexit
import contextlib
import errno
import logging
import os
import queue
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import flask
from opengeodeweb_microservice.database.background_task import BackgroundTask
from opengeodeweb_microservice.database.connection import (
    DatabaseNotInitializedError,
    ProjectSession,
    get_session,
)
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Mapping

    from sqlalchemy.orm import SessionTransaction

    from .geode_objects.geode_object import GeodeObject

logger = logging.getLogger(__name__)

# Native files are saved in background: the viewer only needs the viewables.
# Several files can be imported at once, hence the default pool size.
_native_executor = ThreadPoolExecutor(thread_name_prefix="native_save")
_native_saves_lock = threading.Lock()
# Windows refuses to replace a file a reader has open: the replace is retried meanwhile
NATIVE_REPLACE_RETRY_INTERVAL = 0.05
NATIVE_REPLACE_TIMEOUT = 10.0
# Delay before recording a save outcome again while SQLite reports the database locked,
# and between two reads of the task of a save of another process
NATIVE_SAVE_POLL_INTERVAL = 0.1
# Longest wait for a pending task: last resort when the stop of its owner cannot be seen
# (owner lock unusable, e.g. a file system without locks), or for a save that never ends
NATIVE_SAVE_WAIT_TIMEOUT = 600.0
# Longest wait at exit for the outcomes of finished saves to be recorded: about three write
# attempts, each refused only after the 5 s busy timeout of pysqlite
NATIVE_SAVE_DRAIN_TIMEOUT = 15.0
# Name prefix of the native files being written
NATIVE_TEMP_FILE_PREFIX = ".native-"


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
    temp_path = path.with_name(f"{NATIVE_TEMP_FILE_PREFIX}{uuid.uuid4().hex}{path.suffix}")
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
    """A background native save of this process, recorded in the database as task_id.

    A failed save keeps its object: a wait of this process retries it (see
    _retry_failed_native_save). healed, error and version change under _native_saves_lock.
    """

    future: Future[list[str]]
    task_id: str
    geode_object: GeodeObject
    native_path: str
    # Serializes the retries of a failed save, and the next save of the data after them
    retry_lock: threading.Lock = field(default_factory=threading.Lock)
    # Its task is committed: outcomes changed by a retry are recorded
    committed: bool = False
    # A retry wrote the file
    healed: bool = False
    # Error of the last retry
    error: BaseException | None = None
    # Retries done, and changes of the outcome to record
    attempts: int = 0
    version: int = 0

    def outcome(self) -> BaseException | None:
        """Error of the save, None once saved; the future must be done."""
        if self.healed:
            return None
        return self.error or self.future.exception()


# Owner of the tasks started by this process
_OWNER_ID = uuid.uuid4().hex


def owner_id() -> str:
    """Id of this process, recorded as the owner of the tasks it starts."""
    return _OWNER_ID


# Folder of the owner lock files, in the data folder: neither data nor exported
OWNERS_FOLDER = ".owners"
# Error of a pending task whose owner stopped
NATIVE_SAVE_OWNER_STOPPED = "the microservice saving it stopped"
# Lock files held by this process until it exits, by owners folder
_owner_locks: dict[Path, int] = {}
_owner_locks_lock = threading.Lock()
# Owners whose lock could not be checked, logged once
_unchecked_owners: set[str] = set()

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        """Lock fd exclusively without waiting: False if held by another open file."""
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            # Byte 0, locked even past the end of the empty file
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        """Lock fd exclusively without waiting: False if held by another open file."""
        # flock, not fcntl record locks: two open files conflict even in one process
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _owners_folder() -> Path:
    return Path(flask.current_app.config["DATA_FOLDER_PATH"]).resolve() / OWNERS_FOLDER


def _hold_owner_lock() -> None:
    """Create and lock the lock file of this process in the data folder, once.

    Called before adding a task: a reader never sees a task whose owner has no lock file.
    Raises OSError if the file cannot be created; a lock refused for another reason (e.g. no
    locks on the file system) is logged, the file kept: readers then wait for the timeout.
    The file is not created again: if it (or the owners folder) is deleted while this process
    runs, readers answer the later saves of this process as stopped.
    """
    folder = _owners_folder()
    with _owner_locks_lock:
        if folder in _owner_locks:
            return
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / f"{owner_id()}.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if not _try_lock(fd):
                logger.warning("Owner lock file of this process held by another in %s", folder)
        except OSError:
            logger.warning(
                "Owner lock file of this process not locked in %s", folder, exc_info=True
            )
        _owner_locks[folder] = fd


def _release_owner_locks() -> None:
    """Unlock and remove the lock files of this process, best effort: at exit, it no longer runs."""
    with _owner_locks_lock:
        locks = list(_owner_locks.items())
        _owner_locks.clear()
    for folder, fd in locks:
        with contextlib.suppress(OSError):
            _unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)
        # Closed first: Windows refuses to remove an open file
        with contextlib.suppress(OSError):
            (folder / f"{owner_id()}.lock").unlink(missing_ok=True)


def _log_unchecked_owner(owner: str, error: OSError) -> None:
    if owner not in _unchecked_owners:
        _unchecked_owners.add(owner)
        logger.warning("Owner lock of %s could not be checked", owner, exc_info=error)


def _open_owner_lock(path: Path) -> int:
    # Writable if possible: NFS emulates an exclusive flock with a write lock
    try:
        return os.open(path, os.O_RDWR)
    except PermissionError:
        # Lock file of another user: enough for local locks
        return os.open(path, os.O_RDONLY)


def _owner_stopped(owner: str) -> bool:
    """Whether the process owning tasks stopped: its lock file is missing or not held.

    A stale lock file is removed (best effort). An owner that cannot be checked runs.
    """
    path = _owners_folder() / f"{owner}.lock"
    try:
        fd = _open_owner_lock(path)
    except FileNotFoundError:
        return True
    except OSError as error:
        _log_unchecked_owner(owner, error)
        return False
    try:
        if not _try_lock(fd):
            return False
        _unlock(fd)
    except OSError as error:
        _log_unchecked_owner(owner, error)
        return False
    finally:
        os.close(fd)
    # Closed first: Windows refuses to remove an open file
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    return True


_native_saves: dict[str, _NativeSave] = {}
# Saves of this process whose latest outcome is not recorded yet, by task id
_native_save_tasks: dict[str, _NativeSave] = {}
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


def save_native_in_background(geode_object: GeodeObject, data_id: str, native_path: str) -> None:
    """Save the native file without blocking the request.

    A pending task is added in the session of the caller: committed with the request, it tells
    every process that the file is being written. It is deleted once saved, or marked failed.
    Called in an app context: the owner lock of this process is in its data folder.
    The save only uses the captured geode object: no app context nor DB session.
    A process killed mid-save (e.g. by the Werkzeug debug reloader, dev only) leaves a temporary
    file and a pending task, never a partial native file; readers see it stopped from its owner
    lock.
    """
    _hold_owner_lock()
    task = BackgroundTask.start(data_id, "save_native", owner_id())

    def save_native(previous: _NativeSave | None) -> list[str]:
        if previous is not None:
            # A re-save of the same data supersedes the previous one, whatever its outcome,
            # but never writes the same file at the same time. No deadlock: FIFO order puts
            # the previous save ahead in the queue or running.
            wait([previous.future])
            # Nor while a retry of the previous one writes: no retry starts once superseded
            with previous.retry_lock:
                pass
        return _save_native(geode_object, data_id, native_path)

    # One critical section: two re-saves of the same data cannot chain on the same previous
    with _native_saves_lock:
        previous = _native_saves.get(data_id)
        entry = _NativeSave(
            _native_executor.submit(save_native, previous), task.id, geode_object, native_path
        )
        _native_saves[data_id] = entry
        _native_save_tasks[task.id] = entry
    get_session().info.setdefault(_SESSION_NATIVE_SAVES, []).append((data_id, entry))


# Only the sessions of the project registry (get_session) start saves
@event.listens_for(ProjectSession, "after_commit")
def _record_committed_native_saves(session: ProjectSession) -> None:
    # A savepoint release is no commit of the tasks
    if session.in_nested_transaction():
        return
    for data_id, entry in session.info.pop(_SESSION_NATIVE_SAVES, []):
        with _native_saves_lock:
            entry.committed = True
        # Runs here if the save is already done: the recorder thread writes the outcome
        entry.future.add_done_callback(
            lambda _, data_id=data_id, entry=entry: _native_save_recorder.put(data_id, entry)
        )


@event.listens_for(ProjectSession, "after_transaction_end")
def _forget_uncommitted_native_saves(
    session: ProjectSession, transaction: SessionTransaction
) -> None:
    # Saves left here were not committed (rollback or close): their tasks do not exist
    if transaction.parent is not None:
        return
    for data_id, entry in session.info.pop(_SESSION_NATIVE_SAVES, []):
        entry.future.add_done_callback(
            lambda _, data_id=data_id, entry=entry: _forget_uncommitted_native_save(data_id, entry)
        )


def _forget_uncommitted_native_save(data_id: str, entry: _NativeSave) -> None:
    _drop_native_save(data_id, entry)
    with _native_saves_lock:
        _native_save_tasks.pop(entry.task_id, None)


def _record_native_save_outcome(data_id: str, entry: _NativeSave) -> None:
    # The latest outcome: a retry may have changed it since this recording was queued
    with _native_saves_lock:
        version = entry.version
        error = entry.outcome()
    if error is not None:
        # The entry stays: waits of this process retry it
        BackgroundTask.record_failed(entry.task_id, str(error))
    else:
        BackgroundTask.record_finished(entry.task_id)
        _drop_native_save(data_id, entry)
    with _native_saves_lock:
        if entry.version == version:
            _native_save_tasks.pop(entry.task_id, None)


class _NativeSaveRecorder:
    """Records the outcome of committed saves in the database, in order, on one daemon thread.

    Neither the request nor the save pool waits for the database write lock.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[str, _NativeSave]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # Held while an outcome is written: paused() keeps the database untouched
        self._writing = threading.Lock()
        # Outcomes queued or being recorded
        self._idle = threading.Condition()
        self._unrecorded = 0

    def put(self, data_id: str, entry: _NativeSave) -> None:
        with self._idle:
            self._unrecorded += 1
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="native_save_recorder", daemon=True
                )
                self._thread.start()
        self._queue.put((data_id, entry))

    @contextlib.contextmanager
    def paused(self) -> Generator[None]:
        """No outcome is written meanwhile: they are recorded after, in order."""
        with self._writing:
            yield

    def drain(self, timeout: float) -> bool:
        """Wait for every queued outcome to be recorded; whether they all were in time."""
        with self._idle:
            return self._idle.wait_for(lambda: self._unrecorded == 0, timeout)

    def _run(self) -> None:
        while True:
            data_id, entry = self._queue.get()
            try:
                self._record(data_id, entry)
            except Exception:
                logger.exception("Native save task of %s could not be recorded", data_id)
            finally:
                with self._idle:
                    self._unrecorded -= 1
                    self._idle.notify_all()

    def _record(self, data_id: str, entry: _NativeSave) -> None:
        # Another connection holds the write lock until it commits: never give up on that.
        # Each refusal comes after the 5 s busy timeout of pysqlite: one attempt every ~5.1 s
        while True:
            try:
                with self._writing:
                    _record_native_save_outcome(data_id, entry)
            except OperationalError as error:
                if not _is_database_locked(error):
                    raise
                time.sleep(NATIVE_SAVE_POLL_INTERVAL)
            else:
                return


_native_save_recorder = _NativeSaveRecorder()


def _is_database_locked(error: OperationalError) -> bool:
    """Whether SQLite refused the statement on a lock (SQLITE_BUSY or SQLITE_LOCKED)"""
    code = getattr(error.orig, "sqlite_errorcode", None)
    # Extended codes (e.g. SQLITE_BUSY_SNAPSHOT) keep the primary code in their low byte
    return isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def native_save_records_paused() -> contextlib.AbstractContextManager[None]:
    """No outcome of a save is recorded meanwhile, e.g. while the database is replaced.

    Recorded after, in order, in the database open then.
    """
    return _native_save_recorder.paused()


def drain_native_save_records() -> bool:
    """Wait, at most NATIVE_SAVE_DRAIN_TIMEOUT, for the outcomes of finished saves to be recorded.

    Outcomes left unrecorded at exit leave pending tasks: other processes answer them as failed
    (owner stopped) once this process exits. Whether every outcome was recorded.
    """
    drained = _native_save_recorder.drain(NATIVE_SAVE_DRAIN_TIMEOUT)
    if not drained:
        logger.warning(
            "Outcomes of native saves not recorded after %g s", NATIVE_SAVE_DRAIN_TIMEOUT
        )
    return drained


def _exit() -> None:
    # Lock files removed after the drain: readers keep waiting for the outcomes meanwhile
    drain_native_save_records()
    _release_owner_locks()


atexit.register(_exit)


def _reset_after_fork() -> None:
    """A forked child is another owner: it neither holds the locks nor runs the saves of its
    parent (whose lock fds it keeps open, unused)."""
    global _OWNER_ID, _owner_locks, _owner_locks_lock, _native_saves_lock  # noqa: PLW0603
    global _native_saves, _native_save_tasks, _native_save_recorder, _native_executor  # noqa: PLW0603
    _OWNER_ID = uuid.uuid4().hex
    _owner_locks = {}
    _owner_locks_lock = threading.Lock()
    _native_saves_lock = threading.Lock()
    _native_saves = {}
    _native_save_tasks = {}
    _native_save_recorder = _NativeSaveRecorder()
    # The parent's pool: its queued saves must not run here
    _native_executor = ThreadPoolExecutor(thread_name_prefix="native_save")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _drop_native_save(data_id: str, entry: _NativeSave) -> None:
    with _native_saves_lock:
        if _native_saves.get(data_id) is entry:
            del _native_saves[data_id]


def _discard_native_save(data_id: str) -> None:
    """Wait for the save of data_id in this process, if any, and forget it whatever its outcome."""
    with _native_saves_lock:
        entry = _native_saves.get(data_id)
    if entry is None:
        return
    wait([entry.future])
    # Dropped once no retry writes: none starts after
    with entry.retry_lock:
        error = entry.outcome()
        if error is not None:
            logger.warning("Discarded failed native save of %s", data_id, exc_info=error)
        _drop_native_save(data_id, entry)


def forget_native_saves(data_id: str) -> None:
    """Wait for the native saves of data_id, of every process, and forget them.

    A save that failed or never ends is logged. The tasks of data_id are deleted in the session
    of the caller. With the database closed (import_project), only the save of this process is
    waited for.
    """
    _discard_native_save(data_id)
    with contextlib.suppress(DatabaseNotInitializedError):
        _forget_native_save_tasks(data_id)


def _forget_native_save_tasks(data_id: str) -> None:
    # A save that failed or never ends does not prevent the removal
    errors, pending = _settled_native_save_tasks([data_id], None)
    if data_id in errors:
        logger.warning(
            "Removing %s, whose native file could not be saved: %s", data_id, errors[data_id]
        )
    if pending:
        logger.warning(
            "Removing %s, whose native save is still pending after %g s",
            data_id,
            NATIVE_SAVE_WAIT_TIMEOUT,
        )
    BackgroundTask.delete_of_data(data_id)


def _wait_local_native_save(data_id: str) -> _NativeSave | None:
    """Wait for the latest save of data_id in this process, and for any superseding it meanwhile.

    Returns the last save waited for. The entry is not awaited to be dropped: that happens only
    once its transaction is committed.
    """
    waited: _NativeSave | None = None
    while True:
        with _native_saves_lock:
            entry = _native_saves.get(data_id)
        if entry is None or entry is waited:
            return waited
        wait([entry.future])
        waited = entry


def _retry_failed_native_save(data_id: str, entry: _NativeSave) -> BaseException | None:
    """Write the native file of a failed save again, on the calling thread: its new error.

    Heals transient failures (e.g. a reader holding the file on Windows). Never two writes of
    one data at once: retries are serialized, and a save superseding entry waits for them.
    The new outcome is recorded if the task is committed, otherwise at the commit.
    """
    attempts = entry.attempts
    with entry.retry_lock:
        with _native_saves_lock:
            # Retried meanwhile by another wait, superseded or discarded: no new attempt
            if (
                entry.attempts != attempts
                or entry.healed
                or _native_saves.get(data_id) is not entry
            ):
                return entry.outcome()
            entry.attempts += 1
        error: Exception | None = None
        try:
            write_native(entry.geode_object, entry.native_path)
        except Exception as write_error:
            logger.warning("Native save of %s failed again", data_id, exc_info=True)
            error = write_error
        else:
            logger.info("Native file of %s saved on retry", data_id)
        with _native_saves_lock:
            if error is None:
                entry.healed = True
            else:
                entry.error = error
            entry.version += 1
            if entry.committed:
                _native_save_tasks[entry.task_id] = entry
                _native_save_recorder.put(data_id, entry)
        return error


def _committed_native_save_tasks(
    data_ids: Collection[str] | None, task_ids: Collection[str] | None
) -> list[BackgroundTask]:
    """Committed save tasks of data_ids (every data if None), of every process, among task_ids
    unless None.

    Read in a session of its own: the request may hold the write lock, and its session would
    not see the commits made meanwhile.
    """
    tasks = BackgroundTask.read_committed("save_native", data_ids)
    if task_ids is None:
        return tasks
    return [task for task in tasks if task.id in task_ids]


def _stopped(owner: str, checked: dict[str, bool]) -> bool:
    if owner not in checked:
        checked[owner] = _owner_stopped(owner)
    return checked[owner]


def _native_save_task_outcomes(tasks: list[BackgroundTask]) -> tuple[dict[str, str], list[str]]:
    """Errors of the failed tasks by data, and the data whose task is pending.

    A task of this process whose latest outcome is not recorded yet is settled by that outcome,
    once its save is done: recording it may wait for the write lock of this very request.
    A pending task of another process that stopped fails with NATIVE_SAVE_OWNER_STOPPED.
    """
    errors: dict[str, str] = {}
    pending: list[str] = []
    # Each owner is checked once per call
    checked: dict[str, bool] = {}
    for task in tasks:
        with _native_saves_lock:
            entry = _native_save_tasks.get(task.id)
            outcome = None if entry is None or not entry.future.done() else entry.outcome()
        if entry is not None:
            if not entry.future.done():
                pending.append(task.data_id)
            elif outcome is not None:
                errors[task.data_id] = str(outcome)
        elif task.state == "failed":
            errors[task.data_id] = task.error or ""
        elif task.owner != owner_id() and _stopped(task.owner, checked):
            errors[task.data_id] = NATIVE_SAVE_OWNER_STOPPED
        else:
            pending.append(task.data_id)
    return errors, pending


def _settled_native_save_tasks(
    data_ids: list[str] | None, task_ids: Collection[str] | None
) -> tuple[dict[str, str], list[str]]:
    """Wait until no committed save task of data_ids (every data if None), among task_ids
    unless None, is pending.

    Returns the errors of the failed saves by data, and the data still pending after
    NATIVE_SAVE_WAIT_TIMEOUT. A read refused because another connection is committing counts
    as still pending: until a first read, data_ids are the pending data, or the error is raised
    at the deadline if data_ids is None.
    """
    deadline = time.monotonic() + NATIVE_SAVE_WAIT_TIMEOUT
    errors: dict[str, str] = {}
    pending = data_ids or []
    read = False
    while True:
        try:
            tasks = _committed_native_save_tasks(data_ids, task_ids)
        except OperationalError as error:
            if not _is_database_locked(error):
                raise
            now = time.monotonic()
            if not read and data_ids is None and now >= deadline:
                raise
        else:
            read = True
            errors, pending = _native_save_task_outcomes(tasks)
            if not pending:
                return errors, pending
            now = time.monotonic()
        if now >= deadline:
            return errors, pending
        time.sleep(NATIVE_SAVE_POLL_INTERVAL)


def _local_native_save_error(data_id: str) -> BaseException | None:
    """Error of the latest save of data_id in this process, while it is the state of the data.

    A failure is retried once per call (see _retry_failed_native_save). Once recorded, it lasts
    as long as its task: when the data was removed or re-saved by another process meanwhile,
    the entry is dropped and the database is followed.
    """
    entry = _wait_local_native_save(data_id)
    if entry is None:
        return None
    with _native_saves_lock:
        if entry.outcome() is None:
            return None
        recorded = entry.task_id not in _native_save_tasks
    if recorded and not _task_is_current(data_id, entry):
        _drop_native_save(data_id, entry)
        return None
    return _retry_failed_native_save(data_id, entry)


def _task_is_current(data_id: str, entry: _NativeSave) -> bool:
    """Whether the task of entry is still in the database: unknown counts as current."""
    try:
        tasks = _committed_native_save_tasks([data_id], [entry.task_id])
    except DatabaseNotInitializedError:
        return True
    except OperationalError as error:
        if not _is_database_locked(error):
            raise
        return True
    return bool(tasks)


def _abort_unsaved(errors: dict[str, str], pending: list[str]) -> None:
    """Abort once, naming every data whose native file could not be saved or is still pending."""
    messages = []
    if errors:
        failed = ", ".join(f"{data_id} ({error})" for data_id, error in errors.items())
        messages.append(f"Native files could not be saved: {failed}")
    if pending:
        messages.append(
            f"Native files still pending after {NATIVE_SAVE_WAIT_TIMEOUT:g} s "
            f"(the microservices saving them may have stopped): {', '.join(pending)}"
        )
    if messages:
        flask.abort(500, "; ".join(messages))


def wait_native_saved(data_id: str) -> None:
    """Wait for the native save of data_id, by this process or by another one, if any.

    Call it before writing to the database: a request holding SQLite's write lock while it waits
    for the save of another process blocks the recording of that save until the timeout.
    """
    error = _local_native_save_error(data_id)
    if error is not None:
        flask.abort(500, f"Native file of {data_id} could not be saved: {error}")
    errors, pending = _settled_native_save_tasks([data_id], None)
    if data_id in errors:
        flask.abort(500, f"Native file of {data_id} could not be saved: {errors[data_id]}")
    if pending:
        flask.abort(
            500,
            f"Native file of {data_id} still pending after {NATIVE_SAVE_WAIT_TIMEOUT:g} s "
            "(the microservice saving it may have stopped)",
        )


def wait_all_native_saved() -> None:
    """Wait for every native save, of this process and of the others.

    Aborts once, naming every data whose native file could not be saved or is still pending.
    Call it before writing to the database (see wait_native_saved).
    """
    with _native_saves_lock:
        local = list(_native_saves)
    errors = {
        data_id: str(error)
        for data_id in local
        if (error := _local_native_save_error(data_id)) is not None
    }
    task_errors, pending = _settled_native_save_tasks(None, None)
    _abort_unsaved(task_errors | errors, pending)


def wait_native_saves_of(data_ids: Collection[str], tasks: Mapping[str, str]) -> None:
    """Wait for the native saves of data_ids: in this process, and the tasks (id: data id).

    Aborts once, naming every data whose native file could not be saved or is still pending.
    Call it before writing to the database (see wait_native_saved).
    """
    errors = {
        data_id: str(error)
        for data_id in data_ids
        if (error := _local_native_save_error(data_id)) is not None
    }
    task_errors: dict[str, str] = {}
    pending: list[str] = []
    if tasks:
        task_errors, pending = _settled_native_save_tasks(list(tasks.values()), tasks)
    _abort_unsaved(task_errors | errors, pending)
