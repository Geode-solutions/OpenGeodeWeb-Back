from __future__ import annotations

# Standard library imports
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

# Third party imports
import flask

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


@dataclass
class _BackgroundSave:
    """A background save. Its callable is kept until it is saved, to retry a failure."""

    future: Future[object]
    save: Callable[[], object]
    # Held by a synchronous retry: a later save of the same data waits for it
    retry_lock: threading.Lock = field(default_factory=threading.Lock)
    retried: bool = False


class BackgroundSaves:
    """Files of a data saved without blocking the request, one pending save per data.

    A task only uses what its callable captured: no app context nor DB session.
    The Werkzeug debug reloader may kill a save mid-write (dev only).
    """

    def __init__(self, name: str) -> None:
        self.name = name
        # Several files can be imported at once, hence the default pool size
        self._executor = ThreadPoolExecutor(thread_name_prefix=f"{name.replace(' ', '_')}_save")
        self._lock = threading.Lock()
        self._saves: dict[str, _BackgroundSave] = {}

    def submit(self, data_id: str, save: Callable[[], object]) -> None:
        """Run save in background as the pending save of data_id."""

        def run(previous: _BackgroundSave | None) -> object:
            if previous is not None:
                # A re-save of the same data supersedes the previous one, whatever its outcome,
                # but never writes the same file at the same time. No deadlock: FIFO order puts
                # the previous save ahead in the queue or running.
                wait([previous.future])
                with previous.retry_lock:
                    pass
            return save()

        # One critical section: two re-saves of the same data cannot chain on the same previous
        with self._lock:
            previous = self._saves.get(data_id)
            future = self._executor.submit(run, previous)
            self._saves[data_id] = _BackgroundSave(future, save)
        # Outside the lock: the callback takes it, and runs here if the save is already done
        future.add_done_callback(lambda done: self._forget(data_id, done))

    def _forget(self, data_id: str, future: Future[object]) -> None:
        """Drop a successful save from the registry; failed ones stay to be retried."""
        if future.cancelled() or future.exception() is not None:
            return
        with self._lock:
            entry = self._saves.get(data_id)
            if entry is not None and entry.future is future:
                del self._saves[data_id]

    def _drop(self, data_id: str, entry: _BackgroundSave) -> None:
        with self._lock:
            if self._saves.get(data_id) is entry:
                del self._saves[data_id]

    def discard(self, data_id: str) -> None:
        """Wait for the save of data_id, if any, and forget it whatever its outcome."""
        with self._lock:
            entry = self._saves.get(data_id)
        if entry is None:
            return
        # A save still queued is dropped without waiting for it
        entry.future.cancel()
        try:
            entry.future.result()
        except Exception:
            logger.warning("Discarded failed %s save of %s", self.name, data_id, exc_info=True)
        # A retry running on another thread must not write in a folder being removed,
        # and none may start once the entry is dropped
        with entry.retry_lock:
            self._drop(data_id, entry)

    def _settle(self, data_id: str, entry: _BackgroundSave) -> Exception | None:
        """Wait for entry; on failure, retry its save once on this thread. None once saved."""
        try:
            entry.future.result()
        except Exception as error:
            with entry.retry_lock:
                with self._lock:
                    superseded = self._saves.get(data_id) is not entry
                if not entry.retried and not superseded:
                    logger.warning(
                        "%s save of %s failed, retrying",
                        self.name.capitalize(),
                        data_id,
                        exc_info=error,
                    )
                    try:
                        entry.save()
                    except Exception as retry_error:
                        logger.exception(
                            "%s file of %s could not be saved", self.name.capitalize(), data_id
                        )
                        return retry_error
                    entry.retried = True
        self._drop(data_id, entry)
        return None

    def _ensure(self, data_id: str) -> Exception | None:
        """Wait until data_id has no pending save. The error of a save that failed twice, if any."""
        while True:
            with self._lock:
                entry = self._saves.get(data_id)
            if entry is None:
                return None
            # A superseded entry is not dropped: the loop then waits for the newer save
            error = self._settle(data_id, entry)
            if error is not None:
                return error

    def wait(self, data_id: str) -> None:
        """Wait for the background save of data_id, if any, retrying a failure once."""
        error = self._ensure(data_id)
        if error is not None:
            # The failed save stays registered: a later call retries it again
            flask.abort(
                500, f"{self.name.capitalize()} file of {data_id} could not be saved: {error}"
            )

    def wait_all(self) -> None:
        """Wait for every pending save, retrying each failure once.

        Aborts once, naming every data whose file could not be saved.
        """
        with self._lock:
            pending = list(self._saves)
        errors = {data_id: self._ensure(data_id) for data_id in pending}
        failed = [f"{data_id} ({error})" for data_id, error in errors.items() if error]
        if failed:
            flask.abort(
                500, f"{self.name.capitalize()} files could not be saved: {', '.join(failed)}"
            )
