from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import io
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import override

# Third party imports
import numpy as np
import numpy.typing as npt
import pytest
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import topography_sources
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    download,
    fetch_heights,
)

type Bounds = tuple[float, float, float, float]
type Heights = npt.NDArray[np.float64]
# Heights at Web Mercator coordinates: one x per column, one y per row
type Ground = Callable[[Heights, Heights], Heights]

TILE_PIXELS = 512
IGN_HOST = "data.geopf.fr"
AWS_HOST = "elevation-tiles-prod-eu.s3.eu-central-1.amazonaws.com"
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
    grid = fetch_heights(CHAMONIX, 100)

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
    heights = fetch_heights(CHAMONIX, 100).heights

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
        heights[3, 4] = missing
        return heights

    servers.ign = with_gap
    servers.aws = flat(7.0)
    grid = fetch_heights(CHAMONIX, 100)

    assert len(servers.ign_queries) == 1
    assert grid.source == "aws_terrain_tiles"
    assert grid.name == "AWS Terrain Tiles"
    assert grid.height_reference == ("Mean sea level, reference depending on the source dataset")
    assert np.all(grid.heights == 7.0)


def test_gap_in_a_provider_moves_to_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    (ign,) = topography_sources.NATIONAL_PROVIDERS
    second = dataclasses.replace(
        ign,
        source="second",
        name="Second",
        url_template="https://second.test/{columns}/{rows}/{bbox}",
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
    grid = fetch_heights(CHAMONIX, 100)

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
    grid = fetch_heights(CHAMONIX, 100)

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
        fetch_heights(CHAMONIX, 100)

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
    grid = fetch_heights(CHAMONIX, 100)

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
        fetch_heights(CHAMONIX, 100)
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
    assert fetch_heights(bounds, 100).source == "aws_terrain_tiles"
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
    grid = fetch_heights(around(longitude, latitude, 1_000.0, 1_000.0), 10)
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
    grid = fetch_heights(bounds, 100)

    assert {z for z, _, _ in servers.tiles} == {12}
    assert len(servers.tiles) == 4
    assert np.abs(grid.heights - slope(*cell_centres(grid))).max() < 1e-6


def test_a_missing_tile_leaves_a_hole(servers: FakeServers) -> None:
    west_tile = (1 << 11) - 1
    servers.aws = flat(7.0)
    servers.tile_error = lambda _z, x, _y: http_error(404) if x == west_tile else None
    heights = fetch_heights(two_tiles(12, 1.5 * pixel_size(12)), 100).heights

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
    heights = fetch_heights(two_tiles(12, 1.5 * pixel_size(12)), 100).heights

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
    grid = fetch_heights((x - 5 * cell, y - 5 * cell, x + 5 * cell, y + 5 * cell), 10)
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
    grid = fetch_heights(two_tiles(12, 1.5 * pixel_size(12)), 100)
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
    assert fetch_heights(LONDON, 100).attribution == credit


@pytest.mark.parametrize("error", [http_error(403), http_error(503), TimeoutError()])
def test_aws_failure_raises(servers: FakeServers, error: Exception) -> None:
    servers.aws = error
    with pytest.raises(TopographyFailedError):
        fetch_heights(LONDON, 100)


@pytest.mark.parametrize("body", [b"<html>maintenance</html>", tiff(np.zeros((4, 4)))])
def test_an_answer_that_is_not_a_tile_raises(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr(topography_sources, "download", lambda _url: (body, ""))
    with pytest.raises(TopographyFailedError):
        fetch_heights(LONDON, 100)


def test_no_height_raises(servers: FakeServers) -> None:
    servers.aws = http_error(404)
    with pytest.raises(NoTopographyError):
        fetch_heights(LONDON, 100)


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
    grid = fetch_heights(asked, 100)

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
