"""Helpers shared by the tests of the background native saves."""

from __future__ import annotations

# Standard library imports
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask
from sqlalchemy import delete, select

# Local application imports
from opengeodeweb_back import utils_functions

if TYPE_CHECKING:
    from collections.abc import Callable

    from opengeodeweb_microservice.database.background_task import BackgroundTaskState

ROUTE_TIMEOUT = 10.0
# Larger than ROUTE_TIMEOUT: a blocked route fails the test before the save gives up
TIMEOUT = 25.0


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


def join_and_forget_native_saves(threads: list[threading.Thread]) -> None:
    """Fixture teardown: no thread, pending nor failed native save leaks into the next test."""
    for thread in threads:
        thread.join(TIMEOUT)
    # The saves of this process only: tasks left pending on purpose would be waited for
    with utils_functions._native_saves_lock:  # noqa: SLF001
        local = list(utils_functions._native_saves)  # noqa: SLF001
    for data_id in local:
        utils_functions._native_save_error(data_id)  # noqa: SLF001
    # A save started on this thread and never committed would hold the database write lock
    _close_thread_session()
    # Outcomes still queued would be recorded during the next test (bounded wait)
    utils_functions.drain_native_save_records()
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask))
    utils_functions._native_saves.clear()  # noqa: SLF001
    utils_functions._native_save_tasks.clear()  # noqa: SLF001


TaskRow = tuple[str, str, str | None]


def task_rows(data_id: str) -> list[TaskRow]:
    """(id, state, error) of the tasks of data_id, read on a connection of its own."""
    with connection.new_session() as session:
        query = select(BackgroundTask).where(BackgroundTask.data_id == data_id)
        return [(task.id, task.state, task.error) for task in session.scalars(query)]


def commit_task(data_id: str, state: BackgroundTaskState, error: str | None = None) -> str:
    """Commit a save_native task of data_id, like another process does; its id."""
    with connection.new_session() as session, session.begin():
        task = BackgroundTask(
            data_id=data_id, kind="save_native", state=state, error=error, updated_at=time.time()
        )
        session.add(task)
        session.flush()
        return task.id
