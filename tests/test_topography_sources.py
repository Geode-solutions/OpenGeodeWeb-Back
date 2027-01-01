from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import io
import logging
import math
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, override

# Third party imports
import numpy as np
import numpy.typing as npt
import pytest
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import (
    topography_formats,
    topography_providers,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    download,
    fetch_heights,
    possible_providers,
)

if TYPE_CHECKING:
    from pathlib import Path

type Bounds = tuple[float, float, float, float]
type Heights = npt.NDArray[np.float64]
# Heights at Web Mercator coordinates: one x per column, one y per row
type Ground = Callable[[Heights, Heights], Heights]

TILE_PIXELS = 512
IGN_HOST = "data.geopf.fr"
AWS_HOST = "elevation-tiles-prod-eu.s3.eu-central-1.amazonaws.com"
# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

IGN = "ign_rge_alti"
AWS = "aws_terrain_tiles"
IGN_MISSING = -99999.0
IGN_CREDIT = "© IGN - RGE ALTI (2024), Licence Ouverte 2.0"
USGS_SRTM = "SRTM data courtesy of the U.S. Geological Survey"
GENERIC_CREDIT = (
    "Terrain Tiles, sources: https://github.com/tilezen/joerd/blob/master/docs/attribution.md"
)


def around(longitude: float, latitude: float, width: float, height: float) -> Bounds:
    """Web Mercator bounds of a size centred on a place."""
    x = EARTH_RADIUS * math.radians(longitude)
    y = EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))
    return (x - width / 2, y - height / 2, x + width / 2, y + height / 2)


def fetch_ign_or_aws(bounds: Bounds, max_side: int) -> topography_sources.HeightGrid:
    return fetch_heights(bounds, max_side, [IGN, AWS])


CHAMONIX = around(6.87, 45.92, 10_000.0, 5_000.0)
LONDON = around(-0.12, 51.5, 10_000.0, 5_000.0)


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.test", code, "", Message(), None)


def flat(height: float) -> Ground:
    return lambda xs, ys: np.full((ys.size, xs.size), height)


def sloping_from(bounds: Bounds) -> Ground:
    """Heights rising eastward and, ten times more, northward from the south-west corner."""
    return lambda xs, ys: (xs - bounds[0]) / 64 + 10 * (ys[:, None] - bounds[1]) / 64


def tiff(heights: Heights, dtype: str = "float32") -> bytes:
    output = io.BytesIO()
    Image.fromarray(heights.astype(dtype)).save(output, format="TIFF", compression="tiff_deflate")
    return output.getvalue()


def cell_centres(grid: topography_sources.HeightGrid) -> tuple[Heights, Heights]:
    x_min, y_min, x_max, y_max = grid.bounds_3857
    rows, columns = grid.heights.shape
    xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
    ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
    return xs, ys


@dataclass
class FakeServers:
    """Both height servers: each answers a ground, or raises its error."""

    ign: Ground | Exception = field(default_factory=lambda: http_error(503))
    aws: Ground | Exception = field(default_factory=lambda: http_error(503))
    # Header of a tile, and the error of the tiles that have one, by (z, x, y)
    sources: Callable[[int, int, int], str] = lambda _z, _x, _y: "srtm/N45E006.tif"
    tile_error: Callable[[int, int, int], Exception | None] = lambda _z, _x, _y: None
    ign_queries: list[dict[str, str]] = field(default_factory=list)
    tiles: list[tuple[int, int, int]] = field(default_factory=list)

    def get(self, url: str) -> tuple[bytes, str]:
        parts = urllib.parse.urlparse(url)
        assert parts.scheme == "https"
        if parts.netloc == IGN_HOST:
            return self._ign_answer(dict(urllib.parse.parse_qsl(parts.query))), ""
        assert parts.netloc == AWS_HOST
        folder, z, x, y = parts.path.removesuffix(".tif").strip("/").split("/")
        assert folder == "geotiff"
        return self._aws_answer(int(z), int(x), int(y))

    def _ign_answer(self, query: dict[str, str]) -> bytes:
        self.ign_queries.append(query)
        if isinstance(self.ign, Exception):
            raise self.ign
        x_min, y_min, x_max, y_max = map(float, query["BBOX"].split(","))
        columns, rows = int(query["WIDTH"]), int(query["HEIGHT"])
        xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
        ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
        return self.ign(xs, ys).astype("<f4").tobytes()

    def _aws_answer(self, z: int, x: int, y: int) -> tuple[bytes, str]:
        self.tiles.append((z, x, y))
        error = self.aws if isinstance(self.aws, Exception) else self.tile_error(z, x, y)
        if error is not None:
            raise error
        assert not isinstance(self.aws, Exception)
        pixel = pixel_size(z)
        xs = -HALF_WORLD + (x * TILE_PIXELS + np.arange(TILE_PIXELS) + 0.5) * pixel
        ys = HALF_WORLD - (y * TILE_PIXELS + np.arange(TILE_PIXELS) + 0.5) * pixel
        return tiff(self.aws(xs, ys)), self.sources(z, x, y)


def pixel_size(z: int) -> float:
    return 2 * HALF_WORLD / (TILE_PIXELS << z)


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> FakeServers:
    fake = FakeServers()
    monkeypatch.setattr(topography_sources, "download", fake.get)
    return fake


def two_tiles(z: int, cell: float) -> Bounds:
    """100 x 50 cells across the border between two tiles of zoom z, near London."""
    border = -HALF_WORLD + (1 << (z - 1)) * TILE_PIXELS * pixel_size(z)
    row = math.floor((HALF_WORLD - LONDON[1]) / (TILE_PIXELS * pixel_size(z)))
    y = HALF_WORLD - (row + 0.5) * TILE_PIXELS * pixel_size(z)
    return (border - 50 * cell, y - 25 * cell, border + 50 * cell, y + 25 * cell)


def four_tiles(z: int, cell: float) -> Bounds:
    """100 x 50 cells around a corner shared by four tiles of zoom z, near London."""
    x_min, _, x_max, _ = two_tiles(z, cell)
    row = math.floor((HALF_WORLD - LONDON[1]) / (TILE_PIXELS * pixel_size(z)))
    y = HALF_WORLD - row * TILE_PIXELS * pixel_size(z)
    return (x_min, y - 25 * cell, x_max, y + 25 * cell)


def test_ign_heights_inside_france(servers: FakeServers) -> None:
    servers.ign = sloping_from(CHAMONIX)
    grid = fetch_ign_or_aws(CHAMONIX, 100)

    assert grid.heights.shape == (50, 100)
    assert grid.heights.dtype == np.float64
    assert grid.bounds_3857 == pytest.approx(CHAMONIX)
    # North row first: the highest heights
    assert grid.heights[0, 0] > grid.heights[-1, 0]
    assert grid.heights == pytest.approx(servers.ign(*cell_centres(grid)), rel=1e-6)
    # 100 m of Web Mercator are shorter on the ground
    assert grid.spacing == pytest.approx(100 * math.cos(math.radians(45.92)), rel=1e-6)
    assert grid.source == "ign_rge_alti"
    assert grid.name == "IGN RGE ALTI"
    assert grid.attribution == IGN_CREDIT
    assert grid.height_reference == (
        "French national levelling (NGF-IGN69 in mainland France, local system elsewhere)"
    )
    assert servers.tiles == []

    (query,) = servers.ign_queries
    query.pop("BBOX")
    assert query == {
        "SERVICE": "WMS",
        "VERSION": "1.3.0",
        "REQUEST": "GetMap",
        "LAYERS": "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES",
        "STYLES": "normal",
        "CRS": "EPSG:3857",
        "WIDTH": "200",
        "HEIGHT": "100",
        "FORMAT": "image/x-bil;bits=32",
    }


def test_rows_repeated_by_the_server_give_no_steps(servers: FakeServers) -> None:
    def repeating(xs: Heights, ys: Heights) -> Heights:
        # The nearest row of a coarser grid: about one row in four repeats the one above
        source_rows = (np.arange(ys.size) * 0.73).astype(int)
        slope: Heights = 1000.0 + 8.0 * source_rows[:, None] + np.arange(xs.size)
        return slope

    servers.ign = repeating
    heights = fetch_ign_or_aws(CHAMONIX, 100).heights

    pixels = repeating(np.zeros(200), np.zeros(100))
    assert (np.diff(pixels, axis=0) == 0).all(axis=1).any()
    assert heights.shape == (50, 100)
    assert not (np.diff(heights, axis=0) == 0).any()
    for row, column in ((0, 0), (7, 31), (49, 99)):
        block = pixels[2 * row : 2 * row + 2, 2 * column : 2 * column + 2]
        assert heights[row, column] == block.mean()


@pytest.mark.parametrize("missing", [IGN_MISSING, math.nan])
def test_gap_in_ign_moves_everything_to_aws(servers: FakeServers, missing: float) -> None:
    def with_gap(xs: Heights, ys: Heights) -> Heights:
        heights = np.full((ys.size, xs.size), 1000.0)
        heights[:, :20] = missing
        return heights

    servers.ign = with_gap
    servers.aws = flat(7.0)
    grid = fetch_ign_or_aws(CHAMONIX, 100)

    assert len(servers.ign_queries) == 1
    assert grid.source == "aws_terrain_tiles"
    assert grid.name == "AWS Terrain Tiles"
    assert grid.height_reference == ("Mean sea level, reference depending on the source dataset")
    assert np.all(grid.heights == 7.0)


def test_gap_in_a_provider_moves_to_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    ign = dataclasses.replace(
        topography_providers.NATIONAL_PROVIDERS[0], status="verified", exportable=True
    )
    second = dataclasses.replace(
        ign,
        source="second",
        name="Second",
        url=lambda _bounds, columns, rows: f"https://second.test/{columns}/{rows}",
        attribution="Second credit",
        height_reference="Second reference",
    )
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (ign, second))
    hosts: list[str | None] = []

    def answer(url: str) -> tuple[bytes, str]:
        hosts.append(urllib.parse.urlparse(url).hostname)
        height = IGN_MISSING if hosts[-1] == IGN_HOST else 7.0
        return np.full((100, 200), height, "<f4").tobytes(), ""

    monkeypatch.setattr(topography_sources, "download", answer)
    grid = fetch_heights(CHAMONIX, 100, ["second", "ign_rge_alti"])

    assert hosts == [IGN_HOST, "second.test"]
    assert np.all(grid.heights == 7.0)
    assert (grid.source, grid.name) == ("second", "Second")
    assert (grid.attribution, grid.height_reference) == ("Second credit", "Second reference")


@pytest.mark.parametrize(
    "failure", [http_error(503), TimeoutError(), lambda _xs, _ys: np.zeros((2, 2))]
)
def test_ign_failure_falls_back_to_aws(servers: FakeServers, failure: Exception | Ground) -> None:
    servers.ign = failure
    servers.aws = flat(7.0)
    grid = fetch_ign_or_aws(CHAMONIX, 100)

    assert len(servers.ign_queries) == 1
    assert grid.source == "aws_terrain_tiles"
    assert np.all(grid.heights == 7.0)


def test_ign_error_is_closed_and_logged_with_its_code(
    servers: FakeServers, caplog: pytest.LogCaptureFixture
) -> None:
    body = io.BytesIO(b"maintenance")
    servers.ign = urllib.error.HTTPError("https://example.test", 503, "", Message(), body)
    servers.aws = flat(7.0)
    with caplog.at_level(logging.WARNING):
        fetch_ign_or_aws(CHAMONIX, 100)

    assert body.closed
    assert "IGN RGE ALTI failed (HTTP 503)" in caplog.text


@pytest.fixture
def hanging_host(servers: FakeServers, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The hosts put in the list do not answer before the end of the test."""
    hosts: list[str] = []
    released = threading.Event()

    def get(url: str) -> tuple[bytes, str]:
        if urllib.parse.urlparse(url).hostname in hosts:
            released.wait(5)
        return servers.get(url)

    monkeypatch.setattr(topography_sources, "download", get)
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 1)
    yield hosts
    released.set()


def test_hanging_ign_leaves_time_to_aws(servers: FakeServers, hanging_host: list[str]) -> None:
    hanging_host.append(IGN_HOST)
    servers.ign = flat(1.0)
    servers.aws = flat(7.0)
    start = time.monotonic()
    grid = fetch_ign_or_aws(CHAMONIX, 100)

    assert time.monotonic() - start < 1
    assert grid.source == "aws_terrain_tiles"
    assert np.all(grid.heights == 7.0)


def test_hanging_servers_fail_at_the_deadline(
    servers: FakeServers, hanging_host: list[str]
) -> None:
    hanging_host += [IGN_HOST, AWS_HOST]
    servers.aws = flat(7.0)
    start = time.monotonic()
    with pytest.raises(TopographyFailedError):
        fetch_ign_or_aws(CHAMONIX, 100)
    # One deadline for both, and the requests still running are not waited for
    assert 0.9 < time.monotonic() - start < 2


@pytest.mark.parametrize(
    "bounds",
    [
        LONDON,
        # Across the western side of the box of mainland France
        around(-5.5, 47.0, 10_000.0, 5_000.0),
    ],
)
def test_outside_france_ign_is_not_asked(servers: FakeServers, bounds: Bounds) -> None:
    servers.ign = flat(1.0)
    servers.aws = flat(7.0)
    assert fetch_ign_or_aws(bounds, 100).source == "aws_terrain_tiles"
    assert servers.ign_queries == []


@pytest.mark.parametrize(
    ("longitude", "latitude"),
    [
        (9.2, 42.2),
        (-61.5, 16.2),
        (-61.0, 14.6),
        (-53.0, 4.0),
        (55.5, -21.1),
        (45.15, -12.8),
        (-56.3, 46.9),
    ],
)
def test_every_french_territory_asks_the_ign(
    servers: FakeServers, longitude: float, latitude: float
) -> None:
    servers.ign = flat(1.0)
    grid = fetch_ign_or_aws(around(longitude, latitude, 1_000.0, 1_000.0), 10)
    assert grid.source == "ign_rge_alti"


def test_aws_resampling_across_tiles(servers: FakeServers) -> None:
    # Cells of 1.5 pixels of zoom 12: most samples fall between pixel centres
    bounds = four_tiles(12, 1.5 * pixel_size(12))
    pixel = pixel_size(12)

    def slope(xs: Heights, ys: Heights) -> Heights:
        # Halves and quarters of a metre per pixel: exact in float32
        return (xs - bounds[0]) / pixel / 2 + (ys[:, None] - bounds[1]) / pixel / 4

    def rounded_slope(xs: Heights, ys: Heights) -> Heights:
        return np.round(slope(xs, ys) * 64) / 64

    servers.aws = rounded_slope
    grid = fetch_ign_or_aws(bounds, 100)

    assert {z for z, _, _ in servers.tiles} == {12}
    assert len(servers.tiles) == 4
    assert np.abs(grid.heights - slope(*cell_centres(grid))).max() < 1e-6


def test_a_missing_tile_leaves_a_hole(servers: FakeServers) -> None:
    west_tile = (1 << 11) - 1
    servers.aws = flat(7.0)
    servers.tile_error = lambda _z, x, _y: http_error(404) if x == west_tile else None
    heights = fetch_ign_or_aws(two_tiles(12, 1.5 * pixel_size(12)), 100).heights

    assert np.all(np.isnan(heights[:, :50]))
    assert np.all(heights[:, 51:] == 7.0)


@pytest.mark.parametrize(("dtype", "nodata"), [("int32", -32768.0), ("float32", -3.4e38)])
def test_a_missing_pixel_is_not_interpolated(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, dtype: str, nodata: float
) -> None:
    def checkered(_url: str) -> tuple[bytes, str]:
        heights = np.full((TILE_PIXELS, TILE_PIXELS), 7.0)
        heights[::8, ::8] = nodata
        return tiff(heights, dtype), ""

    monkeypatch.setattr(topography_sources, "download", checkered)
    heights = fetch_ign_or_aws(two_tiles(12, 1.5 * pixel_size(12)), 100).heights

    assert servers.tiles == []
    assert 0 < np.isnan(heights).sum() < heights.size
    assert np.all(heights[~np.isnan(heights)] == 7.0)


@pytest.mark.parametrize(
    ("cell", "zoom"),
    [
        (pixel_size(10) * 1.01, 10),
        (pixel_size(10) * 0.99, 11),
        (pixel_size(13) * 0.99, 13),
        (0.1, 13),
        (pixel_size(0) * 1.5, 0),
    ],
)
def test_aws_zoom_never_above_13(servers: FakeServers, cell: float, zoom: int) -> None:
    servers.aws = flat(7.0)
    x, y = LONDON[0], LONDON[1]
    grid = fetch_ign_or_aws((x - 5 * cell, y - 5 * cell, x + 5 * cell, y + 5 * cell), 10)
    assert {z for z, _, _ in servers.tiles} == {zoom}
    assert np.nanmax(grid.heights) == 7.0


def test_aws_credits_follow_the_header(servers: FakeServers) -> None:
    west_tile = (1 << 11) - 1
    servers.aws = flat(7.0)
    servers.sources = lambda _z, x, _y: (
        "uk_lidar/a.tif, srtm/N51W001.tif, uk_lidar/b.tif"
        if x == west_tile
        else "srtm/N51E000.tif, ned/ned19_a.tif, ned13/b.tif"
    )
    grid = fetch_ign_or_aws(two_tiles(12, 1.5 * pixel_size(12)), 100)
    # Both NED folders hold the same dataset
    assert grid.attribution == (
        "© Environment Agency copyright and/or database right 2015. All rights reserved."
        f" | {USGS_SRTM} | 3DEP data courtesy of the U.S. Geological Survey"
    )


@pytest.mark.parametrize(
    ("header", "credit"),
    [
        ("", GENERIC_CREDIT),
        ("moon/a.tif", GENERIC_CREDIT),
        ("moon/a.tif, srtm/b.tif, mars/c.tif", f"{GENERIC_CREDIT} | {USGS_SRTM}"),
    ],
)
def test_unknown_dataset_gets_the_generic_credit(
    servers: FakeServers, header: str, credit: str
) -> None:
    servers.aws = flat(7.0)
    servers.sources = lambda _z, _x, _y: header
    assert fetch_ign_or_aws(LONDON, 100).attribution == credit


@pytest.mark.parametrize("error", [http_error(403), http_error(503), TimeoutError()])
def test_aws_failure_raises(servers: FakeServers, error: Exception) -> None:
    servers.aws = error
    with pytest.raises(TopographyFailedError):
        fetch_ign_or_aws(LONDON, 100)


@pytest.mark.parametrize("body", [b"<html>maintenance</html>", tiff(np.zeros((4, 4)))])
def test_an_answer_that_is_not_a_tile_raises(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr(topography_sources, "download", lambda _url: (body, ""))
    with pytest.raises(TopographyFailedError):
        fetch_ign_or_aws(LONDON, 100)


def test_no_height_raises(servers: FakeServers) -> None:
    servers.aws = http_error(404)
    with pytest.raises(NoTopographyError):
        fetch_ign_or_aws(LONDON, 100)


@pytest.mark.parametrize(
    ("width", "height", "shape"),
    [
        (10_000.0, 5_000.0, (50, 100)),
        (5_000.0, 10_000.0, (100, 50)),
        (10_000.0, 10.0, (2, 100)),
        # Neither side is a whole number of cells once the other is
        (10_000.0, 3_340.0, (33, 100)),
        (10_000.0, 3_360.0, (34, 100)),
        # A few metres
        (4.0, 3.0, (75, 100)),
    ],
)
def test_grid_shape(
    servers: FakeServers, width: float, height: float, shape: tuple[int, int]
) -> None:
    servers.aws = flat(7.0)
    asked = around(-0.12, 51.5, width, height)
    grid = fetch_ign_or_aws(asked, 100)

    assert grid.heights.shape == shape
    x_min, y_min, x_max, y_max = grid.bounds_3857
    # Square cells covering the whole area, around the same centre
    assert (x_max - x_min) / shape[1] == pytest.approx((y_max - y_min) / shape[0])
    tolerance = 1e-6
    assert x_min <= asked[0] + tolerance
    assert y_min <= asked[1] + tolerance
    assert x_max >= asked[2] - tolerance
    assert y_max >= asked[3] - tolerance
    assert x_min + x_max == pytest.approx(asked[0] + asked[2])
    assert y_min + y_max == pytest.approx(asked[1] + asked[3])


@contextlib.contextmanager
def local_server(
    received: list[Message], path: str = "", location: str | None = None
) -> Iterator[str]:
    """The address of a server keeping the headers it gets, redirecting path to location."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(self.headers)
            if location is not None and self.path == path:
                self.send_response(302)
                self.send_header("Location", location)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("x-amz-meta-x-imagery-sources", "srtm/a.tif")
            self.end_headers()
            self.wfile.write(b"body")

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_a_request_only_names_the_application() -> None:
    received: list[Message] = []
    with local_server(received) as address:
        assert download(f"{address}/") == (b"body", "srtm/a.tif")

    (headers,) = received
    assert headers["User-Agent"] == USER_AGENT
    assert {name.lower() for name in headers} == {
        "host",
        "user-agent",
        "accept-encoding",
        "connection",
    }


def test_a_redirect_to_another_host_is_refused() -> None:
    received: list[Message] = []
    elsewhere: list[Message] = []
    with (
        local_server(elsewhere) as other,
        local_server(received, "/area", f"{other}/area") as address,
        pytest.raises(urllib.error.HTTPError) as raised,
    ):
        download(f"{address}/area")
    raised.value.close()

    assert raised.value.code == 302
    assert len(received) == 1
    assert elsewhere == []


def test_a_redirect_within_the_host_is_followed() -> None:
    received: list[Message] = []
    with local_server(received, "/area", "/moved") as address:
        assert download(f"{address}/area") == (b"body", "srtm/a.tif")
    assert len(received) == 2


def geotiff(
    heights: Heights,
    order: str = "<",
    empty: Collection[int] = (),
    nodata: str | None = None,
    bands: Sequence[int] = (32,),
) -> bytes:
    """A tiled GeoTIFF of floats of a number of bits, the same heights in each band.

    The empty tiles are left without data, as ArcGIS writes them.
    """
    side = 64
    rows, columns = heights.shape
    shape = (-(-rows // side) * side, -(-columns // side) * side, len(bands))
    padded = np.zeros(shape, f"{order}f{bands[0] // 8}")
    padded[:rows, :columns] = heights[:, :, None]
    tiles = [
        padded[top : top + side, left : left + side].tobytes()
        for top in range(0, shape[0], side)
        for left in range(0, shape[1], side)
    ]
    sizes = [0 if index in empty else len(tile) for index, tile in enumerate(tiles)]
    starts = [8 + sum(sizes[:index]) if size else 0 for index, size in enumerate(sizes)]
    # (tag, type, values): H is a short, I a long, d a double and s a text
    tags: list[tuple[int, str, Sequence[float] | bytes]] = [
        (256, "I", [columns]),
        (257, "I", [rows]),
        (258, "H", bands),
        (259, "H", [1]),  # not compressed
        (262, "H", [1]),
        (277, "H", [len(bands)]),
        (322, "I", [side]),
        (323, "I", [side]),
        (324, "I", starts),
        (325, "I", sizes),
        (339, "H", [3] * len(bands)),  # floating point
        (33550, "d", [10.0, 10.0, 0.0]),
        (33922, "d", [0.0, 0.0, 0.0, 500_000.0, 6_000_000.0, 0.0]),
    ]
    if nodata is not None:
        tags.append((42113, "s", nodata.encode() + b"\0"))
    body = b"".join(tile for tile, size in zip(tiles, sizes, strict=True) if size)
    directory = 8 + len(body)
    after = directory + 2 + 12 * len(tags) + 4
    entries, values = b"", b""
    for tag, kind, content in tags:
        count = len(content)
        packed = (
            content
            if isinstance(content, bytes)
            else struct.pack(f"{order}{count}{kind}", *content)
        )
        if len(packed) > 4:
            place = struct.pack(f"{order}I", after + len(values))
            values += packed
        else:
            place = packed.ljust(4, b"\0")
        tiff_type = {"s": 2, "H": 3, "I": 4, "d": 12}[kind]
        entries += struct.pack(f"{order}HHI", tag, tiff_type, count) + place
    signature = b"II*\0" if order == "<" else b"MM\0*"
    return (
        signature
        + struct.pack(f"{order}I", directory)
        + body
        + struct.pack(f"{order}H", len(tags))
        + entries
        + bytes(4)
        + values
    )


def arcgrid(heights: Heights, size: str = "cellsize 10.0", nodata: str = "") -> bytes:
    rows, columns = heights.shape
    header = f"ncols {columns}\nnrows {rows}\nxllcorner 1.5\nyllcorner -2.0\n{size}\n{nodata}"
    lines = (" ".join(f"{height:.3f}" for height in row) for row in heights)
    return (header + "\n".join(lines) + "\n").encode()


XML_ERROR = (
    b'<?xml version="1.0"?><ServiceExceptionReport>msWCSGetCoverage()</ServiceExceptionReport>'
)

WCS = {"SERVICE": "WCS", "VERSION": "1.0.0", "REQUEST": "GetCoverage", "CRS": "EPSG:3857"}
IMAGE_SERVER = {
    "bboxSR": "3857",
    "imageSR": "3857",
    "format": "tiff",
    "pixelType": "F32",
    "interpolation": "RSP_BilinearInterpolation",
    "noData": "-9999",
    "noDataInterpretation": "esriNoDataMatchAny",
    "f": "image",
}


@dataclass(frozen=True)
class Service:
    """What a request to a national service must be, and a place it covers."""

    source: str
    place: tuple[float, float]
    address: str
    query: dict[str, str]
    # Cells asked around the 50 x 50 ones of the area
    border: int = 0


SERVICES = [
    Service(
        "kartverket_nhm",
        (8.3, 61.6),
        "https://hoydedata.no/arcgis/rest/services/NHM_DTM_25833/ImageServer/exportImage",
        IMAGE_SERVER,
    ),
    Service(
        "ign_es_mdt",
        (-3.95, 40.78),
        "https://servicios.idee.es/wcs-inspire/mdt",
        WCS | {"COVERAGE": "Elevacion4258_5", "FORMAT": "ArcGrid"},
    ),
    Service(
        "ahn_dtm",
        (5.95, 52.07),
        "https://service.pdok.nl/rws/ahn/wcs/v1_0",
        WCS | {"COVERAGE": "dtm_05m", "FORMAT": "image/tiff"},
    ),
    Service(
        "ea_lidar_dtm",
        (-2.0, 53.4),
        "https://environment.data.gov.uk/spatialdata/"
        "lidar-composite-digital-terrain-model-dtm-1m/wcs",
        WCS
        | {
            "COVERAGE": "13787b9a-26a4-4775-8523-806d13af58fc:Lidar_Composite_Elevation_DTM_1m",
            "FORMAT": "image/tiff",
        },
        border=7,
    ),
    Service(
        "dhmv_dtm",
        (3.8, 50.8),
        "https://geo.api.vlaanderen.be/DHMV/wcs",
        WCS | {"COVERAGE": "DHMVII_DTM_1m", "FORMAT": "GeoTIFF"},
    ),
    Service(
        "cuzk_dmr5g",
        (15.74, 50.74),
        "https://ags.cuzk.cz/arcgis2/rest/services/dmr5g/ImageServer/exportImage",
        IMAGE_SERVER,
    ),
    Service(
        "maaamet_dtm",
        (26.9, 57.8),
        "https://teenus.maaamet.ee/ows/wcs-dtm",
        WCS | {"COVERAGE": "dtm-1", "FORMAT": "image/tiff"},
    ),
    Service(
        "gugik_nmt",
        (20.0, 49.3),
        "https://mapy.geoportal.gov.pl/wss/service/PZGIK/NMT/GRID1/WCS/"
        "DigitalTerrainModelFormatTIFF",
        WCS | {"COVERAGE": "DTM_PL-KRON86-NH_TIFF", "FORMAT": "image/tiff"},
    ),
    Service(
        "nrw_dgm",
        (8.5, 51.2),
        "https://www.wcs.nrw.de/geobasis/wcs_nw_dgm",
        WCS | {"COVERAGE": "nw_dgm", "FORMAT": "image/tiff"},
    ),
    Service(
        "brandenburg_dgm1",
        (13.9, 52.8),
        "https://inspire.brandenburg.de/services/el_dgm1_wcs",
        WCS | {"COVERAGE": "el_elevationgridcoverage", "FORMAT": "image/tiff"},
    ),
    Service(
        "mv_dgm",
        (13.4, 53.5),
        "https://www.geodaten-mv.de/dienste/dgm_wcs",
        WCS | {"COVERAGE": "mv_dgm", "FORMAT": "image/tiff"},
    ),
    Service(
        "ingv_tinitaly",
        (11.0, 44.1),
        "https://tinitaly.pi.ingv.it/TINItaly_1_1/wcs",
        WCS | {"COVERAGE": "TINItaly_1_1:tinitaly_dem", "FORMAT": "GeoTIFF"},
        border=7,
    ),
]


def place_of(source: str, side: float = 4_000.0) -> Bounds:
    """An area of a source, its side in metres on the ground."""
    (longitude, latitude) = next(item.place for item in SERVICES if item.source == source)
    stretched = side / math.cos(math.radians(latitude))
    return around(longitude, latitude, stretched, stretched)


def grid_asked(url: str) -> tuple[Bounds, int, int]:
    """The bounds, the rows and the columns of a request of either protocol."""
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    x_min, y_min, x_max, y_max = map(float, (query.get("BBOX") or query["bbox"]).split(","))
    columns, rows = map(int, query["size"].split(",")) if "size" in query else (0, 0)
    return (
        (x_min, y_min, x_max, y_max),
        rows or int(query["HEIGHT"]),
        columns or int(query["WIDTH"]),
    )


@pytest.fixture
def answering(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[str], bytes]], list[str]]:
    """Makes every server answer a body, and returns the addresses asked."""

    def install(body: Callable[[str], bytes]) -> list[str]:
        asked: list[str] = []

        def get(url: str) -> tuple[bytes, str]:
            asked.append(url)
            return body(url), ""

        monkeypatch.setattr(topography_sources, "download", get)
        return asked

    return install


type Answering = Callable[[Callable[[str], bytes]], list[str]]


def slope(rows: int, columns: int) -> Heights:
    """Different rows and columns, exact in float32 and in text."""
    return 100.0 + np.arange(rows)[:, None] * 2.0 + np.arange(columns) * 0.5


def test_every_provider_is_tested() -> None:
    sources = [provider.source for provider in topography_providers.NATIONAL_PROVIDERS]
    assert sources == [IGN, *(service.source for service in SERVICES)]


@pytest.mark.parametrize("service", SERVICES, ids=lambda service: service.source)
def test_each_provider_builds_its_request(service: Service, answering: Answering) -> None:
    encode = arcgrid if service.query.get("FORMAT") == "ArcGrid" else geotiff
    asked = answering(lambda url: encode(slope(*grid_asked(url)[1:])))
    bounds = place_of(service.source)
    grid = fetch_heights(bounds, 50, [service.source])

    (url,) = asked
    parts = urllib.parse.urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == service.address
    query = dict(urllib.parse.parse_qsl(parts.query))
    assert query.items() >= service.query.items()
    area, rows, columns = grid_asked(url)
    border = service.border * (bounds[2] - bounds[0]) / 50
    x_min, y_min, x_max, y_max = bounds
    assert area == pytest.approx((x_min - border, y_min - border, x_max + border, y_max + border))
    side = 2 * (50 + 2 * service.border)
    assert (rows, columns) == (side, side)
    assert set(query) - set(service.query) in ({"BBOX", "WIDTH", "HEIGHT"}, {"bbox", "size"})
    assert grid.source == service.source
    # The north row first, two pixels averaged per cell
    inside = slice(2 * service.border, side - 2 * service.border)
    pixels = slope(side, side)[inside, inside]
    assert np.array_equal(grid.heights, pixels.reshape(50, 2, 50, 2).mean(axis=(1, 3)))


@pytest.mark.parametrize("source", ["ea_lidar_dtm", "ingv_tinitaly"])
def test_borders_left_empty_by_the_server_are_not_gaps(answering: Answering, source: str) -> None:
    def without_borders(url: str) -> bytes:
        rows, columns = grid_asked(url)[1:]
        heights = np.full((rows, columns), -9999.0)
        edge = rows * 8 // 100
        heights[edge:-edge, edge:-edge] = slope(rows, columns)[edge:-edge, edge:-edge]
        return geotiff(heights, nodata="-9999")

    asked = answering(without_borders)
    assert fetch_heights(place_of(source), 50, [source]).source == source
    assert len(asked) == 1


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(geotiff(slope(70, 90)), id="little-endian TIFF"),
        pytest.param(geotiff(slope(70, 90), order=">"), id="big-endian TIFF"),
        pytest.param(geotiff(slope(70, 90), bands=[64]), id="TIFF of float64"),
        pytest.param(arcgrid(slope(70, 90)), id="ArcGrid with cellsize"),
        pytest.param(arcgrid(slope(70, 90), "dx 10.0\ndy 9.5"), id="ArcGrid with dx and dy"),
        pytest.param(slope(70, 90).astype("<f4").tobytes(), id="BIL"),
    ],
)
def test_each_body_format_is_decoded(body: bytes) -> None:
    if body.startswith((b"II", b"MM")):
        decode = topography_formats.decode_tiff
    elif body.startswith(b"ncols"):
        decode = topography_formats.decode_arcgrid
    else:
        decode = topography_formats.decode_bil
    assert np.array_equal(decode(body, 70, 90), slope(70, 90))
    # Another size than the one asked
    with pytest.raises(topography_formats.NotHeightsError):
        decode(body, 90, 71)


@pytest.mark.parametrize(
    ("source", "value", "nodata"),
    [
        ("ahn_dtm", 3.4028234663852886e38, None),
        ("ahn_dtm", 3.4028234663852886e38, "3.4028234663852886e+38"),
        ("ea_lidar_dtm", -3.4028234663852886e38, "-3.4028234663852886e+38"),
        ("dhmv_dtm", -9999.0, "-9999"),
        ("cuzk_dmr5g", -9999.0, None),
        ("nrw_dgm", -9999.0, None),
        ("brandenburg_dgm1", -9999.0, None),
        ("ingv_tinitaly", -9999.0, None),
        ("kartverket_nhm", -9999.0, None),
        ("ign_es_mdt", -9999.0, None),
        ("ign_es_mdt", -32768.0, "-32768"),
        ("maaamet_dtm", -9999.0, None),
        ("maaamet_dtm", math.nan, None),
        # Written over the foreign land, without a tag
        ("gugik_nmt", 0.0, None),
        ("mv_dgm", 0.0, None),
        ("ign_es_mdt", 0.0, None),
        ("maaamet_dtm", 0.0, None),
    ],
)
def test_no_data_values_are_gaps(
    answering: Answering, source: str, value: float, nodata: str | None
) -> None:
    def across_a_border(url: str) -> bytes:
        heights = slope(*grid_asked(url)[1:])
        heights[:, :40] = value
        if source == "ign_es_mdt":
            return arcgrid(heights, nodata="" if nodata is None else f"NODATA_value {nodata}\n")
        return geotiff(heights, nodata=nodata)

    asked = answering(across_a_border)
    with pytest.raises(NoTopographyError):
        fetch_heights(place_of(source), 50, [source])
    assert len(asked) == 1


def test_the_sea_at_zero_is_a_height(answering: Answering) -> None:
    # Norway tags the cells without data, and writes the sea as 0
    answering(lambda url: geotiff(np.zeros(grid_asked(url)[1:]), nodata="-9999"))
    grid = fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"])
    assert np.all(grid.heights == 0.0)


def test_low_ground_is_a_height(answering: Answering) -> None:
    # The shore of the Dead Sea is the lowest
    answering(lambda url: geotiff(np.full(grid_asked(url)[1:], -430.0)))
    assert np.all(fetch_heights(place_of("nrw_dgm"), 50, ["nrw_dgm"]).heights == -430.0)


def test_aws_keeps_the_sea_bed(servers: FakeServers) -> None:
    servers.aws = flat(-5_000.0)
    assert np.all(fetch_heights(LONDON, 10, [AWS]).heights == -5_000.0)


def heights_with(
    answering: Answering, gap: Callable[[Heights], None], source: str = "ahn_dtm"
) -> Heights:
    """The 50 x 50 heights of a source whose 100 x 100 pixels were changed by gap."""

    def answer(url: str) -> bytes:
        pixels = slope(*grid_asked(url)[1:])
        gap(pixels)
        return geotiff(pixels)

    answering(answer)
    return fetch_heights(place_of(source), 50, [source]).heights


def missing_cells(heights: Heights) -> list[list[int]]:
    cells: list[list[int]] = np.argwhere(np.isnan(heights)).tolist()
    return cells


def test_a_small_hole_inside_is_kept(answering: Answering) -> None:
    def hole(pixels: Heights) -> None:
        pixels[40:44, 60:62] = -9999.0

    heights = heights_with(answering, hole)
    assert missing_cells(heights) == [[20, 30], [21, 30]]
    whole = heights_with(answering, lambda _pixels: None)
    assert np.array_equal(heights[~np.isnan(heights)], whole[~np.isnan(heights)])


@pytest.mark.parametrize(("row", "column"), [(0, 25), (49, 25), (25, 0), (25, 49)])
def test_a_missing_cell_on_the_edge_moves_to_the_next(
    answering: Answering, row: int, column: int
) -> None:
    def hole(pixels: Heights) -> None:
        pixels[2 * row : 2 * row + 2, 2 * column : 2 * column + 2] = -9999.0

    with pytest.raises(NoTopographyError):
        heights_with(answering, hole)


def test_more_than_a_hundredth_missing_moves_to_the_next(answering: Answering) -> None:
    def missing(cells: int) -> Callable[[Heights], None]:
        def hole(pixels: Heights) -> None:
            pixels[20:22, 10 : 10 + 2 * min(cells, 25)] = -9999.0
            pixels[30:32, 10 : 10 + 2 * (cells - min(cells, 25))] = -9999.0

        return hole

    # 2500 cells
    assert np.isnan(heights_with(answering, missing(25))).sum() == 25
    with pytest.raises(NoTopographyError):
        heights_with(answering, missing(26))


def test_a_cell_needs_half_of_its_pixels(answering: Answering) -> None:
    def hole(pixels: Heights) -> None:
        pixels[40, 60:62] = -9999.0  # half of a cell
        pixels[50, 70:72] = -9999.0  # three quarters of another
        pixels[51, 70] = -9999.0

    heights = heights_with(answering, hole)
    assert heights[20, 30] == slope(100, 100)[41, 60:62].mean()
    assert missing_cells(heights) == [[25, 35]]


def test_empty_tiff_tile_is_a_gap(answering: Answering) -> None:
    # Not tagged: read as zeros otherwise, a cliff at the border
    asked = answering(lambda url: geotiff(slope(*grid_asked(url)[1:]), empty={2}))
    with pytest.raises(NoTopographyError):
        fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"])
    assert len(asked) == 1
    assert np.isnan(topography_formats.decode_tiff(geotiff(slope(4, 4), empty={0}), 4, 4)).all()


@pytest.mark.parametrize(
    "body",
    [
        XML_ERROR,
        b"",
        b"<html>maintenance</html>",
        b"II*\0 but nothing else",
        geotiff(slope(100, 100))[:5_000],
        geotiff(slope(99, 100)),
        geotiff(slope(100, 100), bands=[32, 32]),
    ],
)
@pytest.mark.parametrize("source", ["ahn_dtm", "ign_es_mdt"])
def test_xml_error_is_a_failure(
    answering: Answering, caplog: pytest.LogCaptureFixture, source: str, body: bytes
) -> None:
    answering(lambda _url: body)
    with caplog.at_level(logging.WARNING), pytest.raises(TopographyFailedError):
        fetch_heights(place_of(source), 50, [source])
    assert "failed (not a height grid)" in caplog.text


@pytest.mark.parametrize(
    "body", [geotiff(slope(4, 4)), geotiff(slope(100, 100))[:5_000], XML_ERROR]
)
def test_reading_a_tiff_leaves_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: bytes
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with contextlib.suppress(topography_formats.NotHeightsError):
        topography_formats.decode_tiff(body, 4, 4)
    assert list(tmp_path.iterdir()) == []


def test_a_tiff_of_two_bands_moves_to_the_next(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers.aws = flat(7.0)

    def get(url: str) -> tuple[bytes, str]:
        if AWS_HOST in url:
            return servers.get(url)
        return geotiff(slope(*grid_asked(url)[1:]), bands=[32, 32]), ""

    monkeypatch.setattr(topography_sources, "download", get)
    assert fetch_heights(place_of("ahn_dtm"), 50, ["ahn_dtm", AWS]).source == AWS


@pytest.mark.filterwarnings("ignore::UserWarning")  # of Pillow, on the damaged tags
def test_a_damaged_tiff_is_never_another_error() -> None:
    body = geotiff(slope(64, 64))
    random = np.random.default_rng(0)
    # The directory and its values: the heights themselves may hold anything
    for place in range(8 + 64 * 64 * 4, len(body), 5):
        damaged = bytearray(body)
        damaged[place] = int(random.integers(256))
        with contextlib.suppress(topography_formats.NotHeightsError):
            assert topography_formats.decode_tiff(bytes(damaged), 64, 64).shape == (64, 64)


def test_tiffs_read_at_once_are_not_mixed() -> None:
    grids = [slope(64, 64) + 1_000.0 * index for index in range(16)]
    bodies = [geotiff(grid) for grid in grids]
    with ThreadPoolExecutor(8) as pool:
        read = list(pool.map(lambda body: topography_formats.decode_tiff(body, 64, 64), bodies))
    assert all(np.array_equal(*pair) for pair in zip(read, grids, strict=True))


@pytest.mark.parametrize("source", ["nrw_dgm", "brandenburg_dgm1", "mv_dgm", "gugik_nmt"])
def test_too_large_area_skips_the_provider(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    servers.aws = flat(7.0)
    hosts: list[str | None] = []

    def get(url: str) -> tuple[bytes, str]:
        hosts.append(urllib.parse.urlsplit(url).hostname)
        if hosts[-1] == AWS_HOST:
            return servers.get(url)
        return geotiff(slope(*grid_asked(url)[1:])), ""

    monkeypatch.setattr(topography_sources, "download", get)
    large, small = place_of(source, 21_000.0), place_of(source, 19_000.0)
    assert fetch_heights(large, 128, [source, AWS]).source == AWS
    assert set(hosts) == {AWS_HOST}
    assert source not in [provider.source for provider in possible_providers(large)]
    assert fetch_heights(small, 128, [source, AWS]).source == source
    assert source in [provider.source for provider in possible_providers(small)]


def test_poland_is_asked_by_blocks(answering: Answering) -> None:
    # About 12 x 7 km on the ground
    x_min, y_min, x_max, y_max = place_of("gugik_nmt", 12_000.0)
    bounds = (x_min, y_min, x_max, y_min + (y_max - y_min) * 7 / 12)
    ground = sloping_from(bounds)

    def answer(url: str) -> bytes:
        (left, bottom, right, top), rows, columns = grid_asked(url)
        xs = left + (np.arange(columns) + 0.5) * (right - left) / columns
        ys = top - (np.arange(rows) + 0.5) * (top - bottom) / rows
        return geotiff(ground(xs, ys) + 1.0)

    asked = answering(answer)
    grid = fetch_heights(bounds, 120, ["gugik_nmt"])

    assert len(asked) == 6
    on_the_ground = math.cos(math.radians(49.3))
    for left, bottom, right, top in (grid_asked(url)[0] for url in asked):
        assert (right - left) * on_the_ground <= 5_001
        assert (top - bottom) * on_the_ground <= 5_001
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 1.0, rel=1e-5)


def test_only_the_edge_of_the_whole_grid_counts_between_blocks(answering: Answering) -> None:
    def zeros_on_the_join(url: str) -> bytes:
        # The western blocks lack their last column, which is inside the grid
        bounds, rows, columns = grid_asked(url)
        pixels = slope(rows, columns)
        if bounds[0] < place_of("gugik_nmt", 0.0)[0] - 1:
            pixels[20:24, -2:] = 0.0
        return geotiff(pixels)

    asked = answering(zeros_on_the_join)
    heights = fetch_heights(place_of("gugik_nmt", 9_999.0), 128, ["gugik_nmt"]).heights
    assert len(asked) == 4
    assert missing_cells(heights) == [[10, 63], [11, 63], [74, 63], [75, 63]]


def test_a_block_without_heights_moves_to_the_next(answering: Answering) -> None:
    def answer(url: str) -> bytes:
        bounds, rows, columns = grid_asked(url)
        centre = place_of("gugik_nmt", 0.0)
        north_east = bounds[0] >= centre[0] - 1 and bounds[1] >= centre[1] - 1
        return geotiff(np.zeros((rows, columns)) if north_east else slope(rows, columns))

    answering(answer)
    with pytest.raises(NoTopographyError):
        fetch_heights(place_of("gugik_nmt", 9_999.0), 128, ["gugik_nmt"])


def test_only_agreed_sources_are_contacted(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts: list[str | None] = []

    def failing(url: str) -> tuple[bytes, str]:
        hosts.append(urllib.parse.urlsplit(url).hostname)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", failing)
    # In the boxes of France, the Netherlands, Flanders and North Rhine-Westphalia
    limburg = around(5.9, 50.85, 4_000.0, 4_000.0)
    possible = [provider.source for provider in possible_providers(limburg)]
    assert possible == [IGN, "ahn_dtm", "dhmv_dtm", "nrw_dgm", AWS]
    for source, host in ((IGN, IGN_HOST), ("ahn_dtm", "service.pdok.nl"), (AWS, AWS_HOST)):
        hosts.clear()
        with pytest.raises(TopographyFailedError):
            fetch_heights(limburg, 10, [source])
        assert set(hosts) == {host}
    assert servers.tiles == []


def test_no_agreed_source_in_the_area(answering: Answering) -> None:
    asked = answering(lambda _url: b"")
    with pytest.raises(NoTopographyError):
        fetch_heights(LONDON, 10, [IGN, "unknown"])
    assert asked == []


def test_a_failure_is_not_taken_for_an_area_without_heights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Netherlands fail, Flanders answers a gap: the area may have heights
    def get(url: str) -> tuple[bytes, str]:
        if "pdok" in url:
            raise TimeoutError
        return geotiff(np.full(grid_asked(url)[1:], -9999.0)), ""

    monkeypatch.setattr(topography_sources, "download", get)
    with pytest.raises(TopographyFailedError, match="AHN"):
        fetch_heights(around(5.0, 51.3, 4_000.0, 4_000.0), 10, ["ahn_dtm", "dhmv_dtm"])


def test_after_the_national_deadline_only_aws_is_asked(
    servers: FakeServers, hanging_host: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    servers.aws = flat(7.0)
    hanging_host.append("service.pdok.nl")
    hosts: list[str | None] = []
    answer = topography_sources.download

    def get(url: str) -> tuple[bytes, str]:
        hosts.append(urllib.parse.urlsplit(url).hostname)
        return answer(url)

    monkeypatch.setattr(topography_sources, "download", get)
    area = around(5.0, 51.3, 4_000.0, 4_000.0)
    assert fetch_heights(area, 10, ["ahn_dtm", "dhmv_dtm", AWS]).source == AWS
    assert set(hosts) == {"service.pdok.nl", AWS_HOST}


def test_credits_carry_the_date_of_the_request(answering: Answering) -> None:
    answering(lambda url: geotiff(slope(*grid_asked(url)[1:])))
    before = datetime.now(UTC)
    estonia = fetch_heights(place_of("maaamet_dtm"), 10, ["maaamet_dtm"]).attribution
    germany = fetch_heights(place_of("mv_dgm"), 10, ["mv_dgm"]).attribution
    days = {f"{before:%Y-%m-%d}", f"{datetime.now(UTC):%Y-%m-%d}"}
    assert estonia.removeprefix("Elevation data ")[:10] in days
    assert germany in {f"© GeoBasis-DE/M-V {day[:4]}, CC BY 4.0" for day in days}


@pytest.mark.parametrize(
    ("source", "longitude", "latitude"),
    [
        ("kartverket_nhm", 9.0, 62.0),
        ("kartverket_nhm", 13.0, 64.5),
        ("kartverket_nhm", 15.0, 67.0),
        ("kartverket_nhm", 20.0, 69.0),
        ("ingv_tinitaly", 9.0, 38.9),
        ("ingv_tinitaly", 14.0, 42.0),
        ("ingv_tinitaly", 11.0, 44.5),
    ],
)
def test_an_area_across_two_boxes_of_a_provider(
    source: str, longitude: float, latitude: float
) -> None:
    area = around(longitude, latitude, 20_000.0, 20_000.0)
    assert source in [provider.source for provider in possible_providers(area)]


@pytest.mark.parametrize(
    ("status", "exportable", "offered"),
    [
        ("verified", True, True),
        ("verified", False, False),
        ("to_check", True, False),
        ("to_check", False, False),
    ],
)
@pytest.mark.parametrize("worldwide", [False, True])
def test_only_verified_and_exportable_providers_are_offered(
    monkeypatch: pytest.MonkeyPatch,
    status: topography_providers.Status,
    *,
    exportable: bool,
    offered: bool,
    worldwide: bool,
) -> None:
    if worldwide:
        aws = topography_providers.AWS_TERRAIN_TILES
        made_up = dataclasses.replace(aws, status=status, exportable=exportable)
        monkeypatch.setattr(topography_sources, "AWS_TERRAIN_TILES", made_up)
    else:
        ign = topography_providers.NATIONAL_PROVIDERS[0]
        entry = dataclasses.replace(ign, source="new", status=status, exportable=exportable)
        monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (entry,))
    source = AWS if worldwide else "new"
    asked: list[str] = []

    def failing(url: str) -> tuple[bytes, str]:
        asked.append(url)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", failing)
    listed = [provider.source for provider in possible_providers(CHAMONIX)]
    assert (source in listed) is offered
    # Even when named
    with pytest.raises(TopographyFailedError if offered else NoTopographyError):
        fetch_heights(CHAMONIX, 10, [source])
    assert bool(asked) is offered


def test_exportable_is_off_until_the_licence_is_checked() -> None:
    provider = topography_providers.Provider(
        source="new",
        name="New",
        provider="Somebody",
        country="FR",
        equivalent_protection=True,
        licence="CC BY 4.0",
        status="verified",
    )
    assert not provider.exportable


def test_every_provider_says_who_it_is_and_its_licence() -> None:
    providers: list[topography_providers.Provider] = [
        *topography_providers.NATIONAL_PROVIDERS,
        topography_providers.AWS_TERRAIN_TILES,
    ]
    for provider in providers:
        assert provider.provider
        assert provider.country.isalpha()
        assert provider.country.isupper()
        assert len(provider.country) == 2
        name, _, address = provider.licence.rpartition(", ")
        assert name
        assert address.startswith("https://")


def test_the_host_is_the_one_asked() -> None:
    hosts = {
        provider.source: topography_sources.host(provider)
        for provider in (
            *topography_providers.NATIONAL_PROVIDERS,
            topography_providers.AWS_TERRAIN_TILES,
        )
    }
    expected = {item.source: urllib.parse.urlsplit(item.address).netloc for item in SERVICES}
    assert hosts == expected | {IGN: IGN_HOST, AWS: AWS_HOST}
