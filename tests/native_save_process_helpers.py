"""Second microservice processes of the tests (see native_save_child), seen from the tests."""

from __future__ import annotations

# Standard library imports
import queue
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back import native_save

if TYPE_CHECKING:
    import multiprocessing
    import multiprocessing.connection
    import threading
    from collections.abc import Callable
    from multiprocessing.context import SpawnProcess
    from multiprocessing.synchronize import Event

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
    held = dict(native_save._owner_locks)  # noqa: SLF001
    # At exit: must not release the lock of the parent
    native_save._release_owner_locks()  # noqa: SLF001
    connection.send((native_save.owner_id(), held))
    connection.close()
