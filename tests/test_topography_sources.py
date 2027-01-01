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
from collections import Counter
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
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy_corners

if TYPE_CHECKING:
    from pathlib import Path

    import opengeode_geosciences as og_geosciences

type Bounds = tuple[float, float, float, float]
type Heights = npt.NDArray[np.float64]
# Heights at Web Mercator coordinates: one x per column, one y per row
type Ground = Callable[[Heights, Heights], Heights]

IGN_HOST = "data.geopf.fr"
SECOND_HOST = "second.test"
# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

IGN = "ign_rge_alti"
SECOND = "second"
IGN_MISSING = -99999.0
IGN_CREDIT = "IGN - RGE ALTI, 2024, Licence Ouverte 2.0 (modified)"


def around(longitude: float, latitude: float, width: float, height: float) -> Bounds:
    """Web Mercator bounds of a size centred on a place."""
    x = EARTH_RADIUS * math.radians(longitude)
    y = EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))
    return (x - width / 2, y - height / 2, x + width / 2, y + height / 2)


def fetch_either(bounds: Bounds, max_side: int) -> topography_sources.HeightGrid:
    return fetch_heights(bounds, max_side, [IGN, SECOND])


CHAMONIX = around(6.87, 45.92, 10_000.0, 5_000.0)
LONDON = around(-0.12, 51.5, 10_000.0, 5_000.0)


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.test", code, "", Message(), None)


def flat(height: float) -> Ground:
    return lambda xs, ys: np.full((ys.size, xs.size), height)


def sloping_from(bounds: Bounds) -> Ground:
    """Heights rising eastward and, ten times more, northward from the south-west corner."""
    return lambda xs, ys: (xs - bounds[0]) / 64 + 10 * (ys[:, None] - bounds[1]) / 64


def with_gap(height: float, gap: tuple[slice, slice], missing: float = IGN_MISSING) -> Ground:
    """A flat ground without heights in some rows and columns of pixels."""

    def ground(xs: Heights, ys: Heights) -> Heights:
        heights = np.full((ys.size, xs.size), height)
        heights[gap] = missing
        return heights

    return ground


def cell_centres(grid: topography_sources.HeightGrid) -> tuple[Heights, Heights]:
    x_min, y_min, x_max, y_max = grid.bounds_3857
    rows, columns = grid.heights.shape
    xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
    ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
    return xs, ys


@dataclass
class FakeServers:
    """The IGN and a second provider: each answers a ground, or raises its error."""

    ign: Ground | Exception = field(default_factory=lambda: http_error(503))
    second: Ground | Exception = field(default_factory=lambda: http_error(503))
    hosts: list[str] = field(default_factory=list)
    queries: list[dict[str, str]] = field(default_factory=list)

    def get(self, url: str) -> bytes:
        parts = urllib.parse.urlparse(url)
        assert parts.scheme == "https"
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.hosts.append(parts.netloc)
        self.queries.append(query)
        answer = {IGN_HOST: self.ign, SECOND_HOST: self.second}[parts.netloc]
        if isinstance(answer, Exception):
            raise answer
        x_min, y_min, x_max, y_max = map(float, query["BBOX"].split(","))
        columns, rows = int(query["WIDTH"]), int(query["HEIGHT"])
        xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
        ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
        return answer(xs, ys).astype("<f4").tobytes()


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> FakeServers:
    """The second provider covers the world, and comes after all the others."""
    providers = topography_providers.NATIONAL_PROVIDERS
    ign = providers[0]
    assert isinstance(ign, topography_providers.CellsProvider)
    second = dataclasses.replace(
        ign,
        source=SECOND,
        name="Second",
        areas=((-180.0, -90.0, 180.0, 90.0),),
        attribution="Second credit",
        height_reference="Second reference",
        url=lambda *asked: ign.url(*asked).replace(IGN_HOST, SECOND_HOST),
    )
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (*providers, second))
    fake = FakeServers()
    monkeypatch.setattr(topography_sources, "download", fake.get)
    return fake


def test_ign_heights_inside_france(servers: FakeServers) -> None:
    servers.ign = sloping_from(CHAMONIX)
    grid = fetch_either(CHAMONIX, 100)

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
    assert grid.licence == topography_providers.NATIONAL_PROVIDERS[0].licence
    assert grid.missing == 0
    assert grid.height_reference == (
        "French national levelling (NGF-IGN69 in mainland France, local system elsewhere)"
    )
    assert servers.hosts == [IGN_HOST]

    (query,) = servers.queries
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
    heights = fetch_either(CHAMONIX, 100).heights

    pixels = repeating(np.zeros(200), np.zeros(100))
    assert (np.diff(pixels, axis=0) == 0).all(axis=1).any()
    assert heights.shape == (50, 100)
    assert not (np.diff(heights, axis=0) == 0).any()
    for row, column in ((0, 0), (7, 31), (49, 99)):
        block = pixels[2 * row : 2 * row + 2, 2 * column : 2 * column + 2]
        assert heights[row, column] == block.mean()


@pytest.mark.parametrize("missing", [IGN_MISSING, math.nan])
def test_a_complete_second_wins_over_a_partial_first(servers: FakeServers, missing: float) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :20], missing)
    servers.second = flat(7.0)
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    # Nothing is left of the first
    assert np.all(grid.heights == 7.0)
    assert (grid.source, grid.name) == (SECOND, "Second")
    assert (grid.attribution, grid.height_reference) == ("Second credit", "Second reference")


def test_a_partial_answer_is_used_with_its_holes(servers: FakeServers) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :20])
    servers.second = flat(math.nan)
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    assert (grid.source, grid.attribution) == (IGN, IGN_CREDIT)
    assert np.all(np.isnan(grid.heights[:, :10]))
    assert np.all(grid.heights[:, 10:] == 1000.0)


@pytest.mark.parametrize(
    ("ign_gap", "second_gap", "source"), [(40, 20, SECOND), (20, 40, IGN), (20, 20, IGN)]
)
def test_the_larger_partial_answer_is_used(
    servers: FakeServers, ign_gap: int, second_gap: int, source: str
) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :ign_gap])
    # On the other side: the gaps of one could be filled by the other
    servers.second = with_gap(7.0, np.s_[:, -second_gap:])
    grid = fetch_either(CHAMONIX, 100)

    assert grid.source == source
    assert np.isnan(grid.heights).sum() == 50 * 10
    assert np.nanmin(grid.heights) == np.nanmax(grid.heights)


@pytest.mark.parametrize("ign_fails", [True, False])
def test_a_partial_answer_wins_over_a_failure(servers: FakeServers, *, ign_fails: bool) -> None:
    partial = with_gap(7.0, np.s_[:, :20])
    if ign_fails:
        servers.second = partial
    else:
        servers.ign = partial
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    assert grid.source == (SECOND if ign_fails else IGN)
    assert np.isnan(grid.heights).sum() == 50 * 10


@pytest.mark.parametrize(
    "failure", [http_error(503), TimeoutError(), lambda _xs, _ys: np.zeros((2, 2))]
)
def test_after_a_failure_the_next_is_used(
    servers: FakeServers, failure: Exception | Ground
) -> None:
    servers.ign = failure
    servers.second = flat(7.0)
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    assert grid.source == SECOND
    assert np.all(grid.heights == 7.0)


def test_ign_error_is_closed_and_logged_with_its_code(
    servers: FakeServers, caplog: pytest.LogCaptureFixture
) -> None:
    body = io.BytesIO(b"maintenance")
    servers.ign = urllib.error.HTTPError("https://example.test", 503, "", Message(), body)
    servers.second = flat(7.0)
    with caplog.at_level(logging.WARNING):
        fetch_either(CHAMONIX, 100)

    assert body.closed
    assert "IGN RGE ALTI failed (HTTP 503)" in caplog.text


@pytest.fixture
def hanging_host(servers: FakeServers, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The hosts put in the list do not answer before the end of the test."""
    hosts: list[str] = []
    released = threading.Event()

    def get(url: str) -> bytes:
        if urllib.parse.urlparse(url).hostname in hosts:
            released.wait(5)
        return servers.get(url)

    monkeypatch.setattr(topography_sources, "download", get)
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 1)
    yield hosts
    released.set()


def test_past_the_deadline_no_other_is_asked(servers: FakeServers, hanging_host: list[str]) -> None:
    hanging_host.append(IGN_HOST)
    servers.ign = flat(1.0)
    servers.second = flat(7.0)
    start = time.monotonic()
    with pytest.raises(TopographyFailedError, match="IGN RGE ALTI"):
        fetch_either(CHAMONIX, 100)
    # The whole deadline for the first, and the request still running is not waited for
    assert 0.9 < time.monotonic() - start < 2
    assert SECOND_HOST not in servers.hosts


def test_a_late_provider_leaves_the_rest_of_the_time(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    def get(url: str) -> bytes:
        if IGN_HOST in url:
            # The connection gives up before the deadline
            time.sleep(0.6)
            raise TimeoutError
        return servers.get(url)

    monkeypatch.setattr(topography_sources, "download", get)
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 2)
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == SECOND


def test_a_partial_answer_is_used_at_the_deadline(
    servers: FakeServers, hanging_host: list[str]
) -> None:
    hanging_host.append(SECOND_HOST)
    servers.ign = with_gap(1000.0, np.s_[:, :20])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == IGN


def test_outside_france_ign_is_not_asked(servers: FakeServers) -> None:
    servers.ign = flat(1.0)
    servers.second = flat(7.0)
    assert fetch_either(LONDON, 100).source == SECOND
    assert servers.hosts == [SECOND_HOST]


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
    grid = fetch_either(around(longitude, latitude, 1_000.0, 1_000.0), 10)
    assert grid.source == "ign_rge_alti"


@pytest.mark.parametrize("error", [http_error(403), http_error(503), TimeoutError()])
def test_all_failing_raises(servers: FakeServers, error: Exception) -> None:
    servers.ign = error
    servers.second = error
    with pytest.raises(TopographyFailedError):
        fetch_either(CHAMONIX, 100)
    assert servers.hosts == [IGN_HOST, SECOND_HOST]


def test_no_height_raises(servers: FakeServers) -> None:
    servers.ign = flat(IGN_MISSING)
    servers.second = flat(math.nan)
    with pytest.raises(NoTopographyError):
        fetch_either(CHAMONIX, 100)
    assert servers.hosts == [IGN_HOST, SECOND_HOST]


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
    servers.second = flat(7.0)
    asked = around(-0.12, 51.5, width, height)
    grid = fetch_either(asked, 100)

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
        assert download(f"{address}/") == b"body"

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
        assert download(f"{address}/area") == b"body"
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


def located(body: bytes, corner: tuple[float, float], pixel: tuple[float, float]) -> bytes:
    """A body of geotiff with its north-west corner and the size of its pixels elsewhere."""
    order = "<" if body.startswith(b"II") else ">"
    for usual, changed in (
        ((10.0, 10.0, 0.0), (*pixel, 0.0)),
        ((0.0, 0.0, 0.0, 500_000.0, 6_000_000.0, 0.0), (0.0, 0.0, 0.0, *corner, 0.0)),
    ):
        packed = struct.pack(f"{order}{len(usual)}d", *usual)
        assert body.count(packed) == 1
        body = body.replace(packed, struct.pack(f"{order}{len(changed)}d", *changed))
    return body


def placed(url: str, body: bytes) -> bytes:
    """A body of geotiff placed where the request asks."""
    (left, bottom, right, top), rows, columns = grid_asked(url)
    return located(body, (left, top), ((right - left) / columns, (top - bottom) / rows))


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
    # Asked per cell in each direction
    pixels: int = 2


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
        pixels=1,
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
    Service(
        "nrcan_hrdem",
        (-73.59, 45.50),
        "https://datacube.services.geo.ca/ows/elevation",
        {
            "SERVICE": "WCS",
            "VERSION": "1.1.1",
            "REQUEST": "GetCoverage",
            "IDENTIFIER": "dtm",
            "FORMAT": "image/geotiff",
            "GRIDBASECRS": "urn:ogc:def:crs:EPSG::3857",
        },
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
    if "BOUNDINGBOX" in query:
        # Between the centres of the outermost pixels
        *corners, crs = query["BOUNDINGBOX"].split(",")
        assert crs == query["GRIDBASECRS"]
        left, bottom, right, top = map(float, corners)
        across, down = map(float, query["GRIDOFFSETS"].split(","))
        return (
            (left - across / 2, bottom + down / 2, right + across / 2, top - down / 2),
            round((bottom - top) / down) + 1,
            round((right - left) / across) + 1,
        )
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

        def get(url: str) -> bytes:
            asked.append(url)
            return body(url)

        monkeypatch.setattr(topography_sources, "download", get)
        return asked

    return install


type Answering = Callable[[Callable[[str], bytes]], list[str]]


def slope(rows: int, columns: int) -> Heights:
    """Different rows and columns, exact in float32 and in text."""
    return 100.0 + np.arange(rows)[:, None] * 2.0 + np.arange(columns) * 0.5


def test_every_provider_is_tested() -> None:
    sources = [provider.source for provider in topography_providers.NATIONAL_PROVIDERS]
    assert sources == [
        IGN,
        *(service.source for service in SERVICES),
        *(service.source for service in OWN_GRIDS),
        JAPAN,
    ]


@pytest.mark.parametrize("service", SERVICES, ids=lambda service: service.source)
def test_each_provider_builds_its_request(service: Service, answering: Answering) -> None:

    def answer(url: str) -> bytes:
        heights = slope(*grid_asked(url)[1:])
        if service.query.get("FORMAT") == "ArcGrid":
            return arcgrid(heights)
        return placed(url, geotiff(heights))

    asked = answering(answer)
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
    pixels = service.pixels
    side = pixels * (50 + 2 * service.border)
    assert (rows, columns) == (side, side)
    assert set(query) - set(service.query) in (
        {"BBOX", "WIDTH", "HEIGHT"},
        {"bbox", "size"},
        {"BOUNDINGBOX", "GRIDOFFSETS"},
    )
    assert grid.source == service.source
    # The north row first, the pixels of a cell averaged
    inside = slice(pixels * service.border, side - pixels * service.border)
    blocks = slope(side, side)[inside, inside].reshape(50, pixels, 50, pixels)
    assert np.array_equal(grid.heights, blocks.mean(axis=(1, 3)))


def turned(url: str, ground: Ground, degrees: float) -> bytes:
    """What a server with a national grid turned in Web Mercator answers.

    It fills the rectangle of its grid around the area, and answers the Web Mercator rectangle
    around that one: of the size asked, but wider, with empty corners.
    """
    (left, bottom, right, top), rows, columns = grid_asked(url)
    width, height = right - left, top - bottom
    sine, cosine = math.sin(math.radians(degrees)), math.cos(math.radians(degrees))
    beside, above = height * sine * cosine, width * sine * cosine
    pixel = ((width + 2 * beside) / columns, (height + 2 * above) / rows)
    xs = left - beside + (np.arange(columns) + 0.5) * pixel[0]
    ys = top + above - (np.arange(rows) + 0.5) * pixel[1]
    x, y = xs - (left + right) / 2, ys[:, None] - (bottom + top) / 2
    empty = np.abs(x * cosine + y * sine) > (width * cosine + height * sine) / 2
    empty |= np.abs(y * cosine - x * sine) > (width * sine + height * cosine) / 2
    assert empty[0, 0]
    heights = np.where(empty, -9999.0, ground(xs, ys))
    return located(geotiff(heights), (left - beside, top + above), pixel)


TURNING = ["ea_lidar_dtm", "ingv_tinitaly"]


@pytest.mark.parametrize("source", TURNING)
@pytest.mark.parametrize("degrees", [1.4, 6.0])
@pytest.mark.parametrize("height", [1.0, 0.5])
def test_the_heights_of_a_turned_grid_are_at_their_place(
    answering: Answering, source: str, degrees: float, height: float
) -> None:
    left, bottom, right, top = place_of(source)
    area = (left, bottom, right, bottom + (top - bottom) * height)
    ground = sloping_from(area)
    asked = answering(lambda url: turned(url, ground, degrees))
    grid = fetch_heights(area, 50, [source])
    assert len(asked) == 1
    # No hole, and no shift: the next column differs by more than a metre
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=5e-3)


TIFF_SOURCES = [service.source for service in SERVICES if service.query.get("FORMAT") != "ArcGrid"]


@pytest.mark.parametrize("source", TIFF_SOURCES)
@pytest.mark.parametrize(
    ("across", "down", "scale"),
    [(1.0, 0.0, 1.0), (0.0, -1.0, 1.0), (0.3, 0.0, 1.0), (1_000.0, 0.0, 1.0), (0.0, 0.0, 2.0)],
)
def test_a_tiff_placed_elsewhere_is_a_failure(
    answering: Answering, source: str, across: float, down: float, scale: float
) -> None:
    def elsewhere(url: str) -> bytes:
        # Moved by some pixels, or with larger ones
        (left, bottom, right, top), rows, columns = grid_asked(url)
        width, height = (right - left) / columns, (top - bottom) / rows
        corner = (left + across * width, top + down * height)
        return located(geotiff(slope(rows, columns)), corner, (width * scale, height * scale))

    answering(elsewhere)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(place_of(source), 50, [source])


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
    decode: topography_providers.Decoder
    if body.startswith((b"II", b"MM")):
        decode = topography_formats.decode_tiff
    elif body.startswith(b"ncols"):
        decode = topography_formats.decode_arcgrid
    else:
        decode = topography_formats.decode_bil
    assert np.array_equal(decode(body, 70, 90)[0], slope(70, 90))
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
        ("nrcan_hrdem", -32767.0, "-32767.0"),
        ("nrcan_hrdem", -32767.0, None),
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
        (left, _, right, _), rows, columns = grid_asked(url)
        heights = slope(rows, columns)
        # The first 20 of the 50 columns of the area, and what is asked before them
        x_min, _, x_max, _ = place_of(source)
        border = x_min + (x_max - x_min) * 20 / 50
        heights[:, : round((border - left) / (right - left) * columns)] = value
        if source == "ign_es_mdt":
            return arcgrid(heights, nodata="" if nodata is None else f"NODATA_value {nodata}\n")
        return placed(url, geotiff(heights, nodata=nodata))

    answering(across_a_border)
    missing = np.isnan(fetch_heights(place_of(source), 50, [source]).heights)
    assert missing[:, :20].all()
    assert not missing[:, 20:].any()


def test_the_sea_at_zero_is_a_height(answering: Answering) -> None:
    # Norway tags the cells without data, and writes the sea as 0
    answering(lambda url: placed(url, geotiff(np.zeros(grid_asked(url)[1:]), nodata="-9999")))
    grid = fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"])
    assert np.all(grid.heights == 0.0)


def test_low_ground_is_a_height(answering: Answering) -> None:
    # The shore of the Dead Sea is the lowest
    answering(lambda url: placed(url, geotiff(np.full(grid_asked(url)[1:], -430.0))))
    assert np.all(fetch_heights(place_of("nrw_dgm"), 50, ["nrw_dgm"]).heights == -430.0)


def heights_with(
    answering: Answering, gap: Callable[[Heights], None], source: str = "ahn_dtm"
) -> Heights:
    """The 50 x 50 heights of a source whose 100 x 100 pixels were changed by gap."""

    def answer(url: str) -> bytes:
        pixels = slope(*grid_asked(url)[1:])
        gap(pixels)
        return placed(url, geotiff(pixels))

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


def test_a_small_hole_does_not_ask_the_next(servers: FakeServers) -> None:
    servers.ign = with_gap(1000.0, np.s_[40:44, 60:62])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == IGN
    assert servers.hosts == [IGN_HOST]


@pytest.mark.parametrize(("row", "column"), [(0, 25), (49, 25), (25, 0), (25, 99)])
def test_a_missing_cell_on_the_edge_moves_to_the_next(
    servers: FakeServers, row: int, column: int
) -> None:
    gap = np.s_[2 * row : 2 * row + 2, 2 * column : 2 * column + 2]
    servers.ign = with_gap(1000.0, gap)
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == SECOND


@pytest.mark.parametrize(("cells", "source"), [(50, IGN), (51, SECOND)])
def test_more_than_a_hundredth_missing_moves_to_the_next(
    servers: FakeServers, cells: int, source: str
) -> None:
    # Of 5000 cells
    servers.ign = with_gap(1000.0, np.s_[20:22, 10 : 10 + 2 * cells])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == source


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
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]), empty={2})))
    heights = fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"]).heights
    # The south-west tile, of 64 pixels in an answer of 100: 36 rows of it
    expected = np.zeros((50, 50), bool)
    expected[32:, :32] = True
    assert np.array_equal(np.isnan(heights), expected)
    pixels = slope(100, 100).reshape(50, 2, 50, 2).mean(axis=(1, 3))
    assert np.array_equal(heights[~expected], pixels[~expected])


def test_only_empty_tiff_tiles_are_no_height(answering: Answering) -> None:
    assert np.isnan(topography_formats.decode_tiff(geotiff(slope(4, 4), empty={0}), 4, 4)[0]).all()
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]), empty=range(4))))
    with pytest.raises(NoTopographyError):
        fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"])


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
    servers.second = flat(7.0)

    def get(url: str) -> bytes:
        if SECOND_HOST in url:
            return servers.get(url)
        return placed(url, geotiff(slope(*grid_asked(url)[1:]), bands=[32, 32]))

    monkeypatch.setattr(topography_sources, "download", get)
    assert fetch_heights(place_of("ahn_dtm"), 50, ["ahn_dtm", SECOND]).source == SECOND


@pytest.mark.filterwarnings("ignore::UserWarning")  # of Pillow, on the damaged tags
def test_a_damaged_tiff_is_never_another_error() -> None:
    body = geotiff(slope(64, 64))
    random = np.random.default_rng(0)
    # The directory and its values: the heights themselves may hold anything
    for place in range(8 + 64 * 64 * 4, len(body), 5):
        damaged = bytearray(body)
        damaged[place] = int(random.integers(256))
        with contextlib.suppress(topography_formats.NotHeightsError):
            assert topography_formats.decode_tiff(bytes(damaged), 64, 64)[0].shape == (64, 64)


def test_tiffs_read_at_once_are_not_mixed() -> None:
    grids = [slope(64, 64) + 1_000.0 * index for index in range(16)]
    bodies = [geotiff(grid) for grid in grids]
    with ThreadPoolExecutor(8) as pool:
        read = list(pool.map(lambda body: topography_formats.decode_tiff(body, 64, 64)[0], bodies))
    assert all(np.array_equal(*pair) for pair in zip(read, grids, strict=True))


@pytest.mark.parametrize("source", ["nrw_dgm", "brandenburg_dgm1", "mv_dgm", "gugik_nmt"])
def test_too_large_area_skips_the_provider(answering: Answering, source: str) -> None:
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    large, small = place_of(source, 21_000.0), place_of(source, 19_000.0)
    with pytest.raises(NoTopographyError):
        fetch_heights(large, 128, [source])
    assert asked == []
    assert source not in [provider.source for provider in possible_providers(large, 128)]
    assert fetch_heights(small, 128, [source]).source == source
    assert source in [provider.source for provider in possible_providers(small, 128)]


def seen(ground: Ground, url: str) -> Heights:
    """The heights of a ground at the pixels of a request."""
    (left, bottom, right, top), rows, columns = grid_asked(url)
    xs = left + (np.arange(columns) + 0.5) * (right - left) / columns
    ys = top - (np.arange(rows) + 0.5) * (top - bottom) / rows
    return ground(xs, ys)


@pytest.mark.parametrize(("max_side", "requests"), [(512, 1), (1000, 1), (1024, 4)])
def test_north_rhine_westphalia_is_asked_by_blocks_of_pixels(
    answering: Answering, max_side: int, requests: int
) -> None:
    bounds = place_of("nrw_dgm")
    ground = sloping_from(bounds)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url))))
    grid = fetch_heights(bounds, max_side, ["nrw_dgm"])

    assert len(asked) == requests
    # It refuses more than 2020
    assert max(max(grid_asked(url)[1:]) for url in asked) <= 2_000
    assert grid.heights.shape == (max_side, max_side)
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-3)


def test_canada_is_asked_by_blocks_of_pixels(answering: Answering) -> None:
    bounds = place_of("nrcan_hrdem")
    ground = sloping_from(bounds)
    asked = answering(
        lambda url: placed(url, geotiff(seen(ground, url), order=">", nodata="-32767.0"))
    )
    grid = fetch_heights(bounds, 1024, ["nrcan_hrdem"])
    # A single request of 2048 pixels takes about the whole time a server gets to answer
    assert [grid_asked(url)[1:] for url in asked] == [(1024, 1024)] * 4
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-3)


@pytest.mark.parametrize(("side", "pixels"), [(200.0, 100), (50.0, 200)])
def test_poland_gets_one_pixel_per_cell_larger_than_its_data(
    answering: Answering, side: float, pixels: int
) -> None:
    # 100 cells of 2 m, then of 0.5 m, for heights every metre
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    fetch_heights(place_of("gugik_nmt", side), 100, ["gugik_nmt"])
    assert [grid_asked(url)[1:] for url in asked] == [(pixels, pixels)]


def mercator(box: Bounds) -> Bounds:
    """The Web Mercator bounds of a box in degrees."""
    west, south, east, north = box
    return (*around(west, south, 0.0, 0.0)[:2], *around(east, north, 0.0, 0.0)[:2])


def inside(grid: topography_sources.HeightGrid, box: Bounds) -> npt.NDArray[np.bool_]:
    """Whether each cell is wholly in a box in degrees."""
    x_min, y_min, x_max, y_max = mercator(box)
    xs, ys = cell_centres(grid)
    half = (grid.bounds_3857[2] - grid.bounds_3857[0]) / xs.size / 2
    across = (xs - half >= x_min) & (xs + half <= x_max)
    down = (ys - half >= y_min) & (ys + half <= y_max)
    return np.logical_and.outer(down, across)


FRANCE = (-5.5, 41.2, 9.7, 51.2)
ENGLAND = (-5.72, 49.95, 1.77, 55.82)
SAINT_PIERRE = (-56.6, 46.7, -56.0, 47.2)


@pytest.mark.parametrize(
    ("area", "box"),
    [
        pytest.param(around(-5.5, 47.0, 10_000.0, 5_000.0), FRANCE, id="west"),
        pytest.param(around(9.69, 47.0, 10_000.0, 5_000.0), FRANCE, id="east"),
        pytest.param(around(2.0, 51.19, 10_000.0, 5_000.0), FRANCE, id="north"),
        pytest.param(around(2.0, 41.21, 10_000.0, 5_000.0), FRANCE, id="south"),
        pytest.param(around(9.7, 51.2, 10_000.0, 5_000.0), FRANCE, id="corner"),
        pytest.param(around(-56.3, 47.0, 200_000.0, 150_000.0), SAINT_PIERRE, id="around the box"),
    ],
)
def test_only_the_cells_of_the_box_are_asked(
    servers: FakeServers, area: Bounds, box: Bounds
) -> None:
    servers.ign = sloping_from(area)
    grid = fetch_heights(area, 100, [IGN])

    covered = inside(grid, box)
    assert 0 < covered.sum() < covered.size
    assert np.array_equal(~np.isnan(grid.heights), covered)
    assert grid.heights[covered] == pytest.approx(
        sloping_from(area)(*cell_centres(grid))[covered], rel=1e-5
    )
    assert grid.missing == pytest.approx(1 - covered.mean())
    (query,) = servers.queries
    left, bottom, right, top = map(float, query["BBOX"].split(","))
    x_min, y_min, x_max, y_max = mercator(box)
    tolerance = 1e-3
    assert left >= x_min - tolerance
    assert bottom >= y_min - tolerance
    assert right <= x_max + tolerance
    assert top <= y_max + tolerance


def test_a_partly_covered_area_goes_to_a_complete_next(servers: FakeServers) -> None:
    servers.ign = flat(1000.0)
    servers.second = flat(7.0)
    grid = fetch_either(around(-5.5, 47.0, 10_000.0, 5_000.0), 100)
    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    assert np.all(grid.heights == 7.0)


@pytest.mark.parametrize(
    ("longitude", "latitude"),
    [pytest.param(-5.70, 50.07, id="Land's End"), pytest.param(1.74, 52.48, id="Lowestoft")],
)
def test_the_wider_request_stays_in_the_box(
    answering: Answering, longitude: float, latitude: float
) -> None:
    side = 5_000.0 / math.cos(math.radians(latitude))
    area = around(longitude, latitude, side, side)
    ground = sloping_from(area)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url))))
    grid = fetch_heights(area, 100, ["ea_lidar_dtm"])

    (url,) = asked
    (left, bottom, right, top), _, _ = grid_asked(url)
    x_min, y_min, x_max, y_max = mercator(ENGLAND)
    tolerance = 1e-3
    assert x_min - tolerance <= left < right <= x_max + tolerance
    assert y_min - tolerance <= bottom < top <= y_max + tolerance
    # Still wider on the other sides
    assert bottom < area[1]
    assert top > area[3]
    covered = inside(grid, ENGLAND)
    assert np.array_equal(~np.isnan(grid.heights), covered)
    assert grid.heights[covered] == pytest.approx(ground(*cell_centres(grid))[covered], abs=1e-2)


def test_stacked_boxes_are_asked_together(answering: Answering) -> None:
    # Across the eastern side of the southern box and the southern side of the next one
    area = around(12.88, 62.0, 20_000.0, 20_000.0)
    ground = sloping_from(area)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url) + 1.0)))
    grid = fetch_heights(area, 50, ["kartverket_nhm"])
    assert [grid_asked(url)[0] for url in asked] == [pytest.approx(area)]
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 1.0, abs=1e-2)


def test_the_limits_apply_to_the_cells_asked(answering: Answering) -> None:
    # 30 km, of which about 15 are in the box of North Rhine-Westphalia
    side = 30_000.0 / math.cos(math.radians(51.5))
    area = around(9.47, 51.5, side, side / 2)
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    assert "nrw_dgm" in [provider.source for provider in possible_providers(area, 100)]
    assert fetch_heights(area, 100, ["nrw_dgm"]).source == "nrw_dgm"
    assert len(asked) == 1


@pytest.mark.parametrize(("cells", "listed"), [(1.5, False), (2.5, True)])
def test_under_two_cells_in_the_box_skips_the_provider(
    servers: FakeServers, cells: float, *, listed: bool
) -> None:
    servers.ign = flat(1.0)
    # 1024 cells of 10 m, the last ones in the box of France
    x, y, _, _ = around(-5.5, 47.0, 0.0, 0.0)
    east = x + cells * 10.0
    area = (east - 10_240.0, y, east, y + 10_240.0)
    assert (IGN in [provider.source for provider in possible_providers(area, 1024)]) is listed
    if listed:
        assert np.count_nonzero(~np.isnan(fetch_heights(area, 1024, [IGN]).heights)) == 2 * 1024
    else:
        with pytest.raises(NoTopographyError):
            fetch_heights(area, 1024, [IGN])
    assert servers.hosts == [IGN_HOST] * listed


def ground_side(latitude: float, side: float) -> float:
    """The Web Mercator size of metres on the ground."""
    return side / math.cos(math.radians(latitude))


# Areas where the grids of different sizes do not fit the boxes and the limits alike
EDGE_AREAS = [
    pytest.param(around(-5.5, 47.0, 300_000.0, 150_000.0), id="half in the box of France"),
    *(
        pytest.param(
            (
                EARTH_RADIUS * math.radians(-5.5) - 100_000.0,
                6_000_000.0,
                EARTH_RADIUS * math.radians(-5.5) + inside_the_box,
                6_050_000.0,
            ),
            id=f"{inside_the_box:.0f} m in the box of France",
        )
        for inside_the_box in (150.0, 300.0, 900.0, 1_700.0)
    ),
    *(
        pytest.param(
            around(8.3, 51.5, ground_side(51.5, side), ground_side(51.5, side)),
            id=f"{side:.0f} m in North Rhine-Westphalia",
        )
        for side in (19_900.0, 20_000.0, 20_100.0)
    ),
    *(
        pytest.param(
            around(20.0, 52.0, ground_side(52.0, width), ground_side(52.0, height)),
            id=f"{width:.0f} x {height:.0f} m in Poland",
        )
        for width, height in ((17_000.0, 17_000.0), (19_900.0, 19_900.0), (70_000.0, 5_000.0))
    ),
    pytest.param(
        around(20.0, 49.0, ground_side(49.0, 30_000.0), ground_side(49.0, 30_000.0)),
        id="half in the box of Poland",
    ),
]


@pytest.mark.parametrize("max_side", [128, 256, 512, 1024])
@pytest.mark.parametrize("area", EDGE_AREAS)
def test_every_listed_provider_is_contacted_and_no_other(
    monkeypatch: pytest.MonkeyPatch, area: Bounds, max_side: int
) -> None:
    contacted: list[str] = []

    def failing(url: str) -> bytes:
        contacted.append(urllib.parse.urlsplit(url).netloc)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", failing)
    listed = possible_providers(area, max_side)
    with contextlib.suppress(NoTopographyError, TopographyFailedError):
        everyone = [provider.source for provider in topography_providers.NATIONAL_PROVIDERS]
        fetch_heights(area, max_side, everyone)
    # One provider may be asked several blocks
    assert list(dict.fromkeys(contacted)) == [
        topography_sources.host(provider) for provider in listed
    ]


def test_the_grid_asked_decides_which_providers_are_listed() -> None:
    # A strip of 300 m in the box of France: two cells of the finest grid, less than one of 128
    strip = (-715_000.0, 6_000_000.0, EARTH_RADIUS * math.radians(-5.5) + 300.0, 6_050_000.0)
    listed = [
        IGN in [provider.source for provider in possible_providers(strip, side)]
        for side in (128, 1024)
    ]
    assert listed == [False, True]


@pytest.fixture
def england() -> topography_providers.CellsProvider:
    """A provider asked around the area."""
    return next(
        provider
        for provider in topography_providers.NATIONAL_PROVIDERS
        if isinstance(provider, topography_providers.CellsProvider)
        and provider.source == "ea_lidar_dtm"
    )


def test_the_margin_reaches_no_other_box(
    monkeypatch: pytest.MonkeyPatch,
    answering: Answering,
    england: topography_providers.CellsProvider,
) -> None:
    # The area is 100 m from the eastern side of its box; another box starts 200 m further
    x, y, _, _ = around(0.0, 52.0, 0.0, 0.0)
    area = (x, y, x + 5_000.0, y + 5_000.0)
    degrees = 1 / EARTH_RADIUS / math.radians(1)
    west_box = (-1.0, 51.0, 5_100.0 * degrees, 53.0)
    east_box = (5_300.0 * degrees, 51.0, 1.0, 53.0)
    changed = dataclasses.replace(england, areas=(west_box, east_box))
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    fetch_heights(area, 100, ["ea_lidar_dtm"])

    ((left, _, right, _), _, _) = grid_asked(asked[0])
    assert left < area[0]
    # Two cells of 50 m reach the side of the box
    assert right == pytest.approx(area[2] + 100.0)


@pytest.mark.parametrize("max_side", [50, 79, 80, 81, 100, 200])
def test_the_largest_request_counts_its_margin(
    monkeypatch: pytest.MonkeyPatch,
    answering: Answering,
    england: topography_providers.CellsProvider,
    max_side: int,
) -> None:
    changed = dataclasses.replace(england, largest_pixels=200)
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))
    bounds = place_of("ea_lidar_dtm")
    ground = sloping_from(bounds)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url))))
    grid = fetch_heights(bounds, max_side, ["ea_lidar_dtm"])

    assert max(max(grid_asked(url)[1:]) for url in asked) <= 200
    # 80 cells and 10 more on each side, by 2 pixels: not cut more than needed
    assert len(asked) == math.ceil(max_side / 80) ** 2
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-2)


def test_poland_is_asked_by_blocks(answering: Answering) -> None:
    # About 12 x 7 km on the ground
    x_min, y_min, x_max, y_max = place_of("gugik_nmt", 12_000.0)
    bounds = (x_min, y_min, x_max, y_min + (y_max - y_min) * 7 / 12)
    ground = sloping_from(bounds)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url) + 1.0)))
    grid = fetch_heights(bounds, 120, ["gugik_nmt"])

    assert len(asked) == 6
    on_the_ground = math.cos(math.radians(49.3))
    for left, bottom, right, top in (grid_asked(url)[0] for url in asked):
        assert (right - left) * on_the_ground <= 5_001
        assert (top - bottom) * on_the_ground <= 5_001
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 1.0, rel=1e-5)


@pytest.mark.parametrize("side", [5_000.0, 5_004.0])
def test_no_block_is_a_sliver(answering: Answering, side: float) -> None:
    # About the size of the largest block, or a little over: a TIFF of one pixel cannot be read
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    fetch_heights(place_of("gugik_nmt", side), 1024, ["gugik_nmt"])
    assert min(min(grid_asked(url)[1:]) for url in asked) >= 512


def test_only_the_edge_of_the_whole_grid_counts_between_blocks(answering: Answering) -> None:
    def zeros_on_the_join(url: str) -> bytes:
        # The western blocks lack their last column, which is inside the grid
        bounds, rows, columns = grid_asked(url)
        pixels = slope(rows, columns)
        if bounds[0] < place_of("gugik_nmt", 0.0)[0] - 1:
            pixels[10:12, -1:] = 0.0
        return placed(url, geotiff(pixels))

    asked = answering(zeros_on_the_join)
    heights = fetch_heights(place_of("gugik_nmt", 9_999.0), 128, ["gugik_nmt"]).heights
    assert len(asked) == 4
    assert missing_cells(heights) == [[10, 63], [11, 63], [74, 63], [75, 63]]


def test_a_block_without_heights_is_a_hole(answering: Answering) -> None:
    def answer(url: str) -> bytes:
        bounds, rows, columns = grid_asked(url)
        centre = place_of("gugik_nmt", 0.0)
        north_east = bounds[0] >= centre[0] - 1 and bounds[1] >= centre[1] - 1
        pixels = np.zeros((rows, columns)) if north_east else slope(rows, columns)
        return placed(url, geotiff(pixels))

    answering(answer)
    missing = np.isnan(fetch_heights(place_of("gugik_nmt", 9_999.0), 128, ["gugik_nmt"]).heights)
    assert missing[:64, 64:].all()
    assert missing.sum() == 64 * 64


def test_only_agreed_sources_are_contacted(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts: list[str | None] = []

    def failing(url: str) -> bytes:
        hosts.append(urllib.parse.urlsplit(url).hostname)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", failing)
    # In the boxes of France, the Netherlands, Flanders and North Rhine-Westphalia
    limburg = around(5.9, 50.85, 4_000.0, 4_000.0)
    possible = [provider.source for provider in possible_providers(limburg, 10)]
    assert possible == [IGN, "ahn_dtm", "dhmv_dtm", "nrw_dgm"]
    for source, host in ((IGN, IGN_HOST), ("ahn_dtm", "service.pdok.nl")):
        hosts.clear()
        with pytest.raises(TopographyFailedError):
            fetch_heights(limburg, 10, [source])
        assert hosts == [host]


def test_no_agreed_source_in_the_area(answering: Answering) -> None:
    asked = answering(lambda _url: b"")
    with pytest.raises(NoTopographyError):
        fetch_heights(LONDON, 10, [IGN, "unknown"])
    assert asked == []


def test_a_failure_is_not_taken_for_an_area_without_heights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Netherlands fail, Flanders answers a gap: the area may have heights
    def get(url: str) -> bytes:
        if "pdok" in url:
            raise TimeoutError
        return placed(url, geotiff(np.full(grid_asked(url)[1:], -9999.0)))

    monkeypatch.setattr(topography_sources, "download", get)
    with pytest.raises(TopographyFailedError, match="AHN"):
        fetch_heights(around(5.0, 51.3, 4_000.0, 4_000.0), 10, ["ahn_dtm", "dhmv_dtm"])


def test_credits_carry_the_date_of_the_request(answering: Answering) -> None:
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    before = datetime.now(UTC)
    estonia = fetch_heights(place_of("maaamet_dtm"), 10, ["maaamet_dtm"]).attribution
    germany = fetch_heights(place_of("mv_dgm"), 10, ["mv_dgm"]).attribution
    days = {f"{before:%Y-%m-%d}", f"{datetime.now(UTC):%Y-%m-%d}"}
    assert estonia.removeprefix("Elevation data ")[:10] in days
    assert germany in {f"© GeoBasis-DE/M-V {day[:4]}, CC BY 4.0 (modified)" for day in days}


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
    assert source in [provider.source for provider in possible_providers(area, 512)]


@pytest.mark.parametrize(
    ("status", "exportable", "offered"),
    [
        ("verified", True, True),
        ("verified", False, False),
        ("to_check", True, False),
        ("to_check", False, False),
    ],
)
def test_only_verified_and_exportable_providers_are_offered(
    monkeypatch: pytest.MonkeyPatch,
    status: topography_providers.Status,
    *,
    exportable: bool,
    offered: bool,
) -> None:
    ign = topography_providers.NATIONAL_PROVIDERS[0]
    entry = dataclasses.replace(ign, source="new", status=status, exportable=exportable)
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (entry,))
    asked: list[str] = []

    def failing(url: str) -> bytes:
        asked.append(url)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", failing)
    assert bool(possible_providers(CHAMONIX, 10)) is offered
    # Even when named
    with pytest.raises(TopographyFailedError if offered else NoTopographyError):
        fetch_heights(CHAMONIX, 10, ["new"])
    assert bool(asked) is offered


def test_the_czech_credit_gives_the_years_of_the_data(answering: Answering) -> None:
    answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    credit = fetch_heights(place_of("cuzk_dmr5g"), 10, ["cuzk_dmr5g"]).attribution
    assert credit.startswith("ČÚZK, 2009\u20132013; ČÚZK \u2013 on-line, https://www.cuzk.gov.cz/")
    assert str(datetime.now(UTC).year) not in credit


def test_the_licences_left_to_check() -> None:
    providers = topography_providers.NATIONAL_PROVIDERS
    held = [provider for provider in providers if not provider.is_offered]
    assert [provider.source for provider in held] == ["kartverket_nhm", "brandenburg_dgm1"]
    assert all(provider.status == "to_check" and not provider.exportable for provider in held)


def test_credits_say_that_the_heights_are_modified() -> None:
    asking = ("CC BY", "DL-DE", "Licence Ouverte", "PDL")
    for provider in topography_providers.NATIONAL_PROVIDERS:
        # Only the licence of North Rhine-Westphalia is used without naming a change
        if provider.licence.startswith(asking) and provider.source != "nrw_dgm":
            said = ("(modified)", "Daten geändert)", "Obra derivada de ", "を加工して作成")
            assert any(words in provider.attribution for words in said), provider.source


def test_every_provider_says_who_it_is_and_its_licence() -> None:
    for provider in topography_providers.NATIONAL_PROVIDERS:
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
        for provider in topography_providers.NATIONAL_PROVIDERS
    }
    services = [(item.source, item.address) for item in SERVICES]
    services += [(item.source, item.address) for item in OWN_GRIDS]
    expected = {source: urllib.parse.urlsplit(address).netloc for source, address in services}
    assert hosts == expected | {IGN: IGN_HOST, JAPAN: "cyberjapandata.gsi.go.jp"}


def test_the_countries_without_equivalent_protection() -> None:
    providers = topography_providers.NATIONAL_PROVIDERS
    outside = [provider for provider in providers if not provider.equivalent_protection]
    assert [provider.source for provider in outside] == ["nrcan_hrdem", "ga_lidar_5m", JAPAN]


@dataclass(frozen=True)
class OwnGrid:
    """A service answering a grid in a CRS of its own."""

    source: str
    place: tuple[float, float]
    crs: og_geosciences.GeographicCoordinateSystemInfo
    address: str
    fixed: list[tuple[str, str]]
    # Heights rising by about 1 m for 100 m on the ground, in units of the CRS
    rise: float = 0.01


WCS_2 = [("SERVICE", "WCS"), ("VERSION", "2.0.1"), ("REQUEST", "GetCoverage")]
HESSE, WURTTEMBERG, AUSTRALIA = "he_dgm1", "bw_dgm1", "ga_lidar_5m"
OWN_GRIDS = [
    OwnGrid(
        HESSE,
        (8.457, 50.2317),
        topography_providers.UTM_32,
        "https://inspire-hessen.de/raster/dgm1/ows",
        [*WCS_2, ("FORMAT", "image/tiff")],
    ),
    OwnGrid(
        WURTTEMBERG,
        (8.0047, 47.874),
        topography_providers.UTM_32,
        "https://owsproxy.lgl-bw.de/owsproxy/wcs/WCS_INSP_BW_Hoehe_Coverage_DGM1",
        [*WCS_2, ("COVERAGEID", "EL.ElevationGridCoverage"), ("FORMAT", "image/tiff")],
    ),
    OwnGrid(
        AUSTRALIA,
        (152.959, -27.485),
        topography_providers.GDA94,
        "https://services.ga.gov.au/gis/services/DEM_LiDAR_5m_2025/MapServer/WCSServer",
        [
            ("SERVICE", "WCS"),
            ("VERSION", "1.0.0"),
            ("REQUEST", "GetCoverage"),
            ("COVERAGE", "1"),
            ("CRS", "EPSG:4283"),
            ("FORMAT", "GeoTIFF"),
        ],
        rise=1_000.0,
    ),
]
each_own_grid = pytest.mark.parametrize("service", OWN_GRIDS, ids=lambda service: service.source)
# The south-west corner of the cells of Hesse
HESSE_CORNER = (411_000, 5_471_000)
# The height of the sheets of Baden-Württemberg
BW_SHEET = 20_000


def own_grid(source: str) -> OwnGrid:
    return next(service for service in OWN_GRIDS if service.source == source)


def own_area(service: OwnGrid, side: float = 4_000.0) -> Bounds:
    """An area of a service, its side in metres on the ground."""
    longitude, latitude = service.place
    stretched = ground_side(latitude, side)
    return around(longitude, latitude, stretched, stretched)


def interval(text: str, axis: str) -> tuple[float, float]:
    """The numbers of "axis(low,high)"."""
    low, high = text.removeprefix(f"{axis}(").removesuffix(")").split(",")
    return float(low), float(high)


def own_grid_asked(url: str) -> tuple[Bounds, float, float]:
    """The bounds of a request in the CRS of the service, and its pixels in these units."""
    pairs = urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)
    query = dict(pairs)
    if "BBOX" in query:
        bounds, rows, columns = grid_asked(url)
    else:
        east, north = (text for name, text in pairs if name == "SUBSET")
        (x_min, x_max), (y_min, y_max) = interval(east, "E"), interval(north, "N")
        bounds = (x_min, y_min, x_max, y_max)
        if "SCALESIZE" not in query:
            copy = float(query["COVERAGEID"].removeprefix("he_dgm1").removeprefix("_") or 1)
            return bounds, copy, copy
        across, down = query["SCALESIZE"].split("),")
        columns = int(across.removeprefix("x("))
        rows = int(down.removeprefix("y(").removesuffix(")"))
    return bounds, (bounds[2] - bounds[0]) / columns, (bounds[3] - bounds[1]) / rows


def own_grid_answer(url: str, ground: Ground) -> bytes:
    """A GeoTIFF of a ground given in the CRS of the service, placed as the service does."""
    (left, bottom, right, top), across, down = own_grid_asked(url)
    if "inspire-hessen" in url:
        # Its own cells, the ones wholly inside the area: neither the bounds nor the size asked
        x, y = HESSE_CORNER
        left = x + math.ceil((left - x) / across) * across
        right = x + math.floor((right - x) / across) * across
        bottom = y + math.ceil((bottom - y) / down) * down
        top = y + math.floor((top - y) / down) * down
    columns, rows = round((right - left) / across), round((top - bottom) / down)
    xs = left + (np.arange(columns) + 0.5) * across
    ys = top - (np.arange(rows) + 0.5) * down
    heights = ground(xs, ys)
    if "lgl-bw" in url:
        # The rows of pixels across two of its sheets stay empty
        heights[np.abs(ys - np.round(ys / BW_SHEET) * BW_SHEET) < down / 2 - 1e-6] = 0.0
    return located(geotiff(heights), (left, top), (across, down))


def converted(service: OwnGrid, x: float, y: float) -> tuple[float, float]:
    """A Web Mercator position in the CRS of the service."""
    return convert_xy_corners((x, y, x, y), WEB_MERCATOR, service.crs)[0]


def plane_of(service: OwnGrid) -> Ground:
    """A linear slope in the CRS of the service: 500 m at its place, steeper northward."""
    x, y = converted(service, *around(*service.place, 0.0, 0.0)[:2])
    rise = service.rise
    return lambda xs, ys: 500.0 + rise * (xs - x) + 3 * rise * (ys[:, None] - y)


def plane_at(service: OwnGrid, grid: topography_sources.HeightGrid, row: int, column: int) -> float:
    xs, ys = cell_centres(grid)
    x, y = converted(service, xs[column], ys[row])
    return float(plane_of(service)(np.array([x]), np.array([y]))[0, 0])


@each_own_grid
@pytest.mark.parametrize("side", [100.0, 4_000.0])
def test_a_slope_of_another_crs_stays_linear(
    answering: Answering, service: OwnGrid, side: float
) -> None:
    plane = plane_of(service)
    asked = answering(lambda url: own_grid_answer(url, plane))
    grid = fetch_heights(own_area(service, side), 50, [service.source])

    assert len(asked) == 1
    assert grid.source == service.source
    assert grid.heights.shape == (50, 50)
    assert not np.isnan(grid.heights).any()
    for row, column in ((0, 0), (0, 49), (49, 0), (49, 49), (24, 25), (10, 40)):
        # In millimetres: a shift of a tenth of a metre would show
        assert grid.heights[row, column] == pytest.approx(
            plane_at(service, grid, row, column), abs=2e-3
        )


def test_an_australian_slope_follows_the_latitude(answering: Answering) -> None:
    # Without the CRS functions: GDA94 and WGS 84 are taken as the same
    service = own_grid(AUSTRALIA)
    answering(lambda url: own_grid_answer(url, lambda xs, ys: 10 * (xs - 150) - 20 * ys[:, None]))
    grid = fetch_heights(own_area(service), 50, [AUSTRALIA])
    xs, ys = cell_centres(grid)
    longitudes = np.degrees(xs / EARTH_RADIUS)
    latitudes = np.degrees(np.arctan(np.sinh(ys / EARTH_RADIUS)))
    expected = 10 * (longitudes - 150) - 20 * latitudes[:, None]
    assert grid.heights == pytest.approx(expected, abs=1e-3)


@each_own_grid
def test_an_own_grid_is_asked_a_little_wider_than_the_cells(
    answering: Answering, service: OwnGrid
) -> None:
    asked = answering(lambda url: own_grid_answer(url, plane_of(service)))
    area = own_area(service)
    fetch_heights(area, 50, [service.source])

    (url,) = asked
    parts = urllib.parse.urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == service.address
    pairs = urllib.parse.parse_qsl(parts.query)
    assert [pair for pair in pairs if pair in service.fixed] == service.fixed
    variable = [name for name, value in pairs if (name, value) not in service.fixed]
    assert (
        variable
        == {
            HESSE: ["COVERAGEID", "SUBSET", "SUBSET"],
            WURTTEMBERG: ["SUBSET", "SUBSET", "SCALESIZE"],
            AUSTRALIA: ["BBOX", "WIDTH", "HEIGHT"],
        }[service.source]
    )

    (left, bottom, right, top), across, down = own_grid_asked(url)
    corners = convert_xy_corners(area, WEB_MERCATOR, service.crs)
    xs, ys = zip(*corners, strict=True)
    # From the outermost centres, half a cell of 80 m inside
    cell_x, cell_y = (max(xs) - min(xs)) / 50, (max(ys) - min(ys)) / 50
    for outside, pixel, cell in (
        (min(xs) - left, across, cell_x),
        (right - max(xs), across, cell_x),
        (min(ys) - bottom, down, cell_y),
        (top - max(ys), down, cell_y),
    ):
        assert -cell / 2 < outside <= 3 * max(pixel, cell)
    # Cells of 80 m: one of the copies of Hesse, two pixels per cell in Australia
    part = {HESSE: 32 / 80, WURTTEMBERG: 1.0, AUSTRALIA: 1 / 2}[service.source]
    assert across / cell_x == pytest.approx(part, rel=0.1)
    assert down / cell_y == pytest.approx(part, rel=0.1)


@pytest.mark.parametrize(
    ("cell", "coverage"),
    [
        (0.4, "he_dgm1"),
        (1.9, "he_dgm1"),
        (2.1, "he_dgm1_2"),
        (7.9, "he_dgm1_4"),
        (19.5, "he_dgm1_16"),
        (33.0, "he_dgm1_32"),
        (390.0, "he_dgm1_32"),
    ],
)
def test_hesse_answers_the_coarsest_copy_not_coarser_than_the_cells(
    answering: Answering, cell: float, coverage: str
) -> None:
    service = own_grid(HESSE)
    asked = answering(lambda url: own_grid_answer(url, plane_of(service)))
    grid = fetch_heights(own_area(service, 128 * cell), 128, [HESSE])
    (url,) = asked
    assert dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["COVERAGEID"] == coverage
    assert grid.heights[5, 120] == pytest.approx(plane_at(service, grid, 5, 120), abs=1e-2)


@pytest.mark.parametrize(("source", "spacing"), [(WURTTEMBERG, 1.0), (AUSTRALIA, 5.0)])
def test_no_finer_heights_than_the_data_are_asked(
    answering: Answering, source: str, spacing: float
) -> None:
    # Cells of 10 cm: the same heights would be repeated, and draw steps
    service = own_grid(source)
    asked = answering(lambda url: own_grid_answer(url, plane_of(service)))
    fetch_heights(own_area(service, 12.8), 128, [source])
    bounds, across, down = own_grid_asked(asked[0])
    metres = 111_320.0 if source == AUSTRALIA else 1.0
    assert down * metres == pytest.approx(spacing, rel=0.25)
    assert across * metres * (
        math.cos(math.radians(service.place[1])) if source == AUSTRALIA else 1.0
    ) == pytest.approx(spacing, rel=0.25)
    assert (bounds[3] - bounds[1]) * metres < 50.0


@pytest.mark.parametrize(
    ("source", "missing"),
    [(HESSE, -9999.0), (WURTTEMBERG, 0.0), (WURTTEMBERG, 32_768.0), (AUSTRALIA, 0.0)],
)
def test_gaps_of_an_own_grid_are_not_blended(
    answering: Answering, source: str, missing: float
) -> None:
    service = own_grid(source)
    middle, _ = converted(service, *around(*service.place, 0.0, 0.0)[:2])

    def ground(xs: Heights, ys: Heights) -> Heights:
        heights = np.full((ys.size, xs.size), 500.0)
        heights[:, xs < middle] = missing
        return heights

    answering(lambda url: own_grid_answer(url, ground))
    heights = fetch_heights(own_area(service), 50, [source]).heights
    assert np.isnan(heights[:, :23]).all()
    assert np.all(heights[:, 27:] == 500.0)
    assert set(np.unique(heights[~np.isnan(heights)])) == {500.0}


def test_an_own_grid_stays_empty_outside_its_box(answering: Answering) -> None:
    service = own_grid(WURTTEMBERG)
    # Across the western side of its box
    side = ground_side(48.0, 5_000.0)
    asked = answering(lambda url: own_grid_answer(url, plane_of(service)))
    grid = fetch_heights(around(7.51, 48.0, side, side), 50, [WURTTEMBERG])
    covered = inside(grid, (7.51, 47.53, 10.50, 49.80))
    assert np.array_equal(~np.isnan(grid.heights), covered)
    row, column = map(int, np.argwhere(covered)[0])
    assert grid.heights[row, column] == pytest.approx(
        plane_at(service, grid, row, column), abs=2e-3
    )
    (left, _, right, _), _, _ = own_grid_asked(asked[0])
    assert right - left < 3_100.0


@each_own_grid
@pytest.mark.parametrize("body", [XML_ERROR, b""])
def test_an_error_page_instead_of_an_own_grid_is_a_failure(
    answering: Answering, service: OwnGrid, body: bytes
) -> None:
    answering(lambda _url: body)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 50, [service.source])


@each_own_grid
@pytest.mark.parametrize(
    ("west", "east"),
    [
        pytest.param(25.0, 25.0, id="elsewhere"),
        pytest.param(0.5, 0.0, id="without its western half"),
        pytest.param(0.0, -0.1, id="without its eastern tenth"),
    ],
)
def test_an_own_grid_not_covering_the_cells_is_a_failure(
    answering: Answering, service: OwnGrid, west: float, east: float
) -> None:
    def answer(url: str) -> bytes:
        (left, bottom, right, top), across, down = own_grid_asked(url)
        width = right - left
        columns = round(width * (1 + east - west) / across)
        rows = round((top - bottom) / down)
        corner = (left + west * width, top)
        return located(geotiff(slope(rows, columns)), corner, (across, down))

    answering(answer)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 50, [service.source])


@each_own_grid
def test_an_own_grid_much_coarser_than_asked_is_a_failure(
    answering: Answering, service: OwnGrid
) -> None:
    def coarse(url: str) -> bytes:
        (left, bottom, right, top), _, _ = own_grid_asked(url)
        return located(geotiff(slope(4, 5)), (left, top), ((right - left) / 5, (top - bottom) / 4))

    answering(coarse)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 50, [service.source])


@pytest.mark.parametrize(
    ("source", "place", "extent"),
    [
        (HESSE, (10.2, 49.6), (411_000, 5_471_000, 587_000, 5_724_000)),
        (WURTTEMBERG, (10.48, 47.75), (387_999.5, 5_263_999.5, 611_000.5, 5_520_000.5)),
    ],
)
def test_an_own_grid_is_not_asked_past_its_coverage(
    answering: Answering, source: str, place: tuple[float, float], extent: Bounds
) -> None:
    # These servers refuse an area going past it, however little. Across its eastern side here
    service = own_grid(source)
    asked = answering(lambda url: own_grid_answer(url, flat(500.0)))
    side = ground_side(place[1], 6_000.0)
    grid = fetch_heights(around(*place, side, side), 64, [source])
    (left, bottom, right, top), _, _ = own_grid_asked(asked[0])
    assert extent[0] <= left < right <= extent[2]
    assert extent[1] <= bottom < top <= extent[3]
    # The cells past it stay missing, the others have their heights
    xs, ys = cell_centres(grid)
    for column in (0, 20, 63):
        east, _ = converted(service, xs[column], ys[32])
        if abs(east - extent[2]) > 200:
            assert np.isnan(grid.heights[32, column]) == (east > extent[2])
    # Nothing to ask wholly outside
    asked.clear()
    beyond = {HESSE: (10.235, 49.45), WURTTEMBERG: (10.499, 47.56)}[source]
    with pytest.raises(NoTopographyError):
        fetch_heights(around(*beyond, 300.0, 300.0), 64, [source])
    assert asked == []


@pytest.mark.parametrize("side", [3_000.0, 19_900.0])
@pytest.mark.parametrize("max_side", [50, 128])
def test_the_joins_of_the_sheets_leave_no_line_of_holes(
    answering: Answering, side: float, max_side: int
) -> None:
    # The sheets join at N 5 300 000, which is at 47.85 degrees here, and every 20 km from it
    service = own_grid(WURTTEMBERG)
    answering(lambda url: own_grid_answer(url, plane_of(service)))
    stretched = ground_side(47.85, side)
    grid = fetch_heights(around(8.0, 47.85, stretched, stretched), max_side, [WURTTEMBERG])
    assert not np.isnan(grid.heights).any()
    last = max_side - 1
    for row, column in ((0, last), (last // 2, 0), (last, last)):
        assert grid.heights[row, column] == pytest.approx(
            plane_at(service, grid, row, column), abs=2e-3
        )


def test_hesse_has_a_largest_area(answering: Answering) -> None:
    service = own_grid(HESSE)
    answering(lambda url: own_grid_answer(url, plane_of(service)))
    sources = [
        [provider.source for provider in possible_providers(own_area(service, side), 1024)]
        for side in (49_000.0, 51_000.0)
    ]
    assert HESSE in sources[0]
    assert HESSE not in sources[1]


JAPAN = "gsi_dem"
# Around Hakone: 128 cells of this size in Web Mercator
HAKONE = (139.02, 35.22)


def gsi_png(heights: Heights) -> bytes:
    """A tile of heights, written as the GSI does."""
    missing = np.isnan(heights)
    values = np.round(np.where(missing, 0.0, heights) * 100).astype(int) % (1 << 24)
    values[missing] = 1 << 23
    pixels = np.stack((values >> 16, values >> 8 & 255, values & 255), axis=-1)
    file = io.BytesIO()
    Image.fromarray(pixels.astype(np.uint8)).save(file, "PNG")
    return file.getvalue()


@dataclass
class Japan:
    """The tiles of the GSI: a ground per layer, no tile for the other layers."""

    grounds: dict[str, Ground | Exception] = field(default_factory=dict)
    # Layer, zoom, column and row of each tile asked
    asked: list[tuple[str, int, int, int]] = field(default_factory=list)

    def get(self, url: str) -> bytes:
        prefix = "https://cyberjapandata.gsi.go.jp/xyz/"
        assert url.startswith(prefix)
        assert url.endswith(".png")
        layer, *numbers = url.removeprefix(prefix).removesuffix(".png").split("/")
        zoom, column, row = map(int, numbers)
        self.asked.append((layer, zoom, column, row))
        ground = self.grounds.get(layer, http_error(404))
        if isinstance(ground, Exception):
            raise ground
        pixel = 2 * HALF_WORLD / 256 / 2**zoom
        xs = -HALF_WORLD + (column * 256 + np.arange(256) + 0.5) * pixel
        ys = HALF_WORLD - (row * 256 + np.arange(256) + 0.5) * pixel
        return gsi_png(ground(xs, ys))

    def layers(self) -> list[tuple[str, int]]:
        """The layers asked, each with its zoom, in order."""
        return list(dict.fromkeys((layer, zoom) for layer, zoom, _, _ in self.asked))


@pytest.fixture
def japan(monkeypatch: pytest.MonkeyPatch) -> Japan:
    fake = Japan()
    monkeypatch.setattr(topography_sources, "download", fake.get)
    return fake


def hakone(cell: float, side: int = 128) -> Bounds:
    """An area of square cells, their size in Web Mercator metres."""
    return around(*HAKONE, side * cell, side * cell)


ALL_LAYERS = [
    ("dem1a_png", 17),
    ("dem5a_png", 15),
    ("dem5b_png", 15),
    ("dem5c_png", 15),
    ("dem_png", 14),
]


@pytest.mark.parametrize(
    ("cell", "layers"),
    [
        # The pixels are 1.19 m wide at zoom 17, 4.78 at 15, 9.55 at 14 and 19.1 at 13
        (0.5, ALL_LAYERS),
        (1.2, ALL_LAYERS),
        (2.5, ALL_LAYERS[1:]),
        (4.8, ALL_LAYERS[1:]),
        (9.6, ALL_LAYERS[4:]),
        (19.2, [("dem_png", 13)]),
        (700.0, [("dem_png", 8)]),
    ],
)
def test_the_layers_of_japan_are_asked_in_order_at_a_useful_zoom(
    japan: Japan, cell: float, layers: list[tuple[str, int]]
) -> None:
    with pytest.raises(NoTopographyError):
        fetch_heights(hakone(cell), 128, [JAPAN])
    assert japan.layers() == layers


@pytest.mark.parametrize("cell", [1.5, 5.0, 24.0])
def test_a_slope_over_the_tiles_of_japan_stays_linear(japan: Japan, cell: float) -> None:
    area = hakone(cell, 256)

    def ground(xs: Heights, ys: Heights) -> Heights:
        # From below the sea level, in steps of a centimetre
        return -100.0 + (xs - area[0]) / 2 + (ys[:, None] - area[1]) / 3

    japan.grounds = dict.fromkeys(dict(ALL_LAYERS), ground)
    grid = fetch_heights(area, 256, [JAPAN])
    assert grid.source == JAPAN
    assert grid.heights.min() < 0
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=6e-3)
    assert len(japan.layers()) == 1
    assert len({(column, row) for _, _, column, row in japan.asked}) > 1


def test_a_layer_of_japan_without_tiles_moves_to_the_next(japan: Japan) -> None:
    japan.grounds = {"dem5b_png": flat(7.0), "dem_png": flat(9.0)}
    grid = fetch_heights(hakone(5.0), 128, [JAPAN])
    assert np.all(grid.heights == 7.0)
    assert japan.layers() == ALL_LAYERS[1:3]


def west_of(x: float, height: float) -> Ground:
    """A flat ground without heights east of x."""
    return lambda xs, ys: np.where(xs < x, height, np.nan) + np.zeros((ys.size, 1))


def test_the_layers_of_japan_are_never_mixed(japan: Japan) -> None:
    area = hakone(5.0)
    width = area[2] - area[0]
    japan.grounds = {
        "dem5a_png": west_of(area[0] + width / 4, 5.0),
        "dem5c_png": west_of(area[0] + width / 2, 6.0),
        "dem_png": lambda xs, ys: (
            np.where(xs > area[2] - width / 4, 9.0, np.nan) + np.zeros((ys.size, 1))
        ),
    }
    grid = fetch_heights(area, 128, [JAPAN])
    # The one having the most
    assert japan.layers() == ALL_LAYERS[1:]
    assert np.nanmin(grid.heights) == np.nanmax(grid.heights) == 6.0
    assert grid.missing == pytest.approx(0.5, abs=0.02)


def test_a_missing_tile_of_japan_is_a_hole(japan: Japan, monkeypatch: pytest.MonkeyPatch) -> None:
    japan.grounds = {"dem_png": flat(9.0)}
    area = hakone(24.0, 256)
    fetch_heights(area, 256, [JAPAN])
    _, zoom, column, row = max(japan.asked)

    def get(url: str) -> bytes:
        if url.endswith(f"/{zoom}/{column}/{row}.png"):
            raise http_error(404)
        return japan.get(url)

    monkeypatch.setattr(topography_sources, "download", get)
    grid = fetch_heights(area, 256, [JAPAN])
    span = 2 * HALF_WORLD / 2**zoom
    left, top = -HALF_WORLD + column * span, HALF_WORLD - row * span
    xs, ys = cell_centres(grid)
    in_the_tile = np.logical_and.outer(ys < top, xs > left)
    missing = np.isnan(grid.heights)
    assert missing[in_the_tile].all()
    # And at most the cells whose four pixels reach it
    assert in_the_tile.sum() <= missing.sum() <= in_the_tile.sum() + 2 * 256
    assert np.all(grid.heights[~missing] == 9.0)


@pytest.mark.parametrize("failure", [http_error(500), TimeoutError()])
def test_a_failing_layer_of_japan_moves_to_the_next(japan: Japan, failure: Exception) -> None:
    japan.grounds = {"dem5a_png": failure, "dem5b_png": flat(7.0)}
    assert np.all(fetch_heights(hakone(5.0), 128, [JAPAN]).heights == 7.0)


def test_a_failure_of_japan_is_not_taken_for_no_height(japan: Japan) -> None:
    japan.grounds = {"dem5a_png": http_error(503)}
    with pytest.raises(TopographyFailedError, match="HTTP 503"):
        fetch_heights(hakone(5.0), 128, [JAPAN])


@pytest.mark.parametrize("code", [429, 503])
def test_japan_is_left_alone_once_it_refuses(
    japan: Japan, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    japan.grounds = {"dem5b_png": flat(7.0), "dem_png": flat(9.0)}
    slow = threading.Event()

    def get(url: str) -> bytes:
        first = not japan.asked
        with contextlib.suppress(urllib.error.HTTPError):
            japan.get(url)
        if first:
            # Still running when another tile is refused
            slow.wait(0.3)
            return gsi_png(np.zeros((256, 256)))
        raise http_error(code)

    monkeypatch.setattr(topography_sources, "download", get)
    with pytest.raises(TopographyFailedError, match=f"HTTP {code}"):
        fetch_heights(hakone(4.8, 1024), 1024, [JAPAN])
    # The tiles already started, out of 25 or more, and no other layer
    assert japan.layers() == [("dem5a_png", 15)]
    assert len(japan.asked) <= topography_sources.TILE_WORKERS


def test_a_refusal_keeps_the_partial_layer_found_before(japan: Japan) -> None:
    area = hakone(5.0)
    japan.grounds = {
        "dem5a_png": west_of((area[0] + area[2]) / 2, 5.0),
        "dem5b_png": http_error(429),
        "dem5c_png": flat(6.0),
    }
    grid = fetch_heights(area, 128, [JAPAN])
    assert japan.layers() == ALL_LAYERS[1:3]
    assert np.nanmin(grid.heights) == np.nanmax(grid.heights) == 5.0


@pytest.mark.parametrize("cell", [4.8, 9.5, 19.0, 37.0, 38.0, 75.0])
def test_japan_gets_few_requests_per_layer(japan: Japan, cell: float) -> None:
    # Up to twice as many pixels as cells: 1024 cells may be over more than 8 x 8 tiles
    japan.grounds = {"dem5b_png": flat(7.0), "dem_png": flat(9.0)}
    area = hakone(cell, 1024)
    assert JAPAN in [provider.source for provider in possible_providers(area, 1024)]
    grid = fetch_heights(area, 1024, [JAPAN])
    assert not np.isnan(grid.heights).any()
    requests = Counter((layer, zoom) for layer, zoom, _, _ in japan.asked)
    assert max(requests.values()) <= 64


def test_no_tile_of_japan_is_asked_for_the_cells_outside_its_boxes(japan: Japan) -> None:
    # Across the northern side of the box ending at 45.52 N
    japan.grounds = {"dem_png": flat(9.0)}
    area = around(142.0, 45.52, 20_000.0, 20_000.0)
    grid = fetch_heights(area, 128, [JAPAN])
    covered = inside(grid, (139.40, 41.60, 145.80, 45.52))
    assert np.array_equal(~np.isnan(grid.heights), covered)
    _, _, _, north = mercator((139.40, 41.60, 145.80, 45.52))
    for _, zoom, _, row in japan.asked:
        assert HALF_WORLD - (row + 1) * 2 * HALF_WORLD / 2**zoom < north


@pytest.mark.parametrize(
    "body",
    [
        b"<html>maintenance</html>",
        b"",
        gsi_png(slope(256, 256))[:2_000],
        gsi_png(np.zeros((128, 256))),
    ],
)
def test_a_damaged_tile_of_japan_is_a_failure(answering: Answering, body: bytes) -> None:
    answering(lambda _url: body)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(hakone(24.0), 128, [JAPAN])


def test_the_heights_of_a_japanese_pixel() -> None:
    pixels = np.zeros((256, 256, 3), np.uint8)
    # As in the specification of the GSI, with a resolution of a centimetre
    pixels[0, :4] = [(0, 2, 16), (128, 0, 0), (255, 255, 255), (5, 192, 228)]
    file = io.BytesIO()
    Image.fromarray(pixels).save(file, "PNG")
    heights = topography_formats.decode_gsi_png(file.getvalue())
    assert heights[0, [0, 2, 3]] == pytest.approx([5.28, -0.01, 3770.60])
    assert np.isnan(heights[0, 1])
    assert np.count_nonzero(np.isnan(heights)) == 1
