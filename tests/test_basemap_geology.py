from __future__ import annotations

# Standard library imports
import dataclasses
import logging
import math
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING

# Third party imports
import pytest

# Local application imports
from opengeodeweb_back.basemap import basemap_providers, basemap_tiles, geology_registry
from tests.basemap_helpers import build, hanging_until, recording_not_found, serve
from tests.geology_helpers import (
    always_refused,
    down_after_one,
    flaky_server,
    geology_source,
    maintenance_page,
    national_down,
    not_found_except,
    one_tile,
    paused_clock,
    recording_answer,
    recording_hosts_together,
    refusing_once,
    registry,
    satellite_only,
    tile_image,
    two_sources,
)

if TYPE_CHECKING:
    from pathlib import Path

    from flask.testing import FlaskClient

ENTRY = {
    "id": "geology_test",
    "name": "Test 1/50 000",
    "provider": "Test",
    "area": [-5.0, 41.0, 10.0, 51.0],
    "level": "N3",
    "source_scale": 50000,
    "min_scale": 0,
    "max_scale": 80000,
    "protocol": "xyz",
    "url": "https://tiles.test/{z}/{x}/{y}.png",
    "layers": None,
    "styles": None,
    "format": "image/png",
    "supported_crs": ["EPSG:3857"],
    "max_zoom": 15,
    "empty_tile": "transparent",
    "licence": "CC BY 4.0",
    "attribution": "© Test",
    "status": "verified",
}


def test_registry_loads_verified_sources_most_detailed_first(tmp_path: Path) -> None:
    coarse = {**ENTRY, "id": "geology_coarse", "source_scale": 1_000_000, "area": None}
    unchecked = {**ENTRY, "id": "geology_unchecked", "status": "to_check"}
    sources = geology_registry.load(registry(tmp_path, coarse, ENTRY, unchecked))
    # The most detailed first; unverified sources are never used
    assert list(sources) == ["geology_test", "geology_coarse"]
    test = sources["geology_test"]
    assert (test.min_scale, test.max_scale, test.source_scale) == (0, 80_000, 50_000)
    assert test.empty_tile == "transparent"
    assert sources["geology_coarse"].area_3857 is None
    # The area is kept in Web Mercator, like the tile grid
    assert test.area_3857 is not None
    assert test.area_3857[0] == pytest.approx(-556_597.45, abs=1)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "brgm"},
        {"protocol": "wfs"},
        {"empty_tile": "white"},
        {"min_scale": 90_000},
        {"url": None},
        {"source_scale": None},
    ],
)
def test_invalid_registry_entry_names_the_entry(tmp_path: Path, change: dict[str, object]) -> None:
    with pytest.raises(geology_registry.RegistryError, match=r"geology_test|brgm"):
        geology_registry.load(registry(tmp_path, {**ENTRY, **change}))


def test_duplicate_registry_ids_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(geology_registry.RegistryError, match="geology_test"):
        geology_registry.load(registry(tmp_path, ENTRY, ENTRY))


def test_shipped_registry_feeds_the_source_table() -> None:
    scales = [
        basemap_providers.SOURCES[source].source_scale or 0
        for source in basemap_providers.GEOLOGY_SOURCES
    ]
    assert scales == sorted(scales)
    for source in basemap_providers.GEOLOGY_SOURCES:
        assert source.startswith("geology_")
        assert source in basemap_providers.SOURCES
    # The sources of the other maps keep the defaults: one source for the whole mosaic
    assert basemap_providers.SOURCES["osm"].max_scale == math.inf


WMS_ENTRY = {
    **ENTRY,
    "id": "geology_wms",
    "protocol": "wms",
    "url": "https://wms.test/geology",
    "layers": "GEOLOGY",
    "styles": "",
    "format": "image/png",
}


def test_wms_source_asks_web_mercator_when_served(tmp_path: Path) -> None:
    wms = geology_registry.load(registry(tmp_path, WMS_ENTRY))["geology_wms"]
    assert wms.bbox_crs == "EPSG:3857"
    assert wms.url_template.startswith("https://wms.test/geology?SERVICE=WMS&VERSION=1.3.0")
    assert "REQUEST=GetMap&LAYERS=GEOLOGY&STYLES=&CRS=EPSG:3857&BBOX={bbox}" in wms.url_template
    assert "WIDTH=256&HEIGHT=256&FORMAT=image/png&TRANSPARENT=TRUE" in wms.url_template


def test_wms_source_without_web_mercator_asks_crs84(tmp_path: Path) -> None:
    entry = {**WMS_ENTRY, "supported_crs": ["EPSG:4326", "CRS:84"]}
    assert geology_registry.load(registry(tmp_path, entry))["geology_wms"].bbox_crs == "CRS:84"
    entry = {**WMS_ENTRY, "supported_crs": ["EPSG:2154"]}
    with pytest.raises(geology_registry.RegistryError, match="geology_wms"):
        geology_registry.load(registry(tmp_path, entry))


def test_wms_1_1_1_source_asks_srs(tmp_path: Path) -> None:
    entry = {**WMS_ENTRY, "wms_version": "1.1.1", "supported_crs": ["EPSG:900913"]}
    wms = geology_registry.load(registry(tmp_path, entry))["geology_wms"]
    assert "VERSION=1.1.1&REQUEST=GetMap" in wms.url_template
    assert "&SRS=EPSG:900913&BBOX={bbox}" in wms.url_template
    # The old name of Web Mercator: same bounding box
    assert wms.bbox_crs == "EPSG:3857"
    entry = {**entry, "supported_crs": ["EPSG:4326"]}
    wms = geology_registry.load(registry(tmp_path, entry))["geology_wms"]
    assert "&SRS=EPSG:4326&BBOX={bbox}" in wms.url_template
    # WMS 1.1.1 reads EPSG:4326 longitude first, like CRS:84
    assert wms.bbox_crs == "CRS:84"
    with pytest.raises(geology_registry.RegistryError, match="geology_wms"):
        geology_registry.load(registry(tmp_path, {**entry, "wms_version": "1.0.0"}))


def test_tile_bbox_in_the_bbox_crs(monkeypatch: pytest.MonkeyPatch) -> None:
    half = basemap_tiles.HALF_WORLD
    mercator = basemap_providers.Source("u", 15, "a", bbox_crs="EPSG:3857")
    degrees = basemap_providers.Source("u", 15, "a", bbox_crs="CRS:84")
    latitude_first = basemap_providers.Source("u", 15, "a", bbox_crs="EPSG:4326")
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_m", mercator)
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_d", degrees)
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_l", latitude_first)
    # Tile 1/1/0: the north-east quarter of the world
    assert basemap_tiles.tile_bbox("geology_m", 1, 1, 0) == f"0.0,0.0,{half},{half}"
    lon_min, lat_min, lon_max, lat_max = map(
        float, basemap_tiles.tile_bbox("geology_d", 1, 1, 0).split(",")
    )
    assert (lon_min, lat_min, lon_max) == pytest.approx((0, 0, 180))
    assert lat_max == pytest.approx(85.0511, abs=1e-3)
    # WMS 1.3.0 reads EPSG:4326 latitude first
    lat_min, lon_min, lat_max, lon_max = map(
        float, basemap_tiles.tile_bbox("geology_l", 1, 1, 0).split(",")
    )
    assert (lat_min, lon_min, lon_max) == pytest.approx((0, 0, 180))


def test_export_source_keeps_its_template(tmp_path: Path) -> None:
    template = "https://maps.test/server/rest/services/Geology/MapServer/export?bbox={bbox}&bboxSR=3857&size=256,256&f=image"
    entry = {**ENTRY, "id": "geology_export", "protocol": "export", "url": template}
    source = geology_registry.load(registry(tmp_path, entry))["geology_export"]
    assert (source.url_template, source.bbox_crs) == (template, "EPSG:3857")
    without_bbox = {**entry, "url": "https://maps.test/MapServer/export?f=image"}
    with pytest.raises(geology_registry.RegistryError, match="geology_export"):
        geology_registry.load(registry(tmp_path, without_bbox))


WHOLE_WORLD = basemap_tiles.TileRange(1, 0, 1, 0, 1)


def test_empty_tiles() -> None:
    white = tile_image("RGB", (255, 255, 255), "JPEG")
    clear = tile_image("RGBA", (0, 0, 0, 0), "PNG")
    coloured = tile_image("RGB", (200, 120, 40), "PNG")
    # The Géoplateforme answers a plain white JPEG outside its maps
    assert basemap_tiles.is_empty(white, "#ffffff")
    assert not basemap_tiles.is_empty(coloured, "#ffffff")
    assert basemap_tiles.is_empty(clear, "transparent")
    assert not basemap_tiles.is_empty(coloured, "transparent")
    # A 404 source never reads its tiles
    assert not basemap_tiles.is_empty(white, "404")


def test_empty_tile_is_missing_and_not_asked_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_source(monkeypatch, tmp_path, empty_tile="#ffffff")
    white = tile_image("RGB", (255, 255, 255), "JPEG")
    calls: list[str] = []

    monkeypatch.setattr(urllib.request, "urlopen", recording_answer(calls, white))
    assert not any(basemap_tiles.fetch_tiles("geology_t", WHOLE_WORLD).values())
    basemap_tiles.fetch_tiles("geology_t", WHOLE_WORLD)
    assert len(calls) == 4


def test_too_many_requests_waits_then_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_source(monkeypatch, tmp_path)
    tile = tile_image("RGB", (200, 120, 40), "PNG")
    refused: set[str] = set()

    monkeypatch.setattr(urllib.request, "urlopen", refusing_once(refused, tile))
    assert all(basemap_tiles.fetch_tiles("geology_t", WHOLE_WORLD).values())


def test_persistent_too_many_requests_is_a_missing_tile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    geology_source(monkeypatch, tmp_path)

    monkeypatch.setattr(urllib.request, "urlopen", always_refused)
    assert not any(basemap_tiles.fetch_tiles("geology_t", WHOLE_WORLD).values())
    # Not cached: the server may answer later
    assert not any(path.is_file() for path in tmp_path.rglob("*"))
    assert "geology_t" in caplog.text


def test_a_failing_source_is_paused_then_tried_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    geology_source(monkeypatch, tmp_path)
    now = paused_clock(monkeypatch)
    tile = tile_image("RGB", (200, 120, 40), "PNG")
    calls: list[str] = []

    monkeypatch.setattr(urllib.request, "urlopen", down_after_one(calls, tile))
    assert one_tile(0)[(0, 0)] == tile
    for x in range(1, basemap_tiles.BREAKER_FAILURES + 3):
        assert one_tile(x) == {(x, 0): None}
    # Paused after BREAKER_FAILURES failures in a row: the next tiles are not asked
    assert len(calls) == 1 + basemap_tiles.BREAKER_FAILURES
    assert "paused" in caplog.text
    # A paused source still serves its cached tiles
    assert one_tile(0)[(0, 0)] == tile
    now[0] += basemap_tiles.BREAKER_PAUSE_SECONDS
    one_tile(20)
    one_tile(21)
    # Once the pause is over the source is asked again, and one failure pauses it again
    assert len(calls) == 2 + basemap_tiles.BREAKER_FAILURES


def test_a_maintenance_page_counts_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_source(monkeypatch, tmp_path)
    paused_clock(monkeypatch)
    calls: list[str] = []

    monkeypatch.setattr(urllib.request, "urlopen", maintenance_page(calls))
    for x in range(basemap_tiles.BREAKER_FAILURES + 2):
        one_tile(x)
    assert len(calls) == basemap_tiles.BREAKER_FAILURES


def test_a_tile_not_found_is_not_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    geology_source(monkeypatch, tmp_path)
    paused_clock(monkeypatch)
    calls: list[str] = []

    monkeypatch.setattr(urllib.request, "urlopen", flaky_server(calls))
    for x in range(3 * basemap_tiles.BREAKER_FAILURES):
        one_tile(x)
    assert len(calls) == 3 * basemap_tiles.BREAKER_FAILURES


def test_tile_scale_follows_zoom_and_latitude() -> None:
    # At the equator, zoom 9 is about 1/1 000 000
    assert basemap_tiles.tile_scale(9, 255) == pytest.approx(1_091_958, rel=0.01)
    # One zoom more halves the scale
    assert basemap_tiles.tile_scale(10, 511) == pytest.approx(545_979, rel=0.01)
    # At 60° north the ground is twice as small on the screen
    assert basemap_tiles.tile_scale(9, 148) == pytest.approx(1_091_958 / 2, rel=0.02)


GEOLOGY_LAYER = basemap_providers.Layer(
    ("geology_national", "geology_continental"), tile_by_tile=True
)


def test_each_tile_takes_the_first_source_serving_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    two_sources(monkeypatch, tmp_path)
    images = basemap_tiles.fetch_layers([GEOLOGY_LAYER], WHOLE_WORLD)
    # The west column from the national source, the east one from the continental source
    assert sorted(images["geology_national"]) == [(0, 0), (0, 1)]
    assert sorted(images["geology_continental"]) == [(1, 0), (1, 1)]


def test_the_next_source_is_asked_at_the_same_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    two_sources(monkeypatch, tmp_path)
    tile = tile_image("RGB", (200, 120, 40), "PNG")
    lock = threading.Lock()
    running: list[str] = []
    together: set[frozenset[str]] = set()

    monkeypatch.setattr(
        urllib.request, "urlopen", recording_hosts_together(lock, running, together, tile)
    )
    images = basemap_tiles.fetch_layers([GEOLOGY_LAYER], WHOLE_WORLD)
    # Both sources were downloading at once, and the national one still wins its tiles
    assert frozenset({"national.test", "continental.test"}) in together
    assert sorted(images["geology_national"]) == [(0, 0), (0, 1)]
    assert sorted(images["geology_continental"]) == [(1, 0), (1, 1)]


def test_a_failing_source_leaves_its_tiles_to_the_next(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    two_sources(monkeypatch, tmp_path)
    tile = tile_image("RGB", (200, 120, 40), "PNG")

    monkeypatch.setattr(urllib.request, "urlopen", national_down(tile))
    images = basemap_tiles.fetch_layers([GEOLOGY_LAYER], WHOLE_WORLD)
    assert list(images) == ["geology_continental"]
    assert len(images["geology_continental"]) == 4


def test_out_of_scale_source_is_not_asked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    two_sources(monkeypatch, tmp_path)
    detailed = basemap_providers.SOURCES["geology_national"]
    monkeypatch.setitem(
        basemap_providers.SOURCES,
        "geology_national",
        dataclasses.replace(detailed, max_scale=80_000),
    )
    # A whole world view is far coarser than 1/80 000: the continental source alone fills it
    images = basemap_tiles.fetch_layers([GEOLOGY_LAYER], WHOLE_WORLD)
    assert list(images) == ["geology_continental"]


def test_tiles_without_a_source_stay_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    two_sources(monkeypatch, tmp_path)
    # No world fallback: the east column is left out, and the Viewer shows it transparent
    images = basemap_tiles.fetch_layers(
        [basemap_providers.Layer(("geology_national",), tile_by_tile=True)], WHOLE_WORLD
    )
    assert sorted(images["geology_national"]) == [(0, 0), (0, 1)]


def test_a_layer_not_tile_by_tile_keeps_one_source_per_mosaic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    two_sources(monkeypatch, tmp_path)
    # The same sources, but the layer does not declare a tile by tile fill
    layer = dataclasses.replace(GEOLOGY_LAYER, tile_by_tile=False)
    images = basemap_tiles.fetch_layers([layer], WHOLE_WORLD)
    assert list(images) == ["geology_national"]


def test_only_the_geology_map_is_filled_tile_by_tile() -> None:
    (geology,) = basemap_providers.MAPS["geology"]
    assert geology == basemap_providers.Layer(basemap_providers.GEOLOGY_SOURCES, tile_by_tile=True)
    assert not any(
        layer.tile_by_tile
        for name, layers in basemap_providers.MAPS.items()
        if name != "geology"
        for layer in layers
    )


def geology_servers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    serve(monkeypatch, tmp_path / "cache", "https://{source}.test/{z}/{x}/{y}.png")
    paused_clock(monkeypatch)


def test_a_place_without_geology_is_not_found(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    geology_servers(monkeypatch, tmp_path)
    requests: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", recording_not_found(requests))
    # The second build reads the answers from the cache
    for _ in range(2):
        response = build(client, maps=["geology"])
        assert response.status_code == 404
        assert response.get_json() == {
            "code": 404,
            "name": "Not Found",
            "description": "No map here: no source covers this area (geology)",
        }
    assert len(requests) == len(set(requests)) > 0
    # Not an error of the server
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


def test_a_place_with_empty_tiles_only_is_not_found(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_servers(monkeypatch, tmp_path)
    source = basemap_providers.Source("u", 15, "a", empty_tile="transparent")
    monkeypatch.setitem(basemap_providers.SOURCES, "geology_t", source)
    layer = basemap_providers.Layer(("geology_t",), tile_by_tile=True)
    monkeypatch.setitem(basemap_providers.MAPS, "geology", (layer,))
    clear = tile_image("RGBA", (0, 0, 0, 0), "PNG")
    monkeypatch.setattr(urllib.request, "urlopen", recording_answer([], clear))
    assert build(client, maps=["geology"]).status_code == 404


def test_a_failed_source_may_have_the_geology(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_servers(monkeypatch, tmp_path)
    # The other sources of Paris answer that they have no tile
    monkeypatch.setattr(urllib.request, "urlopen", not_found_except("geology_egdi_1m"))
    # Failed, then paused after several failures
    for _ in range(2):
        response = build(client, maps=["geology"])
        assert response.status_code == 502
        assert "no tile could be downloaded" in response.get_json()["description"]
    assert basemap_tiles.BREAKER.paused("geology_egdi_1m")


def test_an_unfinished_source_may_have_the_geology(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    geology_servers(monkeypatch, tmp_path)
    released = threading.Event()
    monkeypatch.setattr(urllib.request, "urlopen", hanging_until(released))
    monkeypatch.setattr(basemap_tiles, "FETCH_DEADLINE_SECONDS", 0.1)
    assert build(client, maps=["geology"]).status_code == 502
    released.set()


@pytest.mark.parametrize("failed_maps", [["geology"], []])
def test_a_build_names_the_missing_maps_whose_sources_failed(
    client: FlaskClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failed_maps: list[str],
) -> None:
    geology_servers(monkeypatch, tmp_path)
    satellite = tile_image("RGB", (200, 120, 40), "PNG")
    server = satellite_only(satellite, geology_fails=bool(failed_maps))
    monkeypatch.setattr(urllib.request, "urlopen", server)
    body = build(client, maps=["satellite", "geology"]).get_json()
    assert [entry["map"] for entry in body["maps"]] == ["satellite"]
    assert body["failed_maps"] == failed_maps


# A tile with data of every shipped geology source, z/x/y in Web Mercator
KNOWN_TILES = {
    # 3.0E 45.5N: a gap of the scanned 1:50 000 sheets, served by the harmonised maps
    "geology_brgm_charm50": (13, 4164, 2930),
    "geology_brgm_50k": (13, 4164, 2922),
    "geology_brgm_250k": (10, 518, 352),
    "geology_brgm_1m": (8, 129, 88),
    "geology_egdi_1m": (7, 67, 42),
    "geology_usgs_sgmc": (12, 850, 1554),
    "geology_usgs_alaska": (10, 91, 267),
    "geology_usgs_hawaii": (10, 70, 455),
    "geology_usgs_puerto_rico": (10, 322, 459),
    "geology_ga_1m": (10, 921, 627),
    "geology_gsj_200k": (10, 907, 402),
    "geology_swisstopo_ga25": (13, 4274, 2892),
    "geology_swisstopo_swissgeocover2d": (13, 4274, 2892),
    "geology_swisstopo_gk500": (10, 534, 361),
    "geology_ngu_n50": (13, 4340, 2383),
    "geology_ngu_n250": (10, 527, 295),
    "geology_ngu_n1350": (7, 66, 36),
    "geology_gtk_200k": (11, 1189, 562),
    "geology_gtk_1m": (7, 73, 34),
    "geology_sgu_50k_250k": (11, 1108, 583),
    "geology_sgu_1m": (7, 69, 35),
    "geology_egt_estonia_50k": (12, 2352, 1225),
    "geology_egt_estonia_400k": (11, 1176, 612),
    "geology_gsni_10k": (13, 3961, 2606),
    "geology_gsni_250k": (11, 986, 651),
    "geology_natt_iceland_600k": (9, 225, 136),
    "geology_natt_iceland_100k_west": (12, 1809, 1072),
    "geology_natt_iceland_100k_east": (13, 3772, 2131),
    "geology_gsi_100k": (12, 1943, 1333),
    "geology_sgl_luxembourg_350k": (12, 2117, 1396),
    "geology_spw_wallonie_25k": (13, 4206, 2761),
    "geology_spw_wallonie_n2": (11, 1051, 690),
    "geology_geosphere_geofast_50k": (13, 4355, 2872),
    "geology_ygs_yukon_bedrock": (12, 511, 1172),
    "geology_sgs_saskatchewan_250k": (12, 847, 1285),
    "geology_sgs_saskatchewan_1m": (9, 105, 168),
    "geology_gsc_canada_5m": (8, 70, 90),
    "geology_bcgs_bc_50k": (12, 678, 1377),
    "geology_mrnf_quebec_regional": (13, 2298, 2841),
    "geology_segemar_250k": (10, 315, 608),
    "geology_segemar_2500k": (6, 19, 38),
    "geology_inegi_rocas": (8, 55, 111),
    "geology_ntgs_250k": (11, 1785, 1162),
    "geology_ntgs_2500k": (9, 446, 290),
    "geology_ags_1m": (9, 91, 170),
    "geology_gsnsw_seamless": (10, 936, 612),
    "geology_gsq_detailed_100k": (10, 928, 570),
}


@pytest.mark.network
@pytest.mark.parametrize("source", basemap_providers.GEOLOGY_SOURCES)
def test_shipped_source_serves_a_tile(
    source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BASEMAP_CACHE_FOLDER", str(tmp_path))
    monkeypatch.delenv("BASEMAP_TILE_URL", raising=False)
    z, x, y = KNOWN_TILES[source]
    content = basemap_tiles.fetch_tiles(source, basemap_tiles.TileRange(z, x, x, y, y))[(x, y)]
    assert content is not None
    assert not basemap_tiles.is_empty(content, "transparent")
