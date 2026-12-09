"""The light viewable of an import is saved in background, after the route answered."""

from __future__ import annotations

# Standard library imports
import base64
import threading
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

# Local application imports
from opengeodeweb_back import geode_functions, test_utils, utils_functions
from tests.native_save_helpers import local_entry

if TYPE_CHECKING:
    from flask.testing import FlaskClient

    from tests.helpers.light_save import LightSave

LIGHT_ROUTE = "/opengeodeweb_back/light_viewable"
EXPORT_ROUTE = "/opengeodeweb_back/export_project"
RELEASE_DELAY = 0.3


def test_light_route_waits_for_the_pending_save(client: FlaskClient, light_save: LightSave) -> None:
    [item] = test_utils.check_save_viewable_file(client, "TriangulatedSurface3D", "test.og_tsf3d")
    threading.Timer(RELEASE_DELAY, light_save.release.set).start()
    response = client.post(LIGHT_ROUTE, json={"id": item["id"]})
    assert response.status_code == 200
    light_viewable = base64.b64decode(response.get_json()["binary_light_viewable"], validate=True)
    assert b'type="PolyData"' in light_viewable
    # Waited for the background save, not computed a second time
    assert light_save.entered == 1


def test_light_route_retries_a_failed_save(client: FlaskClient, light_save: LightSave) -> None:
    light_save.failures = 1
    [item] = test_utils.check_save_viewable_file(client, "TriangulatedSurface3D", "test.og_tsf3d")
    light_save.release.set()
    response = client.post(LIGHT_ROUTE, json={"id": item["id"]})
    assert response.status_code == 200
    assert light_save.entered == 2


def test_light_route_names_a_save_failing_again_on_retry(
    client: FlaskClient, light_save: LightSave
) -> None:
    # Retried once by the background job, then once more by the wait of the route
    light_save.failures = 3
    [item] = test_utils.check_save_viewable_file(client, "TriangulatedSurface3D", "test.og_tsf3d")
    light_save.release.set()
    response = client.post(LIGHT_ROUTE, json={"id": item["id"]})
    assert response.status_code == 500
    assert item["id"] in response.get_json()["description"]
    assert light_save.entered == 3


def test_removing_a_data_discards_its_pending_light_save(
    client: FlaskClient, light_save: LightSave
) -> None:
    [item] = test_utils.check_save_viewable_file(client, "TriangulatedSurface3D", "test.og_tsf3d")
    threading.Timer(RELEASE_DELAY, light_save.release.set).start()
    with client.application.app_context():
        folder = Path(geode_functions.data_file_path(item["id"]))
        utils_functions.remove_data_folder(item["id"])
    assert not folder.exists()
    assert local_entry(item["id"], "save_light_viewable") is None


def test_export_waits_for_pending_light_saves(
    client: FlaskClient, light_save: LightSave, tmp_path: Path
) -> None:
    [item] = test_utils.check_save_viewable_file(client, "TriangulatedSurface3D", "test.og_tsf3d")
    threading.Timer(RELEASE_DELAY, light_save.release.set).start()
    started = time.monotonic()
    filename = "light_save.vease"
    response = client.post(EXPORT_ROUTE, json={"snapshot": {}, "filename": filename})
    assert response.status_code == 200
    assert time.monotonic() - started >= RELEASE_DELAY
    response.direct_passthrough = False
    vease = tmp_path / filename
    vease.write_bytes(response.get_data())
    response.close()
    (Path(client.application.config["DATA_FOLDER_PATH"]) / filename).unlink(missing_ok=True)
    with zipfile.ZipFile(vease) as zip_file:
        names = zip_file.namelist()
    assert any(
        name.startswith(f"{item['id']}/") and "simplified_viewable" in name for name in names
    )
