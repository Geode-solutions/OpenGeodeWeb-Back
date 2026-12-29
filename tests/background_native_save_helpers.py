"""Helpers of the background native save tests: thread targets and recording fakes."""

from __future__ import annotations

# Standard library imports
import time
from typing import TYPE_CHECKING

# Third party imports
from opengeodeweb_microservice.database import connection

# Local application imports
from opengeodeweb_back import background_save
from tests.native_save_helpers import STILL_RUNNING_DELAY, TIMEOUT, task_rows

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Collection, Mapping

    from flask.testing import FlaskClient
    from opengeodeweb_microservice.database.background_task import BackgroundTaskKind
    from sqlalchemy.exc import OperationalError

    from opengeodeweb_back.geode_objects.geode_object import GeodeObject
    from tests.native_save_helpers import NativeSave, TaskRow


def resave_at_once(
    start: threading.Barrier,
    client: FlaskClient,
    geode_object: GeodeObject,
    data_id: str,
    native_path: str,
) -> None:
    """Re-saves data_id once every thread waiting on start is there."""
    start.wait(TIMEOUT)
    with client.application.app_context():
        background_save.save_native_in_background(geode_object, data_id, native_path)


def recording_closed_database(
    closed: list[bool],
    recording: threading.Condition,
    original_record: Callable[
        [tuple[BackgroundTaskKind, str], background_save._BackgroundSave], None
    ],
) -> Callable[[tuple[BackgroundTaskKind, str], background_save._BackgroundSave], None]:
    """Records, for each outcome recording, whether the database was closed."""

    def record(
        key: tuple[BackgroundTaskKind, str], recorded_entry: background_save._BackgroundSave
    ) -> None:
        with recording:
            closed.append(connection._state.engine is None)  # noqa: SLF001
            recording.notify_all()
        original_record(key, recorded_entry)

    return record


def closing_then_ending_save(
    original_close: Callable[[], None],
    native_save: NativeSave,
    entry: background_save._BackgroundSave,
) -> Callable[[], None]:
    """Closes the database, then lets the save of entry end while it is closed."""

    def close_then_end_save() -> None:
        original_close()
        native_save.release_all()
        assert entry.future.exception(TIMEOUT) is None
        # Time for the outcome to be recorded, if it were not held
        time.sleep(STILL_RUNNING_DELAY)

    return close_then_end_save


def recording_exit(
    exits: list[tuple[int, list[TaskRow]]], exited: threading.Event, data_id: str
) -> Callable[[int], None]:
    """Records the exit code and the task rows of data_id at exit, instead of exiting."""

    def fake_exit(code: int) -> None:
        exits.append((code, task_rows(data_id)))
        exited.set()

    return fake_exit


def finishing_after_one_refusal(
    attempts: list[str], refusal: OperationalError, original_finish: Callable[[str], None]
) -> Callable[[str], None]:
    """Records each attempt: the first one is refused, the next ones finish the task."""

    def finish(task_id: str) -> None:
        attempts.append(task_id)
        if len(attempts) == 1:
            raise refusal
        original_finish(task_id)

    return finish


def always_failing_finish(attempts: list[str], failure: OperationalError) -> Callable[[str], None]:
    """Records each attempt, and fails it."""

    def finish(task_id: str) -> None:
        attempts.append(task_id)
        raise failure

    return finish


def signaling_wait(
    waiting: threading.Event,
    original_wait: Callable[[BackgroundTaskKind, Collection[str], Mapping[str, str]], None],
) -> Callable[[BackgroundTaskKind, Collection[str], Mapping[str, str]], None]:
    """Sets waiting when a wait for the saves starts."""

    def wait(kind: BackgroundTaskKind, data_ids: Collection[str], tasks: Mapping[str, str]) -> None:
        waiting.set()
        original_wait(kind, data_ids, tasks)

    return wait
