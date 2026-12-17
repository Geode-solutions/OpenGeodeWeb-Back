from __future__ import annotations

# Standard library imports
import io
import logging
import shutil
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import opengeode_geosciences as og_geosciences
import pytest
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.database.data import Data
from PIL import Image, ImageChops, ImageStat

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.basemap import basemap_mesh, basemap_providers, basemap_tiles
from opengeodeweb_back.routes.basemap import blueprint_basemap
from tests.basemap_helpers import (
    ANY_TILE,
    LAMBERT_JSON,
    PARIS,
    PARIS_BOUNDS,
    TILES_FOLDER,
    build,
    counting_slow_requests,
    hanging_until,
    recording_not_found,
    recording_user_agent,
    serve,
    stopping_at_the_first_request,
    truncated_download,
)

if TYPE_CHECKING:
    from flask.testing import FlaskClient

HALF_WORLD = basemap_tiles.HALF_WORLD
DELETE_ROUTE = "/opengeodeweb_back/basemap/delete"
LAMBERT = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2154", "RGF93 v1 / Lambert-93")
WGS84_JSON = {"authority": "EPSG", "code": "4326", "name": "WGS 84"}
WHOLE_WORLD = basemap_tiles.TileRange(1, 0, 1, 0, 1)


def test_tile_range_whole_world() -> None:
    tiles = basemap_tiles.tile_range((-HALF_WORLD, -HALF_WORLD, HALF_WORLD, HALF_WORLD), 19, 512)
    assert tiles == basemap_tiles.TileRange(1, 0, 1, 0, 1)
    assert tiles.bounds_3857() == pytest.approx((-HALF_WORLD, -HALF_WORLD, HALF_WORLD, HALF_WORLD))


def test_tile_range_keeps_the_image_small() -> None:
    tiles = basemap_tiles.tile_range((0, 0, 10_000, 10_000), 19)
    width = (tiles.x_max - tiles.x_min + 1) * 256
    height = (tiles.y_max - tiles.y_min + 1) * 256
    assert max(width, height) <= 2048
    assert tiles.z <= 19


@pytest.mark.usefixtures("local_tiles")
def test_fetch_and_save_tiles(tmp_path: Path) -> None:
    images = basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    assert all(images.values())
    expected = images[(1, 1)]
    # A missing tile is not written
    images[(1, 0)] = None
    folder = tmp_path / "tiles"
    basemap_tiles.save_tiles(WHOLE_WORLD, images, folder)
    # Column then row, from the north-west corner
    assert sorted(path.name for path in folder.iterdir()) == ["0_0.png", "0_1.png", "1_1.png"]
    assert expected == (TILES_FOLDER / "1" / "1" / "1.png").read_bytes()
    assert (folder / "1_1.png").read_bytes() == expected


def test_fetch_layers_downloads_every_layer(local_tiles: Path) -> None:
    images = basemap_tiles.fetch_layers(
        [basemap_providers.Layer(("ign_orthophotos",)), basemap_providers.Layer(("ign_roads",))],
        WHOLE_WORLD,
    )
    assert list(images) == ["ign_orthophotos", "ign_roads"]
    assert all(all(source.values()) for source in images.values())
    # The next source of a layer is not fetched while the first one serves tiles
    assert list(
        basemap_tiles.fetch_layers([basemap_providers.Layer(("osm", "eox_overlay"))], WHOLE_WORLD)
    ) == ["osm"]
    assert not (local_tiles / "eox_overlay").exists()


def test_cached_tiles_are_not_fetched_again(
    local_tiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = local_tiles / "copy"
    shutil.copytree(TILES_FOLDER, copy)
    monkeypatch.setenv("BASEMAP_TILE_URL_IGN_ORTHOPHOTOS", copy.as_uri() + "/{z}/{x}/{y}.png")
    basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    shutil.rmtree(copy)
    assert all(basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD).values())


def test_invalid_cached_tile_is_fetched_again(local_tiles: Path) -> None:
    basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    cached_files = [path for path in local_tiles.rglob("*") if path.is_file()]
    assert len(cached_files) == 4
    for path in cached_files:
        path.write_bytes(b"\x89PN")
    images = basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    assert images[(1, 1)] == (TILES_FOLDER / "1" / "1" / "1.png").read_bytes()
    assert all(path.read_bytes().startswith(b"\x89PNG") for path in cached_files)


@pytest.mark.usefixtures("local_tiles")
def test_failing_cache_write_still_returns_the_tile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder")
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(blocker))
    images = basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    assert all(images.values())


@pytest.mark.usefixtures("local_tiles")
def test_truncated_download_is_a_missing_tile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", truncated_download)
    images = basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    assert not any(images.values())


@pytest.mark.usefixtures("local_tiles")
def test_tile_not_found_is_not_requested_again(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", recording_not_found(requests))
    tiles = basemap_tiles.TileRange(1, 0, 0, 0, 0)
    assert basemap_tiles.fetch_tiles("ign_orthophotos", tiles) == {(0, 0): None}
    assert basemap_tiles.fetch_tiles("ign_orthophotos", tiles) == {(0, 0): None}
    assert len(requests) == 1


def test_other_url_template_does_not_reuse_the_cache(
    local_tiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    missing = local_tiles / "missing"
    monkeypatch.setenv("BASEMAP_TILE_URL_IGN_ORTHOPHOTOS", missing.as_uri() + "/{z}/{x}/{y}.png")
    assert not any(basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD).values())


def test_non_image_tile_is_neither_returned_nor_cached(
    local_tiles: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = local_tiles / "fake" / "1"
    for x in range(2):
        (fake / str(x)).mkdir(parents=True)
        for y in range(2):
            (fake / str(x) / f"{y}.png").write_text("<html>invalid token</html>")
    monkeypatch.setenv(
        "BASEMAP_TILE_URL_IGN_ORTHOPHOTOS", (local_tiles / "fake").as_uri() + "/{z}/{x}/{y}.png"
    )
    cache = local_tiles / "cache"
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(cache))
    images = basemap_tiles.fetch_tiles("ign_orthophotos", WHOLE_WORLD)
    assert not any(images.values())
    assert not any(path.is_file() for path in cache.rglob("*"))


def test_bounds_to_3857_paris() -> None:
    x_min, y_min, x_max, y_max = basemap_mesh.bounds_to_3857(PARIS, LAMBERT)
    # Paris is around 2.3 E, 48.8 N: x ~ 260 km, y ~ 6 250 km in Web Mercator
    assert 200_000 < x_min < x_max < 320_000
    assert 6_200_000 < y_min < y_max < 6_300_000


def test_bounds_to_3857_north_east_crs() -> None:
    # EPSG:2193 declares its axes north, east: x/y must still be read as east, north
    nztm = og_geosciences.GeographicCoordinateSystemInfo(
        "EPSG", "2193", "NZGD2000 / New Zealand Transverse Mercator 2000"
    )
    pukekohe = (1_751_000.0, 5_874_000.0, 1_781_000.0, 5_900_000.0)
    x_min, y_min, x_max, y_max = basemap_mesh.bounds_to_3857(pukekohe, nztm)
    # Pukekohe is around 174.9 E, 37.2 S: x ~ 19 470 km, y ~ -4 460 km in Web Mercator
    assert 19_400_000 < x_min < x_max < 19_500_000
    assert -4_500_000 < y_min < y_max < -4_420_000


def test_bounds_already_in_web_mercator() -> None:
    bounds = (260_000.0, 6_250_000.0, 265_000.0, 6_255_000.0)
    assert basemap_mesh.bounds_to_3857(bounds, basemap_mesh.WEB_MERCATOR) == bounds
    with pytest.raises(basemap_mesh.OutsideProjectionError):
        basemap_mesh.bounds_to_3857((0.0, 0.0, 1.0, 2 * HALF_WORLD), basemap_mesh.WEB_MERCATOR)


def test_bounds_outside_web_mercator() -> None:
    wgs84 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4326", "WGS 84")
    with pytest.raises(basemap_mesh.OutsideProjectionError):
        # EPSG:4326 coordinates are (longitude, latitude): 86 N is beyond Web Mercator
        basemap_mesh.bounds_to_3857((0.0, 86.0, 1.0, 87.0), wgs84)


def test_build_mesh() -> None:
    tiles = basemap_tiles.tile_range(basemap_mesh.bounds_to_3857(PARIS, LAMBERT), 19)
    mesh = basemap_mesh.build_mesh(tiles, LAMBERT, -12.5)
    surface = mesh.triangulated_surface
    assert surface.nb_vertices() == basemap_mesh.GRID_SIZE**2
    assert surface.nb_polygons() == 2 * (basemap_mesh.GRID_SIZE - 1) ** 2
    manager = surface.main_coordinate_reference_system_manager()
    assert manager.active_coordinate_reference_system_name() == "EPSG:2154"
    attributes = surface.vertex_attribute_manager()
    (uv_id,) = attributes.attribute_ids_matching_name(basemap_mesh.UV_ATTRIBUTE)
    uv = attributes.find_attribute_variable_arraydouble2(uv_id)
    first, last = uv.value(0), uv.value(surface.nb_vertices() - 1)
    assert (first[0], first[1]) == pytest.approx((0.0, 0.0))
    assert (last[0], last[1]) == pytest.approx((1.0, 1.0))
    # The mesh covers the data, in Lambert-93, at the requested height
    point = surface.point(0)
    assert point.value(0) < PARIS[0]
    assert point.value(1) < PARIS[1]
    assert point.value(2) == pytest.approx(-12.5)


def test_build_mesh_in_web_mercator() -> None:
    mesh = basemap_mesh.build_mesh(WHOLE_WORLD, basemap_mesh.WEB_MERCATOR, 0.0)
    surface = mesh.triangulated_surface
    manager = surface.main_coordinate_reference_system_manager()
    assert manager.active_coordinate_reference_system_name() == "EPSG:3857"
    assert surface.point(0).value(0) == pytest.approx(-HALF_WORLD)


def test_build_mesh_outside_the_project_crs() -> None:
    utm = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "32631", "WGS 84 / UTM zone 31N")
    with pytest.raises(basemap_mesh.OutsideProjectionError):
        basemap_mesh.build_mesh(basemap_tiles.TileRange(0, 0, 0, 0, 0), utm, 0.0)


@pytest.mark.usefixtures("any_tile")
def test_build_route(client: FlaskClient) -> None:
    response = build(client, maps=["routes", "satellite"])
    assert response.status_code == 200
    body = response.get_json()
    assert body["maps"] == [
        {"map": "satellite", "sources": ["eox_s2cloudless_2016", "ign_orthophotos"]},
        {"map": "routes", "sources": ["ign_roads"]},
    ]
    assert body["attribution"].startswith("Sentinel-2 cloudless 2016 by EOX")
    assert body["attribution"].endswith("© IGN")
    assert body["columns"] >= 1
    assert body["rows"] >= 1
    assert body["crs"] == LAMBERT_JSON
    with client.application.app_context():
        tiles_path = Path(geode_functions.data_file_path(body["id"], "tiles"))
    assert sorted(path.name for path in tiles_path.iterdir()) == [
        "eox_s2cloudless_2016",
        "ign_orthophotos",
        "ign_roads",
    ]


def test_build_route_errors(client: FlaskClient) -> None:
    unknown = {"authority": "FOO", "code": "1", "name": "x"}
    assert build(client, crs=unknown).status_code == 400
    assert build(client, maps=[]).status_code == 400
    assert build(client, maps=["topo"]).status_code == 400
    assert build(client, max_pixels=100).status_code == 400
    assert build(client, max_pixels=5000).status_code == 400
    # EPSG:4326 coordinates are (longitude, latitude): y is the latitude
    polar = {"x_min": 0.0, "y_min": 86.0, "x_max": 1.0, "y_max": 87.0}
    assert build(client, crs=WGS84_JSON, bounds=polar).status_code == 400


@pytest.mark.usefixtures("local_tiles")
def test_build_route_without_any_tile(
    client: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    # The fixture only has zoom 1 tiles: none exists at the Paris zoom
    with get_session() as session:
        count = session.query(Data).count()
    with caplog.at_level(logging.WARNING):
        response = build(client)
    assert response.status_code == 502
    assert "no tile could be downloaded" in response.get_json()["description"]
    with get_session() as session:
        assert session.query(Data).count() == count
    assert "satellite" in caplog.text
    assert "zoom" in caplog.text
    assert TILES_FOLDER.as_uri() not in caplog.text


@pytest.mark.usefixtures("any_tile")
def test_stopped_build_asks_no_more_tiles(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", stopping_at_the_first_request(requests))
    serve(monkeypatch, tmp_path, "https://tiles.example/{z}/{x}/{y}.png")
    response = build(client, maps=["plan"])
    assert response.status_code == 409
    # Only the requests already sent when the download stopped
    assert len(requests) <= basemap_tiles.MAX_REQUESTS_PER_HOST * 2


def test_stop_route_leaves_the_next_build_alone(client: FlaskClient) -> None:
    assert client.post("/opengeodeweb_back/basemap/stop", json={}).status_code == 200
    assert build(client).status_code == 200


def test_maps_route_names_every_server(client: FlaskClient) -> None:
    response = client.post("/opengeodeweb_back/basemap/maps", json={})
    assert response.status_code == 200
    maps = {map_["map"]: map_["sources"] for map_ in response.get_json()["maps"]}
    assert list(maps) == list(basemap_providers.MAPS)
    for source in (source for sources in maps.values() for source in sources):
        assert source["provider"]
        assert source["host"]
    # The rendering of the EOX overlay has no known licence: no screenshot of it
    assert {source["id"]: source["exportable"] for source in maps["routes"]} == {
        "ign_roads": True,
        "eox_overlay": False,
    }


def test_delete_route(client: FlaskClient) -> None:
    data_id = build(client).get_json()["id"]
    with client.application.app_context():
        folder = Path(geode_functions.data_file_path(data_id))
    assert folder.is_dir()
    response = client.post(DELETE_ROUTE, json={"id": data_id})
    assert response.status_code == 200
    assert not folder.exists()
    with get_session() as session:
        assert session.get(Data, data_id) is None
    assert client.post(DELETE_ROUTE, json={"id": data_id}).status_code == 404


@pytest.mark.usefixtures("any_tile")
def test_build_route_geographic_crs(client: FlaskClient) -> None:
    # Paris as (longitude, latitude)
    bounds = {"x_min": 2.34, "y_min": 48.85, "x_max": 2.36, "y_max": 48.86}
    assert build(client, crs=WGS84_JSON, bounds=bounds).status_code == 200


@pytest.mark.usefixtures("any_tile")
def test_build_route_detail_without_margin(client: FlaskClient) -> None:
    # Same pixel budget on both sides, so only the margin differs
    base = build(client, max_pixels=512).get_json()
    detail = build(client, margin=False, max_pixels=512).get_json()
    # Without margin the mesh stays close to the requested bounds, at a finer zoom
    assert detail["zoom"] >= base["zoom"]
    assert detail["columns"] * 256 <= 512
    width = detail["bounds"]["x_max"] - detail["bounds"]["x_min"]
    base_width = base["bounds"]["x_max"] - base["bounds"]["x_min"]
    assert width < base_width
    assert base["bounds"]["x_min"] <= PARIS_BOUNDS["x_min"]


def test_build_route_skips_sources_without_tiles(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Outside France: no IGN tile, the world imagery alone makes the map
    serve(monkeypatch, tmp_path / "cache", (tmp_path / "none").as_uri() + "/{z}/{x}/{y}.png")
    monkeypatch.setenv("BASEMAP_TILE_URL_EOX_S2CLOUDLESS_2016", ANY_TILE.as_uri())
    monkeypatch.setenv("BASEMAP_TILE_URL_EOX_OVERLAY", ANY_TILE.as_uri())
    response = build(client, maps=["satellite", "routes"])
    assert response.status_code == 200
    body = response.get_json()
    assert body["maps"][1] == {"map": "routes", "sources": ["eox_overlay"]}
    assert "IGN" not in body["attribution"]
    assert "rendering © EOX" in body["attribution"]
    with client.application.app_context():
        tiles_path = Path(geode_functions.data_file_path(body["id"], "tiles"))
    # Only the drawn sources have a tiles folder
    assert not (tiles_path / "ign_roads").exists()


def test_build_route_geology_tile_by_tile(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Only the BRGM 1/50 000 serves tiles: Paris is far more detailed than its other maps
    serve(monkeypatch, tmp_path / "cache", (tmp_path / "none").as_uri() + "/{z}/{x}/{y}.png")
    monkeypatch.setenv("BASEMAP_TILE_URL_EOX_S2CLOUDLESS_2016", ANY_TILE.as_uri())
    monkeypatch.setenv("BASEMAP_TILE_URL_GEOLOGY_BRGM_50K", ANY_TILE.as_uri())
    response = build(client, maps=["satellite", "geology"])
    assert response.status_code == 200
    body = response.get_json()
    assert body["maps"][-1] == {"map": "geology", "sources": ["geology_brgm_50k"]}
    assert "© BRGM" in body["attribution"]


def test_build_route_geology_outside_every_source(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No geological survey serves the zone: the geology map is left out, the satellite stays
    serve(monkeypatch, tmp_path / "cache", (tmp_path / "none").as_uri() + "/{z}/{x}/{y}.png")
    monkeypatch.setenv("BASEMAP_TILE_URL_EOX_S2CLOUDLESS_2016", ANY_TILE.as_uri())
    response = build(client, maps=["satellite", "geology"])
    assert response.status_code == 200
    assert [entry["map"] for entry in response.get_json()["maps"]] == ["satellite"]


def test_padding_is_in_metres() -> None:
    padded = blueprint_basemap.padded((5.0, 7.0, 5.0, 7.0))
    assert padded[2] - padded[0] >= 1_000.0
    assert padded[3] - padded[1] >= 1_000.0
    assert (padded[0] + padded[2]) / 2 == pytest.approx(5.0)
    assert (padded[1] + padded[3]) / 2 == pytest.approx(7.0)
    wide = blueprint_basemap.padded((0.0, 0.0, 10_000.0, 4_000.0))
    assert wide == pytest.approx((-5_000.0, -2_000.0, 15_000.0, 6_000.0))


def test_url_template_from_the_source_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BASEMAP_TILE_URL_IGN_ROADS", raising=False)
    monkeypatch.delenv("BASEMAP_TILE_URL", raising=False)
    url = basemap_providers.url_template("ign_roads").format(z=14, x=8298, y=5636)
    assert url.startswith("https://data.geopf.fr/wmts?")
    assert "LAYER=TRANSPORTNETWORKS.ROADS" in url
    assert "TILEMATRIX=14&TILEROW=5636&TILECOL=8298" in url
    monkeypatch.setenv("BASEMAP_TILE_URL", "http://local/{source}/{z}/{x}/{y}.png")
    assert basemap_providers.url_template("ign_roads") == "http://local/ign_roads/{z}/{x}/{y}.png"
    # The variable of the source wins
    monkeypatch.setenv("BASEMAP_TILE_URL_IGN_ROADS", "http://local/{z}/{x}/{y}.png")
    assert basemap_providers.url_template("ign_roads") == "http://local/{z}/{x}/{y}.png"


def test_maps_from_the_bottom_up() -> None:
    # Whatever the requested order: satellite, plan, geology, then routes
    assert basemap_providers.sorted_maps(["routes", "satellite"]) == ["satellite", "routes"]
    assert basemap_providers.sorted_maps(["routes", "geology", "plan"]) == [
        "plan",
        "geology",
        "routes",
    ]
    assert basemap_providers.max_zoom(["eox_s2cloudless_2016", "ign_roads"]) == 18
    assert basemap_providers.max_zoom(["eox_overlay", "ign_orthophotos"]) == 19


def test_map_layers_stack_or_take_the_first_served() -> None:
    served = {"eox_s2cloudless_2016", "ign_orthophotos", "eox_overlay"}
    layers = basemap_providers.map_layers(["satellite", "routes"], served)
    # Satellite stacks its layers; routes take the IGN when served, else EOX
    assert layers == {
        "satellite": ["eox_s2cloudless_2016", "ign_orthophotos"],
        "routes": ["eox_overlay"],
    }
    # A map without any served source is left out
    assert basemap_providers.map_layers(["routes"], set()) == {}


def test_attribution_once_per_provider() -> None:
    assert (
        basemap_providers.attribution(["ign_orthophotos", "ign_roads", "osm"])
        == "© IGN | © OpenStreetMap contributors"
    )


def test_tile_range_stops_at_the_max_zoom() -> None:
    # A tiny extent would go up to zoom 19: the sources stop earlier
    tiny = (261_000.0, 6_251_000.0, 261_010.0, 6_251_010.0)
    assert basemap_tiles.tile_range(tiny, 12).z == 12


@pytest.mark.usefixtures("local_tiles")
def test_tiles_past_the_max_zoom_are_cut_from_their_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = basemap_providers.SOURCES["ign_roads"]
    monkeypatch.setitem(
        basemap_providers.SOURCES,
        "ign_roads",
        basemap_providers.Source(source.url_template, 1, source.attribution),
    )
    images = basemap_tiles.fetch_tiles("ign_roads", basemap_tiles.TileRange(2, 0, 1, 0, 1))
    assert len(images) == 4
    with Image.open(TILES_FOLDER / "1" / "0" / "0.png") as parent:
        for (x, y), content in images.items():
            assert content is not None
            with Image.open(io.BytesIO(content)) as tile:
                # An opaque parent gives JPEG children
                assert (tile.format, tile.size) == ("JPEG", (256, 256))
                quadrant = parent.crop((x * 128, y * 128, x * 128 + 128, y * 128 + 128))
                expected = quadrant.resize((256, 256), Image.Resampling.BILINEAR)
                difference = ImageStat.Stat(ImageChops.difference(tile, expected)).mean
                assert max(difference) < 2


def test_tiles_are_requested_with_the_user_agent_and_certificates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str | None, object]] = []
    monkeypatch.setattr(urllib.request, "urlopen", recording_user_agent(sent))
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", "/nonexistent")
    assert basemap_tiles.fetch_tiles("osm", basemap_tiles.TileRange(1, 0, 0, 0, 0)) == {
        (0, 0): None
    }
    assert sent == [(basemap_providers.USER_AGENT, basemap_tiles.SSL_CONTEXT)]
    # Packaged binaries verify the servers with the bundled certificates
    assert basemap_tiles.SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED


def test_requests_to_one_host_are_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()
    running: dict[str, int] = {}
    peak: dict[str, int] = {}
    monkeypatch.setattr(urllib.request, "urlopen", counting_slow_requests(lock, running, peak))
    serve(monkeypatch, Path("/nonexistent"), "https://tiles.example/{z}/{x}/{y}.png")
    sources = ["ign_orthophotos", "ign_roads", "osm"]
    layers = [basemap_providers.Layer((source,)) for source in sources]
    basemap_tiles.fetch_layers(layers, basemap_tiles.TileRange(4, 0, 3, 0, 3))
    assert peak["tiles.example"] == basemap_tiles.MAX_REQUESTS_PER_HOST


def test_tiles_past_the_deadline_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()
    monkeypatch.setattr(urllib.request, "urlopen", hanging_until(released))
    monkeypatch.setattr(basemap_tiles, "FETCH_DEADLINE_SECONDS", 0.1)
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", "/nonexistent")
    start = time.monotonic()
    images = basemap_tiles.fetch_tiles("osm", WHOLE_WORLD)
    # The build does not wait for the hanging requests
    assert time.monotonic() - start < 1
    released.set()
    assert not any(images.values())


def test_corrupt_parent_tile_is_a_missing_tile() -> None:
    corrupt = b"\x89PNG" + b"garbage" * 10
    assert basemap_tiles._overzoomed(corrupt, 1, [(0, 0)]) == {(0, 0): None}  # noqa: SLF001


def test_palette_parent_tile_is_enlarged_smoothly() -> None:
    palette = Image.new("P", (256, 256))
    palette.putpalette([0, 0, 0, 255, 255, 255])
    palette.paste(1, (0, 0, 64, 256))
    buffer = io.BytesIO()
    palette.save(buffer, format="PNG")
    content = basemap_tiles._overzoomed(buffer.getvalue(), 1, [(0, 0)])[(0, 0)]  # noqa: SLF001
    assert content is not None
    with Image.open(io.BytesIO(content)) as tile:
        assert tile.mode in ("RGB", "RGBA")
