"""Native files are written atomically: a reader never sees a partial file."""

from __future__ import annotations

# Standard library imports
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import pytest
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import native_save
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from tests.native_save_helpers import (
    ASSIGN_ROUTE,
    LAMBERT,
    TIMEOUT,
    ImportedData,
    MidWriteSave,
    in_thread,
    loaded_name,
    surface_of_file,
)

if TYPE_CHECKING:
    from flask.testing import FlaskClient

StrPath = str | os.PathLike[str]


def test_resave_keeps_previous_file_until_written(
    client: FlaskClient, imported: ImportedData, mid_write: MidWriteSave
) -> None:
    """While a re-save is mid-write, the native file is the previous complete one."""
    with client.application.app_context():
        native_save.save_native_in_background(
            surface_of_file("renamed"), imported.id, str(imported.native_path)
        )
    assert mid_write.entered.wait(TIMEOUT)
    assert imported.native_path.read_bytes() == imported.content
    assert loaded_name(imported.native_path) != "renamed"
    mid_write.release.set()
    with client.application.app_context():
        native_save.wait_native_saved(imported.id)
    assert imported.native_path.read_bytes() != imported.content
    assert loaded_name(imported.native_path) == "renamed"
    assert imported.temporary_files() == []


def test_failed_resave_keeps_previous_file(
    client: FlaskClient, imported: ImportedData, mid_write: MidWriteSave
) -> None:
    """A background save failing mid-write, then its retry, leave the previous file intact."""
    mid_write.error = RuntimeError("disk exploded")
    mid_write.release.set()
    with client.application.app_context():
        native_save.save_native_in_background(
            surface_of_file("renamed"), imported.id, str(imported.native_path)
        )
    with client.application.app_context(), pytest.raises(HTTPException) as error:
        native_save.wait_native_saved(imported.id)
    assert error.value.code == 500
    assert "disk exploded" in str(error.value.description)
    # The background save, its retry and the retry of the wait all failed
    assert len(mid_write.filenames) == 3
    assert imported.native_path.read_bytes() == imported.content
    assert imported.temporary_files() == []


def test_write_native_failure_removes_temporary_file(
    imported: ImportedData, mid_write: MidWriteSave
) -> None:
    mid_write.error = RuntimeError("disk exploded")
    mid_write.release.set()
    with pytest.raises(RuntimeError, match="disk exploded"):
        native_save.write_native(surface_of_file("renamed"), str(imported.native_path))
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
            native_save.write_native(surface_of_file("renamed"), str(imported.native_path))
    assert imported.native_path.read_bytes() == imported.content
    Path(mid_write.filenames[0]).unlink()


def test_write_native_returns_native_path(imported: ImportedData) -> None:
    saved = native_save.write_native(surface_of_file("renamed"), str(imported.native_path))
    assert saved == [str(imported.native_path)]
    assert loaded_name(imported.native_path) == "renamed"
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
    saved = native_save.write_native(surface_of_file("renamed"), str(imported.native_path))
    assert refusals == 0
    assert saved == [str(imported.native_path)]
    assert loaded_name(imported.native_path) == "renamed"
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

    monkeypatch.setattr(native_save, "NATIVE_REPLACE_TIMEOUT", 0.2)
    monkeypatch.setattr(os, "replace", refusing_replace)
    start = time.monotonic()
    with pytest.raises(PermissionError, match="file in use"):
        native_save.write_native(surface_of_file("renamed"), str(imported.native_path))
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
