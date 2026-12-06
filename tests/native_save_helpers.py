"""Helpers shared by the tests of the background native saves."""

from __future__ import annotations

# Standard library imports
import contextlib
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

# Third party imports
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask
from sqlalchemy import delete
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import utils_functions

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask.testing import FlaskClient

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


def join_and_forget_native_saves(client: FlaskClient, threads: list[threading.Thread]) -> None:
    """Fixture teardown: no thread, pending nor failed native save leaks into the next test."""
    for thread in threads:
        thread.join(TIMEOUT)
    with client.application.app_context(), contextlib.suppress(HTTPException):
        utils_functions.wait_all_native_saved()
    # A save started on this thread and never committed would hold the database write lock
    _close_thread_session()
    with connection.new_session() as session, session.begin():
        session.execute(delete(BackgroundTask))
    utils_functions._native_saves.clear()  # noqa: SLF001
