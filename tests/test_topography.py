from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import json
import sqlite3
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import opengeode_geosciences as og_geosciences
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.database.data import Data

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.basemap import (
    basemap_mesh,
    basemap_tiles,
    topography_mesh,
    topography_sources,
)
from opengeodeweb_back.basemap.topography_mesh import HeightsChangedError, build_topography
from opengeodeweb_back.basemap.topography_sources import (
    HeightGrid,
    NoTopographyError,
    TopographyFailedError,
)
from opengeodeweb_back.crs.crs_functions import (
    WEB_MERCATOR,
    convert_xy_corners,
    geographic_coordinate_systems,
)
from opengeodeweb_back.routes.basemap import blueprint_basemap
from tests.basemap_helpers import LAMBERT_JSON
from tests.native_save_helpers import IMPORT_ROUTE, export, join_and_forget_saves

if TYPE_CHECKING:
    from collections.abc import Collection

    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

ROUTE = "/opengeodeweb_back/basemap/topography"
ADD_ROUTE = "/opengeodeweb_back/basemap/topography_add"
DELETE_ROUTE = "/opengeodeweb_back/basemap/delete"
LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")
# Around Chamonix, in Lambert-93 then in Web Mercator
CHAMONIX = (995_000.0, 6_538_000.0, 1_005_000.0, 6_543_000.0)
CHAMONIX_3857 = (760_000.0, 5_765_000.0, 764_000.0, 5_768_000.0)
SOURCES = ["ign_rge_alti", "ingv_tinitaly"]
CREDIT = "© IGN"
REFERENCE = "French national levelling"
LICENCE = "Licence Ouverte 2.0, https://example.test/licence"


def height_grid(heights: list[list[float]]) -> HeightGrid:
    return HeightGrid(
        bounds_3857=CHAMONIX_3857,
        heights=np.array(heights),
        source="ign_rge_alti",
        name="IGN RGE ALTI",
        attribution=CREDIT,
        licence=LICENCE,
        height_reference=REFERENCE,
        spacing=695.5,
        finest_spacing=1.0,
    )


SLOPE = [[1000.0, 1010.0, 1020.0, 1030.0], [800.0, 810.0, 820.0, 830.0], [-6.5, 7.25, 8.0, 9.0]]


def test_surface_follows_the_heights() -> None:
    surface = build_topography(height_grid(SLOPE), LAMBERT).triangulated_surface

    assert surface.name() == "Topography (IGN RGE ALTI)"
    manager = surface.main_coordinate_reference_system_manager()
    assert manager.active_coordinate_reference_system_name() == "EPSG:2154"
    assert surface.nb_vertices() == 12
    assert surface.nb_polygons() == 12
    points = surface.points_array()
    assert sorted(points[:, 2]) == sorted(height for row in SLOPE for height in row)
    # The vertices are at the centres of the cells of 1 km: the first row is the north one
    x_min, y_min, x_max, y_max = CHAMONIX_3857
    centres = (x_min + 500, y_min + 500, x_max - 500, y_max - 500)
    corners = convert_xy_corners(centres, WEB_MERCATOR, LAMBERT)
    for corner, height in zip(corners, (-6.5, 9.0, 1000.0, 1030.0), strict=True):
        (point,) = points[points[:, 2] == height]
        assert tuple(point[:2]) == pytest.approx(corner)


def test_surface_looks_up_and_its_triangles_are_connected() -> None:
    surface = build_topography(height_grid(SLOPE), LAMBERT).triangulated_surface
    polygons = range(surface.nb_polygons())
    normals = [surface.polygon_normal(polygon) for polygon in polygons]
    assert all(normal is not None and normal.value(2) > 0 for normal in normals)
    # 36 triangle sides, of which 10 are on the border of the 3 x 2 squares
    borders = sum(len(surface.polygon_edges_on_border(polygon)) for polygon in polygons)
    assert borders == 10


# The axes of EPSG:5513 run south and west, the ones of EPSG:5514 east and north
@pytest.mark.parametrize("code", ["5513", "5514"])
def test_surface_looks_up_whatever_the_axes(code: str) -> None:
    krovak = geographic_coordinate_systems(True)[f"EPSG:{code}"]  # noqa: FBT003
    prague = (1_601_000.0, 6_462_000.0, 1_605_000.0, 6_465_000.0)
    grid = dataclasses.replace(height_grid(SLOPE), bounds_3857=prague)
    surface = build_topography(grid, krovak).triangulated_surface
    normals = [surface.polygon_normal(polygon) for polygon in range(surface.nb_polygons())]
    assert len(normals) == 12
    assert all(normal is not None and normal.value(2) > 0 for normal in normals)


def test_a_conversion_changing_the_heights_is_refused() -> None:
    geocentric = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4978", "WGS 84")
    with pytest.raises(HeightsChangedError):
        build_topography(height_grid(SLOPE), geocentric)


def test_surface_in_web_mercator() -> None:
    surface = build_topography(height_grid(SLOPE), WEB_MERCATOR).triangulated_surface
    manager = surface.main_coordinate_reference_system_manager()
    assert manager.active_coordinate_reference_system_name() == "EPSG:3857"
    assert surface.bounding_box().min().value(0) == CHAMONIX_3857[0] + 500


def test_surface_outside_the_project_crs() -> None:
    utm = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "32631", "WGS 84 / UTM zone 31N")
    half = basemap_tiles.HALF_WORLD
    world = HeightGrid((-half, -half, half, half), np.zeros((32, 32)), "", "", "", "", "", 1.0, 1.0)
    with pytest.raises(basemap_mesh.OutsideProjectionError):
        build_topography(world, utm)


def test_missing_heights_leave_a_hole_without_isolated_vertex() -> None:
    heights = [[10.0 * row + column for column in range(4)] for row in range(4)]
    heights[1][1] = np.nan
    surface = build_topography(height_grid(heights), LAMBERT).triangulated_surface

    # The four squares around the missing height are left out, and the three vertices on the
    # border that no other square uses
    assert surface.nb_polygons() == 2 * 5
    assert sorted(surface.points_array()[:, 2]) == [2, 3, 12, 13, 20, 21, 22, 23, 30, 31, 32, 33]
    used = {vertex for triangle in surface.triangles_array().tolist() for vertex in triangle}
    assert used == set(range(12))


def test_heights_too_sparse_for_a_triangle() -> None:
    with pytest.raises(NoTopographyError):
        build_topography(height_grid([[1.0, np.nan], [np.nan, 2.0]]), LAMBERT)


@dataclass
class FakeHeights:
    """What fetch_heights answers, or raises, and what it was asked."""

    answer: HeightGrid | Exception = field(default_factory=lambda: height_grid(SLOPE))
    asked: list[tuple[tuple[float, float, float, float], int]] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    def fetch(
        self,
        bounds_3857: tuple[float, float, float, float],
        max_side: int,
        sources: Collection[str],
    ) -> HeightGrid:
        self.asked.append((bounds_3857, max_side))
        self.sources = list(sources)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def heights(monkeypatch: pytest.MonkeyPatch) -> FakeHeights:
    fake = FakeHeights()
    monkeypatch.setattr(topography_sources, "fetch_heights", fake.fetch)
    return fake


def ask(
    client: FlaskClient,
    area: tuple[float, float, float, float] = CHAMONIX,
    **params: object,
) -> TestResponse:
    bounds = dict(zip(("x_min", "y_min", "x_max", "y_max"), area, strict=True))
    about = {"bounds": bounds, "crs": LAMBERT_JSON, "sources": SOURCES}
    return client.post(ROUTE, json=about | params)


def data_ids() -> set[str]:
    with get_session() as session:
        return {data_id for (data_id,) in session.query(Data.id)}


def exported_ids(vease_path: Path, tmp_path: Path) -> set[str]:
    """The data of an exported project: the ones with a row, which are the ones with a folder."""
    with zipfile.ZipFile(vease_path) as vease:
        folders = {name.split("/")[0] for name in vease.namelist() if "/" in name}
        database = vease.extract("project.db", tmp_path / "exported")
    with contextlib.closing(sqlite3.connect(database)) as project:
        rows = {data_id for (data_id,) in project.execute("SELECT id FROM datas")}
    assert folders <= rows
    return rows


def test_topography_route(client: FlaskClient, heights: FakeHeights) -> None:
    response = ask(client)
    assert response.status_code == 200
    body = response.get_json()
    assert body["name"] == "Topography (IGN RGE ALTI)"
    assert body["geode_object_type"] == "TriangulatedSurface3D"
    assert body["viewer_object_type"] == "mesh"
    assert body["is_viewable"] is True
    assert body["nb_vertices"] == 12
    assert body["crs"] == LAMBERT_JSON
    about = {
        "source": "ign_rge_alti",
        "attribution": CREDIT,
        "licence": LICENCE,
        "missing": 0.0,
        "height_reference": REFERENCE,
        "spacing": 695.5,
        "finest_spacing": 1.0,
    }
    assert body.items() >= about.items()
    with client.application.app_context():
        kept = Path(geode_functions.data_file_path(body["id"], "topography.json"))
        assert json.loads(kept.read_text(encoding="utf-8")) == about | {"in_project": False}
        assert (kept.parent / body["viewable_file"]).is_file()
        assert not basemap_tiles.is_basemap(body["id"])
        assert geode_functions.load_geode_object(body["id"]).identifier.name() == body["name"]
    # The margin and 512 by default
    area = basemap_mesh.bounds_to_3857(CHAMONIX, LAMBERT)
    assert heights.asked == [(blueprint_basemap.padded(area), 512)]
    assert heights.sources == SOURCES


def test_topography_gives_the_missing_share(client: FlaskClient, heights: FakeHeights) -> None:
    # 3 of the 12 cells, leaving whole triangles
    heights.answer = height_grid([*SLOPE[:2], [np.nan, np.nan, np.nan, 9.0]])
    body = ask(client).get_json()
    assert body["missing"] == 0.25
    with client.application.app_context():
        kept = Path(geode_functions.data_file_path(body["id"], "topography.json"))
        about = json.loads(kept.read_text(encoding="utf-8"))
    assert (about["missing"], about["licence"]) == (0.25, LICENCE)


def test_topography_tells_the_sources_that_failed(
    client: FlaskClient, heights: FakeHeights
) -> None:
    assert ask(client).get_json()["failed_sources"] == []
    heights.answer = dataclasses.replace(height_grid(SLOPE), failed_sources=("ingv_tinitaly",))
    body = ask(client).get_json()
    assert body["failed_sources"] == ["ingv_tinitaly"]
    with client.application.app_context():
        kept = Path(geode_functions.data_file_path(body["id"], "topography.json"))
        assert "failed_sources" not in kept.read_text(encoding="utf-8")


@pytest.mark.parametrize("margin", [True, False])
def test_topography_gives_the_area_asked_and_not_the_one_received(
    client: FlaskClient, heights: FakeHeights, *, margin: bool
) -> None:
    whole = ask(client, margin=margin).get_json()["asked_bounds"]
    # Heights in one corner only, as at Basel when the main service was too late
    corner = np.full((4, 4), np.nan)
    corner[:2, 2:] = 300.0
    heights.answer = height_grid(corner.tolist())
    body = ask(client, margin=margin).get_json()
    assert body["missing"] == 0.75
    assert body["asked_bounds"] == whole
    x_min, y_min, x_max, y_max = CHAMONIX
    wider = margin * (x_max - x_min) / 2, margin * (y_max - y_min) / 2
    # Turned by 3 degrees between the two CRS: a little wider
    assert whole == {
        "x_min": pytest.approx(x_min - wider[0], abs=1_000),
        "y_min": pytest.approx(y_min - wider[1], abs=1_000),
        "x_max": pytest.approx(x_max + wider[0], abs=1_000),
        "y_max": pytest.approx(y_max + wider[1], abs=1_000),
    }
    with client.application.app_context():
        kept = Path(geode_functions.data_file_path(body["id"], "topography.json"))
        assert "asked_bounds" not in kept.read_text(encoding="utf-8")


def test_topography_without_margin(client: FlaskClient, heights: FakeHeights) -> None:
    assert ask(client, margin=False, max_side=128).status_code == 200
    assert heights.asked == [(basemap_mesh.bounds_to_3857(CHAMONIX, LAMBERT), 128)]


@pytest.mark.parametrize("margin", [True, False])
@pytest.mark.parametrize(
    ("width", "height"),
    [(0.0, 0.0), (0.0, 3.0), (3.0, 0.0), (1e-10, 1e-10), (1e-9, 1e-9)],
)
def test_area_without_a_size_gets_the_margin(
    client: FlaskClient, heights: FakeHeights, width: float, height: float, *, margin: bool
) -> None:
    x, y, _, _ = CHAMONIX
    assert ask(client, (x, y, x + width, y + height), margin=margin).status_code == 200
    (((x_min, y_min, x_max, y_max), _),) = heights.asked
    assert x_max - x_min >= 1_000
    assert y_max - y_min >= 1_000


def test_small_area_gets_the_margin(client: FlaskClient, heights: FakeHeights) -> None:
    x, y, _, _ = CHAMONIX
    assert ask(client, (x, y, x + 4, y + 3)).status_code == 200
    (((x_min, y_min, x_max, y_max), _),) = heights.asked
    assert x_max - x_min >= 1_000
    assert y_max - y_min >= 1_000


@pytest.mark.usefixtures("heights")
def test_online_topography_is_not_exported(client: FlaskClient, tmp_path: Path) -> None:
    data_id = ask(client).get_json()["id"]
    assert data_id not in exported_ids(export(client, tmp_path), tmp_path)
    # It is still there for the viewer
    assert data_id in data_ids()


def test_added_topography_is_exported_with_the_project(
    client: FlaskClient, heights: FakeHeights, tmp_path: Path
) -> None:
    body = ask(client).get_json()
    online = ask(client).get_json()
    response = client.post(ADD_ROUTE, json={"id": body["id"]})
    assert response.status_code == 200
    assert response.get_json() == {"id": body["id"]}
    # The same data: no other download, no copy
    assert len(heights.asked) == 2
    vease_path = export(client, tmp_path)
    ids = exported_ids(vease_path, tmp_path)
    assert body["id"] in ids
    assert online["id"] not in ids
    with zipfile.ZipFile(vease_path) as vease:
        kept = json.loads(vease.read(f"{body['id']}/topography.json"))
        assert f"{body['id']}/{body['native_file']}" in vease.namelist()
    assert kept["attribution"] == CREDIT


@pytest.mark.usefixtures("heights")
def test_added_topography_stays_in_the_project_once_imported(
    client: FlaskClient, tmp_path: Path, project_folder: Path
) -> None:
    # The saves of the tests before would be recorded in the new database, and waited for in theirs
    join_and_forget_saves([])
    # A project of its own: the import replaces everything in the data folder
    project_folder.mkdir()
    connection.close_database()
    connection.init_database(project_folder / "project.db", create_tables=True)
    data_id = ask(client).get_json()["id"]
    assert client.post(ADD_ROUTE, json={"id": data_id}).status_code == 200
    vease_path = export(client, tmp_path)
    with vease_path.open("rb") as file:
        response = client.post(
            IMPORT_ROUTE,
            data={"file": (file, vease_path.name)},
            content_type="multipart/form-data",
        )
    assert response.status_code == 200, response.get_json()
    assert data_id in exported_ids(export(client, tmp_path), tmp_path)
    assert client.post(DELETE_ROUTE, json={"id": data_id}).status_code == 400


@pytest.mark.usefixtures("heights")
def test_topography_without_the_key_is_in_the_project(client: FlaskClient, tmp_path: Path) -> None:
    data_id = ask(client).get_json()["id"]
    with client.application.app_context():
        file = Path(geode_functions.data_file_path(data_id, "topography.json"))
    about = json.loads(file.read_text(encoding="utf-8"))
    del about["in_project"]
    file.write_text(json.dumps(about), encoding="utf-8")
    assert data_id in exported_ids(export(client, tmp_path), tmp_path)


@pytest.mark.usefixtures("heights")
def test_only_an_online_topography_is_deleted(client: FlaskClient) -> None:
    online, added = (ask(client).get_json()["id"] for _ in range(2))
    client.post(ADD_ROUTE, json={"id": added})
    with client.application.app_context():
        folder = Path(geode_functions.data_file_path(online))
    assert folder.is_dir()
    assert client.post(DELETE_ROUTE, json={"id": online}).status_code == 200
    assert not folder.exists()
    response = client.post(DELETE_ROUTE, json={"id": added})
    assert response.status_code == 400
    assert "not online data" in response.get_json()["description"]
    assert online not in data_ids()
    assert added in data_ids()


@pytest.mark.usefixtures("heights")
def test_an_added_topography_is_deleted_when_asked(client: FlaskClient) -> None:
    data_id = ask(client).get_json()["id"]
    client.post(ADD_ROUTE, json={"id": data_id})
    with client.application.app_context():
        folder = Path(geode_functions.data_file_path(data_id))
    response = client.post(DELETE_ROUTE, json={"id": data_id, "added": True})
    assert response.status_code == 200
    assert not folder.exists()
    assert data_id not in data_ids()


def test_no_other_data_is_deleted(client: FlaskClient) -> None:
    with client.application.app_context():
        data_id = Data.create(
            geode_id="other",
            geode_object_type="TriangulatedSurface3D",
            viewer_object_type="mesh",
            viewer_elements_type="polygons",
        ).id
        get_session().commit()
    for added in ({}, {"added": True}):
        response = client.post(DELETE_ROUTE, json={"id": data_id, **added})
        assert response.status_code == 400
    assert data_id in data_ids()


@pytest.mark.usefixtures("heights")
def test_topography_is_added_once(client: FlaskClient) -> None:
    data_id = ask(client).get_json()["id"]
    assert client.post(ADD_ROUTE, json={"id": data_id}).status_code == 200
    assert client.post(ADD_ROUTE, json={"id": data_id}).status_code == 400
    assert client.post(ADD_ROUTE, json={"id": "0" * 32}).status_code == 404


def test_no_topography_is_404(client: FlaskClient, heights: FakeHeights) -> None:
    before = data_ids()
    heights.answer = NoTopographyError("No height in this area")
    response = ask(client)
    assert response.status_code == 404
    assert response.get_json()["description"] == "No height in this area"
    assert data_ids() == before


@pytest.mark.parametrize(("failed", "code"), [((), 404), (("ingv_tinitaly",), 502)])
def test_too_few_heights_are_a_failure_when_a_provider_failed(
    client: FlaskClient, heights: FakeHeights, failed: tuple[str, ...], code: int
) -> None:
    alone = height_grid([[1.0, np.nan], [np.nan, 2.0]])
    heights.answer = dataclasses.replace(alone, failed_sources=failed)
    before = data_ids()
    assert ask(client).status_code == code
    assert data_ids() == before


def test_servers_down_is_502(client: FlaskClient, heights: FakeHeights) -> None:
    before = data_ids()
    heights.answer = TopographyFailedError("IGN RGE ALTI failed (HTTP 503)")
    response = ask(client)
    assert response.status_code == 502
    assert "IGN RGE ALTI failed (HTTP 503)" in response.get_json()["description"]
    assert data_ids() == before


def test_unknown_crs_is_400(client: FlaskClient, heights: FakeHeights) -> None:
    unknown = {"authority": "FOO", "code": "1", "name": "x"}
    assert ask(client, crs=unknown).status_code == 400
    assert heights.asked == []


def test_geocentric_crs_is_400(client: FlaskClient, heights: FakeHeights) -> None:
    geocentric = {"authority": "EPSG", "code": "4978", "name": "WGS 84"}
    # Chamonix, from the centre of the Earth
    area = (4_413_000.0, 531_000.0, 4_414_000.0, 532_000.0)
    response = ask(client, area, crs=geocentric)
    assert response.status_code == 400
    assert "geocentric" in response.get_json()["description"]
    assert heights.asked == []


def test_changed_heights_are_400(
    client: FlaskClient, heights: FakeHeights, monkeypatch: pytest.MonkeyPatch
) -> None:
    def changed(*_args: object) -> None:
        msg = "The CRS changes the heights"
        raise HeightsChangedError(msg)

    monkeypatch.setattr(topography_mesh, "build_topography", changed)
    response = ask(client)
    assert response.status_code == 400
    assert response.get_json()["description"] == "The CRS changes the heights"
    assert len(heights.asked) == 1


def test_invalid_area_or_side_is_400(client: FlaskClient, heights: FakeHeights) -> None:
    assert ask(client, max_side=100).status_code == 400
    wgs84 = {"authority": "EPSG", "code": "4326", "name": "WGS 84"}
    # (longitude, latitude): 86 N is beyond Web Mercator
    assert ask(client, (0.0, 86.0, 1.0, 87.0), crs=wgs84).status_code == 400
    assert heights.asked == []


@pytest.mark.usefixtures("heights")
def test_unwritten_credits_leave_no_data(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = data_ids()
    folders: list[Path] = []

    def full_disk(path: Path, target: str | Path) -> Path:
        if path.name.startswith(".topography.json."):
            assert path.parent.is_dir()
            folders.append(path.parent)
            raise OSError
        return replace(path, target)

    replace = Path.replace
    monkeypatch.setattr(Path, "replace", full_disk)
    assert ask(client).status_code == 500
    (folder,) = folders
    assert not folder.exists()
    assert data_ids() == before


@pytest.mark.usefixtures("heights")
def test_the_credits_have_the_rights_of_any_file(client: FlaskClient) -> None:
    data_id = ask(client).get_json()["id"]
    with client.application.app_context():
        file = Path(geode_functions.data_file_path(data_id, "topography.json"))
    written = file.with_name("written")
    written.write_text("as usual")
    assert file.stat().st_mode == written.stat().st_mode


@pytest.mark.usefixtures("heights")
def test_credits_that_cannot_be_changed_stay_whole(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_id = ask(client).get_json()["id"]
    with client.application.app_context():
        file = Path(geode_functions.data_file_path(data_id, "topography.json"))
    before = file.read_bytes()

    def full_disk(_path: Path, _target: str | Path) -> Path:
        raise OSError

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", full_disk)
        assert client.post(ADD_ROUTE, json={"id": data_id}).status_code == 500
    assert file.read_bytes() == before
    # Nor is the unfinished file left beside
    assert not list(file.parent.glob(".topography.json.*"))


def test_sources_are_required(client: FlaskClient, heights: FakeHeights) -> None:
    bounds = dict(zip(("x_min", "y_min", "x_max", "y_max"), CHAMONIX, strict=True))
    assert client.post(ROUTE, json={"bounds": bounds, "crs": LAMBERT_JSON}).status_code == 400
    assert ask(client, sources=[]).status_code == 400
    assert heights.asked == []


def test_source_of_any_provider_is_answered(client: FlaskClient, heights: FakeHeights) -> None:
    heights.answer = dataclasses.replace(height_grid(SLOPE), source="nrw_dgm")
    response = ask(client, sources=["nrw_dgm"])
    assert response.status_code == 200
    assert response.get_json()["source"] == "nrw_dgm"


WGS84_JSON = {"authority": "EPSG", "code": "4326", "name": "WGS 84"}


def ask_providers(
    client: FlaskClient,
    area: tuple[float, float, float, float],
    crs: dict[str, str] = WGS84_JSON,
    **params: object,
) -> TestResponse:
    bounds = dict(zip(("x_min", "y_min", "x_max", "y_max"), area, strict=True))
    about = {"bounds": bounds, "crs": crs, "max_side": 512}
    return client.post(f"{ROUTE}_providers", json=about | params)


@pytest.mark.usefixtures("every_height_provider_offered")
def test_providers_route_lists_them_in_order_without_any_request(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(url: str) -> None:
        pytest.fail(f"request to {url}")

    monkeypatch.setattr(topography_sources, "download", refused)
    response = ask_providers(client, (5.88, 50.84, 5.90, 50.86))
    assert response.status_code == 200
    providers = response.get_json()["providers"]
    assert [(provider["id"], provider["country"]) for provider in providers] == [
        ("ign_rge_alti", "FR"),
        ("ahn_dtm", "NL"),
        ("dhmv_dtm", "BE"),
        ("nrw_dgm", "DE"),
    ]
    assert all(provider["equivalent_protection"] is True for provider in providers)
    assert all(provider["exportable"] is True for provider in providers)
    assert all(provider["name"] and provider["licence"] for provider in providers)
    assert [(provider["provider"], provider["host"]) for provider in providers[:2]] == [
        ("IGN (Géoplateforme)", "data.geopf.fr"),
        ("Rijkswaterstaat, through PDOK", "service.pdok.nl"),
    ]
    assert [provider["finest_spacing"] for provider in providers] == [1.0, 0.5, 1.0, 1.0]


@pytest.mark.parametrize(
    ("south", "expected"),
    [pytest.param(25.0, 9.33, id="Florida"), pytest.param(64.0, 4.48, id="Alaska")],
)
def test_the_finest_spacing_of_a_grid_in_degrees_is_the_one_of_the_area(
    client: FlaskClient, south: float, expected: float
) -> None:
    west = -81.0 if south < 50 else -150.0
    response = ask_providers(client, (west, south, west + 0.1, south + 0.3), margin=False)
    (american,) = response.get_json()["providers"]
    assert american["finest_spacing"] == pytest.approx(expected, abs=0.02)


@pytest.mark.usefixtures("every_height_provider_offered")
def test_providers_follow_the_margin(client: FlaskClient) -> None:
    def sources(*, margin: bool) -> list[str]:
        # 15 km in North Rhine-Westphalia: over 20 km with the margin
        response = ask_providers(client, (8.0, 51.2, 8.2, 51.33), margin=margin)
        return [provider["id"] for provider in response.get_json()["providers"]]

    assert "nrw_dgm" in sources(margin=False)
    assert "nrw_dgm" not in sources(margin=True)


@pytest.mark.parametrize(
    ("area", "expected"),
    [
        pytest.param((2.0, 47.0, 2.1, 47.1), ["ign_rge_alti"], id="France"),
        pytest.param((8.3, 61.6, 8.4, 61.7), [], id="Norway, whose licence is not checked"),
        pytest.param((-30.0, 40.0, -29.9, 40.1), [], id="Atlantic"),
    ],
)
def test_providers_follow_the_area(
    client: FlaskClient, area: tuple[float, float, float, float], expected: list[str]
) -> None:
    response = ask_providers(client, area)
    assert response.status_code == 200
    assert [provider["id"] for provider in response.get_json()["providers"]] == expected


def test_providers_of_an_invalid_area_are_400(client: FlaskClient) -> None:
    area = (0.0, 50.0, 1.0, 51.0)
    unknown = {"authority": "FOO", "code": "1", "name": "x"}
    assert ask_providers(client, area, unknown).status_code == 400
    geocentric = {"authority": "EPSG", "code": "4978", "name": "WGS 84"}
    assert ask_providers(client, area, geocentric).status_code == 400
    # Beyond Web Mercator
    assert ask_providers(client, (0.0, 86.0, 1.0, 87.0)).status_code == 400


@pytest.mark.parametrize("max_side", [128, 256, 512, 1024])
def test_providers_of_the_chosen_side(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, max_side: int
) -> None:
    asked: list[int] = []

    def listed(_bounds: object, side: int) -> list[object]:
        asked.append(side)
        return []

    monkeypatch.setattr(topography_sources, "possible_providers", listed)
    assert ask_providers(client, (2.0, 47.0, 2.1, 47.1), max_side=max_side).status_code == 200
    assert asked == [max_side]


@pytest.mark.parametrize("max_side", [None, 100, "512"])
def test_providers_need_a_side_of_the_list(client: FlaskClient, max_side: object) -> None:
    assert ask_providers(client, (2.0, 47.0, 2.1, 47.1), max_side=max_side).status_code == 400


def test_providers_need_a_side(client: FlaskClient) -> None:
    bounds = {"x_min": 2.0, "y_min": 47.0, "x_max": 2.1, "y_max": 47.1}
    response = client.post(f"{ROUTE}_providers", json={"bounds": bounds, "crs": WGS84_JSON})
    assert response.status_code == 400
