"""Second microservice processes of the tests (see native_save_child), seen from the tests."""

from __future__ import annotations

# Standard library imports
import errno
import queue
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import connection
from sqlalchemy.exc import OperationalError

# Local application imports
from opengeodeweb_back import background_save, utils_functions

if TYPE_CHECKING:
    import multiprocessing
    import multiprocessing.connection
    import threading
    from collections.abc import Callable, Collection
    from multiprocessing.context import SpawnProcess
    from multiprocessing.synchronize import Event

    from flask.testing import FlaskClient
    from opengeodeweb_microservice.database.background_task import (
        BackgroundTask,
        BackgroundTaskKind,
    )

    from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
        GeodeTriangulatedSurface3D,
    )

# Spawning the second process imports OpenGeode before its import route answers
CHILD_TIMEOUT = 60.0


@dataclass
class SecondProcess:
    """Another microservice importing a file, its native save blocked until release is set."""

    process: SpawnProcess
    release: Event
    messages: multiprocessing.Queue[tuple[int, Any]]

    def message(self) -> Any:  # noqa: ANN401
        try:
            status, body = self.messages.get(timeout=CHILD_TIMEOUT)
        except queue.Empty:
            pytest.fail(f"no answer from the second process (exit code {self.process.exitcode})")
        assert status == 200, body
        return body

    def imported_id(self) -> str:
        data_id: str = self.message()["data"][0]["id"]
        return data_id


@dataclass
class Processes:
    start: Callable[..., SecondProcess]
    resave: Callable[[str], SecondProcess]
    threads: list[threading.Thread] = field(default_factory=list)


def forked_child(connection: multiprocessing.connection.Connection) -> None:
    held = dict(background_save._owner_locks)  # noqa: SLF001
    # At exit: must not release the lock of the parent
    background_save._release_owner_locks()  # noqa: SLF001
    connection.send((background_save.owner_id(), held))
    connection.close()


def remove_data(client: FlaskClient, data_id: str) -> None:
    with client.application.app_context():
        utils_functions.remove_data_folder(data_id)
        connection.get_session().commit()


def wait_all_saved(client: FlaskClient) -> None:
    with client.application.app_context():
        background_save.wait_all_saved("save_native")


def wait_saved(client: FlaskClient, data_id: str) -> None:
    with client.application.app_context():
        background_save.wait_saved("save_native", data_id)


def refusing_lock(_fd: int) -> bool:
    raise OSError(errno.ENOLCK, "No locks available")


def failing_surface_save(_self: GeodeTriangulatedSurface3D, _filename: str) -> list[str]:
    msg = "disk still exploded"
    raise RuntimeError(msg)


def counting_refused_reads(
    refused: list[str],
    read_tasks: Callable[[BackgroundTaskKind, Collection[str] | None], list[BackgroundTask]],
) -> Callable[[BackgroundTaskKind, Collection[str] | None], list[BackgroundTask]]:
    """Reads the tasks, recording the error of each refused read."""

    def counted_read(
        kind: BackgroundTaskKind, data_ids: Collection[str] | None
    ) -> list[BackgroundTask]:
        try:
            return read_tasks(kind, data_ids)
        except OperationalError as error:
            refused.append(str(error))
            raise

    return counted_read
