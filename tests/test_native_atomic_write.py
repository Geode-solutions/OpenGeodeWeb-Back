"""Native files are written atomically: a reader never sees a partial file."""

from __future__ import annotations

# Standard library imports
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import pytest
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import geode_functions, test_utils, utils_functions
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from tests.native_save_helpers import TIMEOUT, in_thread, join_and_forget_native_saves

if TYPE_CHECKING:
    from collections.abc import Generator

    from flask.testing import FlaskClient

GEODE_OBJECT_TYPE = "TriangulatedSurface3D"
FILENAME = "test.og_tsf3d"
NATIVE_FILE = "native.og_tsf3d"
ASSIGN_ROUTE = "/opengeodeweb_back/crs/assign_geographic"
LAMBERT = {"authority": "EPSG", "code": "2154", "name": "RGF93 v1 / Lambert-93"}
PARTIAL_BYTES = b"partial native file"
StrPath = str | os.PathLike[str]


@dataclass
class ImportedData:
    """An imported data whose native file is saved."""

    id: str
    native_path: Path
    content: bytes = field(init=False)

    def __post_init__(self) -> None:
        self.content = self.native_path.read_bytes()

    def temporary_files(self) -> list[Path]:
        return sorted(self.native_path.parent.glob(".native-*"))


@dataclass
class MidWriteSave:
    """Native saves write partial bytes to their file, then block until released."""

    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    # Raised instead of completing the save, if set
    error: Exception | None = None
    filenames: list[str] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)


@pytest.fixture
def imported(client: FlaskClient) -> Generator[ImportedData]:
    items = test_utils.check_save_viewable_file(client, GEODE_OBJECT_TYPE, FILENAME)
    data_id = items[0]["id"]
    with client.application.app_context():
        utils_functions.wait_native_saved(data_id)
        native_path = Path(geode_functions.data_file_path(data_id, NATIVE_FILE))
    yield ImportedData(data_id, native_path)
    join_and_forget_native_saves(client, [])


@pytest.fixture
def mid_write(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> Generator[MidWriteSave]:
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
        join_and_forget_native_saves(client, state.threads)


def _renamed_surface(name: str) -> GeodeTriangulatedSurface3D:
    surface = GeodeTriangulatedSurface3D.load_one(str(Path(__file__).parent / "data" / FILENAME))
    surface.builder().set_name(name)
    return surface


def _loaded_name(native_path: Path) -> str | None:
    return GeodeTriangulatedSurface3D.load_one(str(native_path)).identifier.name()


def test_resave_keeps_previous_file_until_written(
    client: FlaskClient, imported: ImportedData, mid_write: MidWriteSave
) -> None:
    """While a re-save is mid-write, the native file is the previous complete one."""
    utils_functions._save_native_in_background(  # noqa: SLF001
        _renamed_surface("renamed"), imported.id, str(imported.native_path)
    )
    assert mid_write.entered.wait(TIMEOUT)
    assert imported.native_path.read_bytes() == imported.content
    assert _loaded_name(imported.native_path) != "renamed"
    mid_write.release.set()
    with client.application.app_context():
        utils_functions.wait_native_saved(imported.id)
    assert imported.native_path.read_bytes() != imported.content
    assert _loaded_name(imported.native_path) == "renamed"
    assert imported.temporary_files() == []


def test_failed_resave_keeps_previous_file(
    client: FlaskClient, imported: ImportedData, mid_write: MidWriteSave
) -> None:
    """A background save failing mid-write, then its retry, leave the previous file intact."""
    mid_write.error = RuntimeError("disk exploded")
    mid_write.release.set()
    utils_functions._save_native_in_background(  # noqa: SLF001
        _renamed_surface("renamed"), imported.id, str(imported.native_path)
    )
    with client.application.app_context(), pytest.raises(HTTPException) as error:
        utils_functions.wait_native_saved(imported.id)
    assert error.value.code == 500
    assert "disk exploded" in str(error.value.description)
    # The background save and its retry both failed
    assert len(mid_write.filenames) == 2
    assert imported.native_path.read_bytes() == imported.content
    assert imported.temporary_files() == []


def test_write_native_failure_removes_temporary_file(
    imported: ImportedData, mid_write: MidWriteSave
) -> None:
    mid_write.error = RuntimeError("disk exploded")
    mid_write.release.set()
    with pytest.raises(RuntimeError, match="disk exploded"):
        utils_functions.write_native(_renamed_surface("renamed"), str(imported.native_path))
    temporary = Path(mid_write.filenames[0])
    assert temporary.parent == imported.native_path.parent
    assert temporary.name.startswith(".native-")
    assert temporary.suffix == ".og_tsf3d"
    assert imported.native_path.read_bytes() == imported.content
    assert imported.temporary_files() == []


def test_write_native_cleanup_failure_keeps_save_error(
    imported: ImportedData, mid_write: MidWriteSave, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A temporary file that cannot be removed does not hide the error of the save."""
    mid_write.error = RuntimeError("disk exploded")
    mid_write.release.set()

    def refusing_unlink(_path: Path, *, missing_ok: bool = False) -> None:  # noqa: ARG001
        msg = "temporary file in use"
        raise PermissionError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refusing_unlink)
        with pytest.raises(RuntimeError, match="disk exploded"):
            utils_functions.write_native(_renamed_surface("renamed"), str(imported.native_path))
    assert imported.native_path.read_bytes() == imported.content
    Path(mid_write.filenames[0]).unlink()


def test_write_native_returns_native_path(imported: ImportedData) -> None:
    saved = utils_functions.write_native(_renamed_surface("renamed"), str(imported.native_path))
    assert saved == [str(imported.native_path)]
    assert _loaded_name(imported.native_path) == "renamed"
    assert imported.temporary_files() == []


def test_write_native_retries_refused_replace(
    imported: ImportedData, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to replace a file a reader has open: the replace is retried."""
    original_replace = os.replace
    refusals = 2

    def refusing_replace(source: StrPath, destination: StrPath) -> None:
        nonlocal refusals
        if refusals > 0:
            refusals -= 1
            msg = "file in use"
            raise PermissionError(msg)
        original_replace(source, destination)

    monkeypatch.setattr(os, "replace", refusing_replace)
    saved = utils_functions.write_native(_renamed_surface("renamed"), str(imported.native_path))
    assert refusals == 0
    assert saved == [str(imported.native_path)]
    assert _loaded_name(imported.native_path) == "renamed"
    assert imported.temporary_files() == []


def test_write_native_gives_up_refused_replace(
    imported: ImportedData, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replace refused until the timeout fails, leaving the previous file intact."""
    attempts = 0

    def refusing_replace(_source: StrPath, _destination: StrPath) -> None:
        nonlocal attempts
        attempts += 1
        msg = "file in use"
        raise PermissionError(msg)

    monkeypatch.setattr(utils_functions, "NATIVE_REPLACE_TIMEOUT", 0.2)
    monkeypatch.setattr(os, "replace", refusing_replace)
    start = time.monotonic()
    with pytest.raises(PermissionError, match="file in use"):
        utils_functions.write_native(_renamed_surface("renamed"), str(imported.native_path))
    assert time.monotonic() - start >= 0.2
    assert attempts > 1
    assert imported.native_path.read_bytes() == imported.content
    assert imported.temporary_files() == []


def test_crs_assignment_writes_atomically(
    client: FlaskClient, imported: ImportedData, mid_write: MidWriteSave
) -> None:
    """The CRS assignment re-saves the native file without exposing a partial one."""
    assign = in_thread(
        mid_write.threads,
        lambda: client.post(ASSIGN_ROUTE, json={"id": imported.id, **LAMBERT}),
    )
    assert mid_write.entered.wait(TIMEOUT)
    assert imported.native_path.read_bytes() == imported.content
    mid_write.release.set()
    response = assign.result()
    assert response.status_code == 200, response.get_json()
    assert imported.temporary_files() == []
    surface = GeodeTriangulatedSurface3D.load_one(str(imported.native_path))
    assert surface.crs_manager().active_coordinate_reference_system_name() == "EPSG:2154"
