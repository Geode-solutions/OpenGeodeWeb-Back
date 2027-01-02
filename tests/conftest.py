from __future__ import annotations

# Standard library imports
import dataclasses
import multiprocessing
import os
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

# Third party imports
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.background_task import BackgroundTask
from opengeodeweb_microservice.database.connection import init_database
from sqlalchemy.exc import OperationalError

# Local application imports
from opengeodeweb_back import background_save, geode_functions, test_utils
from opengeodeweb_back.app import create_app, register_ogw_back_blueprints
from opengeodeweb_back.basemap import (
    basemap_tiles,
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from tests import native_save_child
from tests.basemap_helpers import ANY_TILE, TILES_FOLDER, serve
from tests.helpers.light_save import LightSave, block_light_saves
from tests.native_save_helpers import (
    FILENAME,
    GEODE_OBJECT_TYPE,
    NATIVE_FILE,
    PARTIAL_BYTES,
    TIMEOUT,
    ImportedData,
    MidWriteSave,
    NativeSave,
    RecordedTasks,
    join_and_forget_saves,
    owner_running,
    skip_light_viewable_saves,
)
from tests.native_save_process_helpers import CHILD_TIMEOUT, Processes, SecondProcess
from tests.routes_helpers import (
    DATA_FOLDER,
    PHYSICAL_PROPERTIES_FILE,
    write_physical_properties_brep,
)
from tests.topography_helpers import FakeServers, downloading, reading, second_provider

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from multiprocessing.synchronize import Event

    from flask.ctx import AppContext
    from flask.testing import FlaskClient
    from opengeodeweb_microservice.database.background_task import BackgroundTaskKind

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


@pytest.fixture(autouse=True)
def empty_basemap_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """What a test downloads is neither found by the next one nor left on the computer."""
    folder = tmp_path / "basemap_cache"
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(folder))
    return folder


@pytest.fixture
def light_save(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> Generator[LightSave]:
    state = LightSave()
    block_light_saves(monkeypatch, state)
    try:
        yield state
    finally:
        state.release.set()
        # No pending nor failed light viewable save may leak into the next test
        with client.application.app_context():
            join_and_forget_saves([])


@pytest.fixture
def native_save(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> Generator[NativeSave]:
    skip_light_viewable_saves(monkeypatch)
    state = NativeSave()
    original_save = GeodeTriangulatedSurface3D.save

    def blocked_save(self: GeodeTriangulatedSurface3D, filename: str) -> list[str]:
        with state.condition:
            index = state.entered
            state.entered += 1
            state.condition.notify_all()
            if not state.condition.wait_for(
                lambda: state.released or index < state.allowed, TIMEOUT
            ):
                msg = "native save never released"
                raise TimeoutError(msg)
            failing = state.error is not None and state.failures != 0
            if failing and state.failures is not None:
                state.failures -= 1
            state.active += 1
            state.max_active = max(state.max_active, state.active)
        try:
            time.sleep(state.hold)
            if failing and state.error is not None:
                raise state.error
            return original_save(self, filename)
        finally:
            with state.condition:
                state.active -= 1

    monkeypatch.setattr(GeodeTriangulatedSurface3D, "save", blocked_save)
    test_utils.check_upload_file(client, FILENAME)
    try:
        yield state
    finally:
        state.release_all()
        join_and_forget_saves(state.threads)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> RecordedTasks:
    calls = RecordedTasks()
    original_finish = BackgroundTask.record_finished
    original_fail = BackgroundTask.record_failed

    def finish(task_id: str) -> None:
        try:
            original_finish(task_id)
        except OperationalError as error:
            if "database is locked" in str(error):
                with calls.condition:
                    calls.locked.append(task_id)
                    calls.condition.notify_all()
            raise
        with calls.condition:
            calls.finished.append(task_id)
            calls.condition.notify_all()

    def fail(task_id: str, error: str) -> None:
        original_fail(task_id, error)
        with calls.condition:
            calls.failed.append(task_id)
            calls.condition.notify_all()

    monkeypatch.setattr(BackgroundTask, "record_finished", staticmethod(finish))
    monkeypatch.setattr(BackgroundTask, "record_failed", staticmethod(fail))
    return calls


@pytest.fixture
def held_recorder(monkeypatch: pytest.MonkeyPatch) -> Generator[threading.Event]:
    """Outcomes of saves are recorded only once the yielded event is set."""
    release = threading.Event()
    original = background_save._record_save_outcome  # noqa: SLF001

    def held(
        key: tuple[BackgroundTaskKind, str], held_entry: background_save._BackgroundSave
    ) -> None:
        release.wait(TIMEOUT)
        original(key, held_entry)

    monkeypatch.setattr(background_save, "_record_save_outcome", held)
    try:
        yield release
    finally:
        release.set()


@pytest.fixture
def project_folder(client: FlaskClient, tmp_path: Path) -> Generator[Path]:
    """Data folder of the projects imported by the test; the test database is reopened after."""
    app = client.application
    original = app.config["DATA_FOLDER_PATH"]
    close_database = connection.close_database
    folder = tmp_path / "project_data"
    app.config["DATA_FOLDER_PATH"] = str(folder)
    try:
        yield folder
    finally:
        app.config["DATA_FOLDER_PATH"] = original
        close_database()
        connection.init_database(Path(os.environ["TEST_DB_PATH"]))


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


@pytest.fixture
def no_tasks() -> Generator[list[threading.Thread]]:
    """No task nor save of earlier tests; the tasks committed by the test are removed after it."""
    threads: list[threading.Thread] = []
    join_and_forget_saves([])
    try:
        yield threads
    finally:
        join_and_forget_saves(threads)


@pytest.fixture
def imported(client: FlaskClient) -> Generator[ImportedData]:
    items = test_utils.check_save_viewable_file(client, GEODE_OBJECT_TYPE, FILENAME)
    data_id = items[0]["id"]
    with client.application.app_context():
        background_save.wait_saved("save_native", data_id)
        native_path = Path(geode_functions.data_file_path(data_id, NATIVE_FILE))
    yield ImportedData(data_id, native_path)
    join_and_forget_saves([])


@pytest.fixture
def mid_write(monkeypatch: pytest.MonkeyPatch) -> Generator[MidWriteSave]:
    state = MidWriteSave()
    original_save = GeodeTriangulatedSurface3D.save

    def partial_save(self: GeodeTriangulatedSurface3D, filename: str) -> list[str]:
        state.filenames.append(filename)
        Path(filename).write_bytes(PARTIAL_BYTES)
        state.entered.set()
        if not state.release.wait(TIMEOUT):
            msg = "native save never released"
            raise TimeoutError(msg)
        if state.error is not None:
            raise state.error
        return original_save(self, filename)

    monkeypatch.setattr(GeodeTriangulatedSurface3D, "save", partial_save)
    try:
        yield state
    finally:
        state.release.set()
        join_and_forget_saves(state.threads)


@pytest.fixture
def local_tiles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    serve(monkeypatch, tmp_path, TILES_FOLDER.as_uri() + "/{z}/{x}/{y}.png")
    return tmp_path


@pytest.fixture
def any_tile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Same tile whatever z, x, y: routes get every tile at any zoom
    serve(monkeypatch, tmp_path, ANY_TILE.as_uri())


@pytest.fixture
def point_data() -> test_utils.JsonData:
    return {"name": "test_point", "points": [{"x": 1.0, "y": 2.0, "z": 3.0}]}


@pytest.fixture
def curve_data() -> test_utils.JsonData:
    return {
        "name": "test_curve",
        "points": [{"x": 0.0, "y": 0.0, "z": 0.0}, {"x": 1.0, "y": 1.0, "z": 1.0}],
        "edges": [[0, 1]],
    }


@pytest.fixture
def surface_data() -> test_utils.JsonData:
    return {
        "name": "test_surface",
        "points": [
            {"x": 0.0, "y": 0.0, "z": 0.0},
            {"x": 1.0, "y": 0.0, "z": 0.0},
            {"x": 1.0, "y": 1.0, "z": 0.0},
            {"x": 0.0, "y": 1.0, "z": 0.0},
        ],
        "polygons": [[0, 1, 2, 3]],
    }


@pytest.fixture
def horizon_stack_data() -> test_utils.JsonData:
    return {
        "name": "test_horizon_stack",
        "horizons": ["Top", "Middle", "Bottom"],
        "unit_names": ["Above", "Upper", "Lower", "Below"],
    }


@pytest.fixture
def physical_properties_brep() -> Generator[str]:
    path = DATA_FOLDER / PHYSICAL_PROPERTIES_FILE
    write_physical_properties_brep(path)
    yield PHYSICAL_PROPERTIES_FILE
    path.unlink(missing_ok=True)


@pytest.fixture
def every_height_provider_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole table of the heights, whatever the licences allow."""
    nationals = tuple(
        dataclasses.replace(provider, status="verified", exportable=True)
        for provider in topography_providers.NATIONAL_PROVIDERS
    )
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", nationals)

    def unexpected(url: str, _start: int, _length: int) -> bytes:
        msg = f"A test asked {url}"
        raise AssertionError(msg)

    # Replaced by the tests reading files by parts
    monkeypatch.setattr(topography_sources, "download_range", reading(unexpected))


@pytest.fixture
def unexpected_errors_handled() -> None:
    """For the tests where a provider fails in an unexpected way: the others raise its error."""


@pytest.fixture(autouse=True)
def unexpected_errors_raised(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An assertion of a fake server is not taken for a provider that fails."""

    def unhandled(*_args: object) -> None:
        raise  # noqa: PLE0704

    if "unexpected_errors_handled" not in request.fixturenames:
        monkeypatch.setattr(topography_sources.logger, "exception", unhandled)


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> FakeServers:
    """The second provider covers the world, and comes after all the others."""
    providers = (*topography_providers.NATIONAL_PROVIDERS, second_provider())
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", providers)
    fake = FakeServers()
    monkeypatch.setattr(topography_sources, "download", downloading(fake.get))
    return fake


@pytest.fixture
def answering(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[str], bytes]], list[str]]:
    """Makes every server answer a body, and returns the addresses asked."""

    def install(body: Callable[[str], bytes]) -> list[str]:
        asked: list[str] = []

        def get(url: str) -> bytes:
            asked.append(url)
            return body(url)

        monkeypatch.setattr(topography_sources, "download", downloading(get))
        return asked

    return install


@pytest.fixture
def england() -> topography_services.CellsProvider:
    """A provider asked around the area."""
    return next(
        provider
        for provider in topography_providers.NATIONAL_PROVIDERS
        if isinstance(provider, topography_services.CellsProvider)
        and provider.source == "ea_lidar_dtm"
    )
