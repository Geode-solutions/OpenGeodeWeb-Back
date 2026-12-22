"""Files of a data saved in background, waited for by every microservice sharing the project.

Each kind of save (BackgroundTaskKind) writes its own files: the native file (save_native), the
simplified light viewable (save_light_viewable, slow: a bounding box answers the import meanwhile).
A data has at most one save of each kind at a time; below, "the data" means the data and the kind.

Local entry of one save (_BackgroundSave in _saves, while it is the latest save of the data):
- running: its job writes the file, retrying a failure once;
- done: dropped once its outcome is recorded;
- failed: kept, each wait of this process retries the write once (healed: done); once its
  recorded task is gone from the database (data removed or re-saved by another process), dropped
  by the next wait of this process for the data, not before;
- superseded: replaced by a re-save of the data, which waits for it (and its retries) first;
- discarded: dropped by forget_saves (data removed, every kind), whatever its outcome.
A save whose transaction ends without commit records nothing and is dropped once done.

Its task (a background_tasks row of the project database, read by every process, owned by
owner_id()):
- pending: added in the session of the request starting the save, committed with it;
- deleted once saved, or failed with the error (a retry records its new outcome);
- superseded: a new save of the data deletes the previous task before adding its own, so the
  previous row is gone once the new save commits; the outcome of the previous save then updates
  no row.
No row: nothing to wait for. forget_saves deletes the tasks of a removed data.
The native file is written atomically (write_native); the light viewable is not, so it is read
only once waited for.

Owner lock: before adding its first task, a process creates <DATA_FOLDER_PATH>/.owners/<owner
id>.lock and holds an exclusive OS lock on it (flock on POSIX, msvcrt.locking on Windows) until
it exits: the OS releases it however the process ends, in any container sharing the folder. A
reader polling a pending task of another owner tries the same lock: refused, the owner runs; taken,
or no file, the owner stopped (the file is removed) and the task answers as failed. Errors other
than a refused lock (permission, file system without locks) count as running: the wait is then
bounded by SAVE_WAIT_TIMEOUT only. On NFS, Linux emulates flock with POSIX record locks:
two processes still exclude each other, two open files of one process do not.
Every microservice of a project must run on one host, or on a file system whose locks span its
clients (NFS with a working lock manager). Otherwise (NFS local_lock or nolock, many FUSE or blob
mounts, some SMB setups) a reader can take the lock of a live owner and answer its saves as stopped.
A process exiting normally removes its lock files once the outcomes of its saves are recorded.
A forked child inherits the lock fd of its parent (the parent then counts as running until the
child exits too) and gets its own owner id and lock files.

Threads: the request starts the save, adds its task and waits for saves (before writing to
the database); the save pool (_executor) writes the files; the recorder thread
(_save_recorder) records the outcomes of committed saves, in order, so that neither the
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
from opengeodeweb_microservice.database.background_task import BackgroundTask, BackgroundTaskKind
from opengeodeweb_microservice.database.connection import (
    DatabaseNotInitializedError,
    ProjectSession,
    get_session,
)
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

# Local application imports
from .exception_description import exception_description

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Mapping

    from sqlalchemy.orm import SessionTransaction

    from .geode_objects.geode_object import GeodeObject

logger = logging.getLogger(__name__)

# Files are saved in background: the viewer first only needs the viewables.
# Several files can be imported at once, hence the default pool size.
_executor = ThreadPoolExecutor(thread_name_prefix="background_save")
_saves_lock = threading.Lock()
# Windows refuses to replace a file a reader has open: the replace is retried meanwhile
NATIVE_REPLACE_RETRY_INTERVAL = 0.05
NATIVE_REPLACE_TIMEOUT = 10.0
# Delay before recording a save outcome again while SQLite reports the database locked,
# and between two reads of the task of a save of another process
SAVE_POLL_INTERVAL = 0.1
# Longest wait for a pending task: last resort when the stop of its owner cannot be seen
# (owner lock unusable, e.g. a file system without locks), or for a save that never ends
SAVE_WAIT_TIMEOUT = 600.0
# Longest wait at exit for the outcomes of finished saves to be recorded: about three write
# attempts, each refused only after the 5 s busy timeout of pysqlite
SAVE_DRAIN_TIMEOUT = 15.0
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


# The files of each kind of save, as the logs and errors name them
_FILE_LABELS: dict[BackgroundTaskKind, str] = {
    "save_native": "native file",
    "save_light_viewable": "light viewable",
}

# A save of this process is the latest one of a data and kind
_SaveKey = tuple[BackgroundTaskKind, str]


@dataclass
class _BackgroundSave:
    """A background save of this process, recorded in the database as task_id.

    A failed save keeps its write: a wait of this process retries it (see
    _retry_failed_save). healed, error and version change under _saves_lock.
    """

    future: Future[object]
    task_id: str
    # Writes the files, from what it captured: no app context nor DB session
    write: Callable[[], object]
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
SAVE_OWNER_STOPPED = "the microservice saving it stopped"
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


_saves: dict[_SaveKey, _BackgroundSave] = {}
# Saves of this process whose latest outcome is not recorded yet, by task id
_save_tasks: dict[str, _BackgroundSave] = {}
# Saves started in the transaction of a session, recorded once it ends
_SESSION_SAVES = "opengeodeweb_back.background_saves"


def _write_retrying_once(key: _SaveKey, write: Callable[[], object]) -> object:
    """Write the files of a save, retrying a failure once."""
    kind, data_id = key
    try:
        return write()
    except Exception:
        logger.warning(
            "%s save of %s failed, retrying",
            _FILE_LABELS[kind].capitalize(),
            data_id,
            exc_info=True,
        )
    try:
        return write()
    except Exception:
        logger.exception("%s of %s could not be saved", _FILE_LABELS[kind].capitalize(), data_id)
        raise


def save_native_in_background(geode_object: GeodeObject, data_id: str, native_path: str) -> None:
    """Save the native file without blocking the request (see _save_in_background).

    A process killed mid-save leaves a temporary file, never a partial native file.
    """
    _save_in_background("save_native", data_id, lambda: write_native(geode_object, native_path))


def save_light_viewable_in_background(
    geode_object: GeodeObject, data_id: str, light_viewable_path: str
) -> None:
    """Save the simplified light viewable without blocking the request (see _save_in_background).

    light_viewable_path has no extension: the geode object picks it.
    """
    _save_in_background(
        "save_light_viewable",
        data_id,
        lambda: geode_object.save_light_viewable(light_viewable_path),
    )


def _save_in_background(
    kind: BackgroundTaskKind, data_id: str, write: Callable[[], object]
) -> None:
    """Write files of data_id without blocking the request.

    A pending task is added in the session of the caller: committed with the request, it tells
    every process that the files are being written. It is deleted once saved, or marked failed.
    Called in an app context: the owner lock of this process is in its data folder.
    A process killed mid-save (e.g. by the Werkzeug debug reloader, dev only) leaves a pending
    task; readers see it stopped from its owner lock.
    """
    _hold_owner_lock()
    task = BackgroundTask.start(data_id, kind, owner_id())
    key: _SaveKey = (kind, data_id)

    def save(previous: _BackgroundSave | None) -> object:
        if previous is not None:
            # A re-save of the same data supersedes the previous one, whatever its outcome,
            # but never writes the same file at the same time. No deadlock: FIFO order puts
            # the previous save ahead in the queue or running.
            wait([previous.future])
            # Nor while a retry of the previous one writes: no retry starts once superseded
            with previous.retry_lock:
                pass
        return _write_retrying_once(key, write)

    # One critical section: two re-saves of the same data cannot chain on the same previous
    with _saves_lock:
        previous = _saves.get(key)
        entry = _BackgroundSave(_executor.submit(save, previous), task.id, write)
        _saves[key] = entry
        _save_tasks[task.id] = entry
    get_session().info.setdefault(_SESSION_SAVES, []).append((key, entry))


# Only the sessions of the project registry (get_session) start saves
@event.listens_for(ProjectSession, "after_commit")
def _record_committed_saves(session: ProjectSession) -> None:
    # A savepoint release is no commit of the tasks
    if session.in_nested_transaction():
        return
    for key, entry in session.info.pop(_SESSION_SAVES, []):
        with _saves_lock:
            entry.committed = True
        # Runs here if the save is already done: the recorder thread writes the outcome
        entry.future.add_done_callback(
            lambda _, key=key, entry=entry: _save_recorder.put(key, entry)
        )


@event.listens_for(ProjectSession, "after_transaction_end")
def _forget_uncommitted_saves(session: ProjectSession, transaction: SessionTransaction) -> None:
    # Saves left here were not committed (rollback or close): their tasks do not exist
    if transaction.parent is not None:
        return
    for key, entry in session.info.pop(_SESSION_SAVES, []):
        entry.future.add_done_callback(
            lambda _, key=key, entry=entry: _forget_uncommitted_save(key, entry)
        )


def _forget_uncommitted_save(key: _SaveKey, entry: _BackgroundSave) -> None:
    _drop_save(key, entry)
    with _saves_lock:
        _save_tasks.pop(entry.task_id, None)


def _record_save_outcome(key: _SaveKey, entry: _BackgroundSave) -> None:
    # The latest outcome: a retry may have changed it since this recording was queued
    with _saves_lock:
        version = entry.version
        error = entry.outcome()
    if error is not None:
        # The entry stays: waits of this process retry it
        BackgroundTask.record_failed(entry.task_id, exception_description(error))
    else:
        BackgroundTask.record_finished(entry.task_id)
        _drop_save(key, entry)
    with _saves_lock:
        if entry.version == version:
            _save_tasks.pop(entry.task_id, None)


class _SaveRecorder:
    """Records the outcome of committed saves in the database, in order, on one daemon thread.

    Neither the request nor the save pool waits for the database write lock.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue[tuple[_SaveKey, _BackgroundSave]] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # Held while an outcome is written: paused() keeps the database untouched
        self._writing = threading.Lock()
        # Outcomes queued or being recorded
        self._idle = threading.Condition()
        self._unrecorded = 0

    def put(self, key: _SaveKey, entry: _BackgroundSave) -> None:
        with self._idle:
            self._unrecorded += 1
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="background_save_recorder", daemon=True
                )
                self._thread.start()
        self._queue.put((key, entry))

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
            key, entry = self._queue.get()
            try:
                self._record(key, entry)
            except Exception:
                logger.exception(
                    "%s save task of %s could not be recorded",
                    _FILE_LABELS[key[0]].capitalize(),
                    key[1],
                )
            finally:
                with self._idle:
                    self._unrecorded -= 1
                    self._idle.notify_all()

    def _record(self, key: _SaveKey, entry: _BackgroundSave) -> None:
        # Another connection holds the write lock until it commits: never give up on that.
        # Each refusal comes after the 5 s busy timeout of pysqlite: one attempt every ~5.1 s
        while True:
            try:
                with self._writing:
                    _record_save_outcome(key, entry)
            except OperationalError as error:
                if not _is_database_locked(error):
                    raise
                time.sleep(SAVE_POLL_INTERVAL)
            else:
                return


_save_recorder = _SaveRecorder()


def _is_database_locked(error: OperationalError) -> bool:
    """Whether SQLite refused the statement on a lock (SQLITE_BUSY or SQLITE_LOCKED)"""
    code = getattr(error.orig, "sqlite_errorcode", None)
    # Extended codes (e.g. SQLITE_BUSY_SNAPSHOT) keep the primary code in their low byte
    return isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def save_records_paused() -> contextlib.AbstractContextManager[None]:
    """No outcome of a save is recorded meanwhile, e.g. while the database is replaced.

    Recorded after, in order, in the database open then.
    """
    return _save_recorder.paused()


def drain_save_records() -> bool:
    """Wait, at most SAVE_DRAIN_TIMEOUT, for the outcomes of finished saves to be recorded.

    Outcomes left unrecorded at exit leave pending tasks: other processes answer them as failed
    (owner stopped) once this process exits. Whether every outcome was recorded.
    """
    drained = _save_recorder.drain(SAVE_DRAIN_TIMEOUT)
    if not drained:
        logger.warning("Outcomes of background saves not recorded after %g s", SAVE_DRAIN_TIMEOUT)
    return drained


def _exit() -> None:
    # Lock files removed after the drain: readers keep waiting for the outcomes meanwhile
    drain_save_records()
    _release_owner_locks()


atexit.register(_exit)


def _reset_after_fork() -> None:
    """A forked child is another owner: it neither holds the locks nor runs the saves of its
    parent (whose lock fds it keeps open, unused)."""
    global _OWNER_ID, _owner_locks, _owner_locks_lock, _saves_lock  # noqa: PLW0603
    global _saves, _save_tasks, _save_recorder, _executor  # noqa: PLW0603
    _OWNER_ID = uuid.uuid4().hex
    _owner_locks = {}
    _owner_locks_lock = threading.Lock()
    _saves_lock = threading.Lock()
    _saves = {}
    _save_tasks = {}
    _save_recorder = _SaveRecorder()
    # The parent's pool: its queued saves must not run here
    _executor = ThreadPoolExecutor(thread_name_prefix="background_save")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _drop_save(key: _SaveKey, entry: _BackgroundSave) -> None:
    with _saves_lock:
        if _saves.get(key) is entry:
            del _saves[key]


def _discard_save(key: _SaveKey) -> None:
    """Wait for the save of key in this process, if any, and forget it whatever its outcome."""
    with _saves_lock:
        entry = _saves.get(key)
    if entry is None:
        return
    wait([entry.future])
    # Dropped once no retry writes: none starts after
    with entry.retry_lock:
        error = entry.outcome()
        if error is not None:
            kind, data_id = key
            logger.warning(
                "Discarded failed %s save of %s", _FILE_LABELS[kind], data_id, exc_info=error
            )
        _drop_save(key, entry)


def forget_saves(data_id: str) -> None:
    """Wait for the saves of data_id, of every kind and every process, and forget them.

    A save that failed or never ends is logged. The tasks of data_id are deleted in the session
    of the caller. With the database closed (import_project), only the saves of this process are
    waited for.
    """
    for kind in _FILE_LABELS:
        _discard_save((kind, data_id))
    with contextlib.suppress(DatabaseNotInitializedError):
        _forget_save_tasks(data_id)


def _forget_save_tasks(data_id: str) -> None:
    # A save that failed or never ends does not prevent the removal
    for kind, label in _FILE_LABELS.items():
        errors, pending = _settled_save_tasks(kind, [data_id], None)
        if data_id in errors:
            logger.warning(
                "Removing %s, whose %s could not be saved: %s", data_id, label, errors[data_id]
            )
        if pending:
            logger.warning(
                "Removing %s, whose %s save is still pending after %g s",
                data_id,
                label,
                SAVE_WAIT_TIMEOUT,
            )
    BackgroundTask.delete_of_data(data_id)


def _wait_local_save(key: _SaveKey) -> _BackgroundSave | None:
    """Wait for the latest save of key in this process, and for any superseding it meanwhile.

    Returns the last save waited for. The entry is not awaited to be dropped: that happens only
    once its transaction is committed.
    """
    waited: _BackgroundSave | None = None
    while True:
        with _saves_lock:
            entry = _saves.get(key)
        if entry is None or entry is waited:
            return waited
        wait([entry.future])
        waited = entry


def _retry_failed_save(key: _SaveKey, entry: _BackgroundSave) -> BaseException | None:
    """Write the files of a failed save again, on the calling thread: its new error.

    Heals transient failures (e.g. a reader holding the file on Windows). Never two writes of
    one data at once: retries are serialized, and a save superseding entry waits for them.
    The new outcome is recorded if the task is committed, otherwise at the commit.
    """
    kind, data_id = key
    attempts = entry.attempts
    with entry.retry_lock:
        with _saves_lock:
            # Retried meanwhile by another wait, superseded or discarded: no new attempt
            if entry.attempts != attempts or entry.healed or _saves.get(key) is not entry:
                return entry.outcome()
            entry.attempts += 1
        error: Exception | None = None
        try:
            entry.write()
        except Exception as write_error:
            logger.warning(
                "%s save of %s failed again",
                _FILE_LABELS[kind].capitalize(),
                data_id,
                exc_info=True,
            )
            error = write_error
        else:
            logger.info("%s of %s saved on retry", _FILE_LABELS[kind].capitalize(), data_id)
        with _saves_lock:
            if error is None:
                entry.healed = True
            else:
                entry.error = error
            entry.version += 1
            if entry.committed:
                _save_tasks[entry.task_id] = entry
                _save_recorder.put(key, entry)
        return error


def _committed_save_tasks(
    kind: BackgroundTaskKind, data_ids: Collection[str] | None, task_ids: Collection[str] | None
) -> list[BackgroundTask]:
    """Committed save tasks of a kind, of data_ids (every data if None), of every process, among
    task_ids unless None.

    Read in a session of its own: the request may hold the write lock, and its session would
    not see the commits made meanwhile.
    """
    tasks = BackgroundTask.read_committed(kind, data_ids)
    if task_ids is None:
        return tasks
    return [task for task in tasks if task.id in task_ids]


def _stopped(owner: str, checked: dict[str, bool]) -> bool:
    if owner not in checked:
        checked[owner] = _owner_stopped(owner)
    return checked[owner]


def _save_task_outcomes(tasks: list[BackgroundTask]) -> tuple[dict[str, str], list[str]]:
    """Errors of the failed tasks by data, and the data whose task is pending.

    A task of this process whose latest outcome is not recorded yet is settled by that outcome,
    once its save is done: recording it may wait for the write lock of this very request.
    A pending task of another process that stopped fails with SAVE_OWNER_STOPPED.
    """
    errors: dict[str, str] = {}
    pending: list[str] = []
    # Each owner is checked once per call
    checked: dict[str, bool] = {}
    for task in tasks:
        with _saves_lock:
            entry = _save_tasks.get(task.id)
            outcome = None if entry is None or not entry.future.done() else entry.outcome()
        if entry is not None:
            if not entry.future.done():
                pending.append(task.data_id)
            elif outcome is not None:
                errors[task.data_id] = str(outcome)
        elif task.state == "failed":
            errors[task.data_id] = task.error or ""
        elif task.owner != owner_id() and _stopped(task.owner, checked):
            errors[task.data_id] = SAVE_OWNER_STOPPED
        else:
            pending.append(task.data_id)
    return errors, pending


def _settled_save_tasks(
    kind: BackgroundTaskKind, data_ids: list[str] | None, task_ids: Collection[str] | None
) -> tuple[dict[str, str], list[str]]:
    """Wait until no committed save task of a kind, of data_ids (every data if None), among
    task_ids unless None, is pending.

    Returns the errors of the failed saves by data, and the data still pending after
    SAVE_WAIT_TIMEOUT. A read refused because another connection is committing counts
    as still pending: until a first read, data_ids are the pending data, or the error is raised
    at the deadline if data_ids is None.
    """
    deadline = time.monotonic() + SAVE_WAIT_TIMEOUT
    errors: dict[str, str] = {}
    pending = data_ids or []
    read = False
    while True:
        try:
            tasks = _committed_save_tasks(kind, data_ids, task_ids)
        except OperationalError as error:
            if not _is_database_locked(error):
                raise
            now = time.monotonic()
            if not read and data_ids is None and now >= deadline:
                raise
        else:
            read = True
            errors, pending = _save_task_outcomes(tasks)
            if not pending:
                return errors, pending
            now = time.monotonic()
        if now >= deadline:
            return errors, pending
        time.sleep(SAVE_POLL_INTERVAL)


def _local_save_error(key: _SaveKey) -> BaseException | None:
    """Error of the latest save of key in this process, while it is the state of the data.

    A failure is retried once per call (see _retry_failed_save). Once recorded, it lasts
    as long as its task: when the data was removed or re-saved by another process meanwhile,
    the entry is dropped and the database is followed.
    """
    entry = _wait_local_save(key)
    if entry is None:
        return None
    with _saves_lock:
        if entry.outcome() is None:
            return None
        recorded = entry.task_id not in _save_tasks
    if recorded and not _task_is_current(key, entry):
        _drop_save(key, entry)
        return None
    return _retry_failed_save(key, entry)


def _task_is_current(key: _SaveKey, entry: _BackgroundSave) -> bool:
    """Whether the task of entry is still in the database: unknown counts as current."""
    kind, data_id = key
    try:
        tasks = _committed_save_tasks(kind, [data_id], [entry.task_id])
    except DatabaseNotInitializedError:
        return True
    except OperationalError as error:
        if not _is_database_locked(error):
            raise
        return True
    return bool(tasks)


def _abort_unsaved(kind: BackgroundTaskKind, errors: dict[str, str], pending: list[str]) -> None:
    """Abort once, naming every data whose files could not be saved or are still pending."""
    label = _FILE_LABELS[kind].capitalize()
    messages = []
    if errors:
        failed = ", ".join(f"{data_id} ({error})" for data_id, error in errors.items())
        messages.append(f"{label}s could not be saved: {failed}")
    if pending:
        messages.append(
            f"{label}s still pending after {SAVE_WAIT_TIMEOUT:g} s "
            f"(the microservices saving them may have stopped): {', '.join(pending)}"
        )
    if messages:
        flask.abort(500, "; ".join(messages))


def wait_saved(kind: BackgroundTaskKind, data_id: str) -> None:
    """Wait for the save of a kind of data_id, by this process or by another one, if any.

    Call it before writing to the database: a request holding SQLite's write lock while it waits
    for the save of another process blocks the recording of that save until the timeout.
    """
    label = _FILE_LABELS[kind].capitalize()
    error = _local_save_error((kind, data_id))
    if error is not None:
        description = exception_description(error)
        flask.abort(500, f"{label} of {data_id} could not be saved: {description}")
    errors, pending = _settled_save_tasks(kind, [data_id], None)
    if data_id in errors:
        flask.abort(500, f"{label} of {data_id} could not be saved: {errors[data_id]}")
    if pending:
        flask.abort(
            500,
            f"{label} of {data_id} still pending after {SAVE_WAIT_TIMEOUT:g} s "
            "(the microservice saving it may have stopped)",
        )


def wait_all_saved(kind: BackgroundTaskKind) -> None:
    """Wait for every save of a kind, of this process and of the others.

    Aborts once, naming every data whose files could not be saved or are still pending.
    Call it before writing to the database (see wait_saved).
    """
    with _saves_lock:
        local = [data_id for save_kind, data_id in _saves if save_kind == kind]
    errors = {
        data_id: exception_description(error)
        for data_id in local
        if (error := _local_save_error((kind, data_id))) is not None
    }
    task_errors, pending = _settled_save_tasks(kind, None, None)
    _abort_unsaved(kind, task_errors | errors, pending)


def wait_saves_of(
    kind: BackgroundTaskKind, data_ids: Collection[str], tasks: Mapping[str, str]
) -> None:
    """Wait for the saves of a kind of data_ids: in this process, and the tasks (id: data id).

    Aborts once, naming every data whose files could not be saved or are still pending.
    Call it before writing to the database (see wait_saved).
    """
    errors = {
        data_id: exception_description(error)
        for data_id in data_ids
        if (error := _local_save_error((kind, data_id))) is not None
    }
    task_errors: dict[str, str] = {}
    pending: list[str] = []
    if tasks:
        task_errors, pending = _settled_save_tasks(kind, list(tasks.values()), tasks)
    _abort_unsaved(kind, task_errors | errors, pending)
