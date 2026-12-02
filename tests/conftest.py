from __future__ import annotations

# Standard library imports
import contextlib
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

# Third party imports
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.connection import init_database
from werkzeug.exceptions import HTTPException

from opengeodeweb_back import utils_functions

# Local application imports
from opengeodeweb_back.app import create_app, register_ogw_back_blueprints
from opengeodeweb_back.basemap import basemap_tiles
from tests.helpers.light_save import LightSave, block_light_saves

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from flask.ctx import AppContext
    from flask.testing import FlaskClient

TEST_ID = "1"

app = create_app(__name__)


@pytest.fixture(scope="session", autouse=True)
def configure_test_environment() -> Generator[None]:
    base_path = Path(__file__).parent.absolute()
    test_data_path = base_path / "data"

    shutil.rmtree("./data", ignore_errors=True)
    shutil.copytree(test_data_path, f"./data/{TEST_ID}/", dirs_exist_ok=True)

    app.config["TESTING"] = True
    app.config["SERVER_NAME"] = "TEST"
    app.config["PROJECT_FOLDER_PATH"] = base_path
    app.config["DATA_FOLDER_PATH"] = "./data/"
    app.config["UPLOAD_FOLDER_PATH"] = "./tests/data/"

    # The database lives in the data folder like in the app (DATA_FOLDER_PATH/project.db),
    # so it is removed with it at session end.
    db_path = (Path(app.config["DATA_FOLDER_PATH"]) / "project.db").resolve()
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"

    init_database(db_path)
    os.environ["TEST_DB_PATH"] = str(db_path)
    register_ogw_back_blueprints(app)
    yield

    connection.close_database()
    tmp_data_path = app.config.get("DATA_FOLDER_PATH")
    if tmp_data_path and Path(tmp_data_path).exists():
        shutil.rmtree(tmp_data_path, ignore_errors=True)


@pytest.fixture
def client() -> FlaskClient:
    app.config["REQUEST_COUNTER"] = 0
    app.config["LAST_REQUEST_TIME"] = time.time()
    return app.test_client()


@pytest.fixture
def app_context() -> Generator[AppContext]:
    with app.app_context() as ctx:
        yield ctx


@pytest.fixture
def closed_database() -> Generator[Callable[[], None]]:
    # import_project closes the database while it replaces the project files.
    # Yields a function reopening it; it is reopened at teardown anyway, even if the test fails
    db_path = Path(os.environ["TEST_DB_PATH"])
    connection.close_database()
    yield lambda: init_database(db_path)
    init_database(db_path)


@pytest.fixture
def test_id() -> str:
    return TEST_ID


@pytest.fixture(autouse=True)
def fresh_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    # A source paused by one test must not leave the next one without tiles
    monkeypatch.setattr(basemap_tiles, "BREAKER", basemap_tiles.CircuitBreaker())


@pytest.fixture
def light_save(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> Generator[LightSave]:
    state = LightSave()
    block_light_saves(monkeypatch, state)
    try:
        yield state
    finally:
        state.release.set()
        # No pending nor failed light viewable save may leak into the next test
        with client.application.app_context(), contextlib.suppress(HTTPException):
            utils_functions.light_saves.wait_all()
        utils_functions.light_saves._saves.clear()  # noqa: SLF001
