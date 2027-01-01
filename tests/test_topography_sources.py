from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import http.client
import io
import logging
import math
import socket
import threading
import time
import urllib.error
import urllib.parse
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, override

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_back.basemap import (
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS
from opengeodeweb_back.basemap.topography_formats import NotHeightsError
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    download,
    download_range,
    fetch_heights,
    possible_providers,
)
from tests.topography_helpers import (
    CHAMONIX,
    IGN,
    IGN_HOST,
    SECOND,
    SECOND_HOST,
    XML_ERROR,
    Answering,
    FakeServers,
    Ground,
    Heights,
    around,
    cell_centres,
    cell_size,
    cells_of,
    downloading,
    fetch_either,
    flat,
    geotiff,
    grid_asked,
    heights_with,
    http_error,
    missing_cells,
    on_cells,
    place_of,
    placed,
    slope,
    sloping_from,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from opengeodeweb_back.basemap.topography_grid import Cells
    from opengeodeweb_back.basemap.topography_services import Connection, Provider
    from opengeodeweb_back.basemap.topography_store import Found

# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

IGN_MISSING = -99999.0
# Asked per cell
IGN_ROWS, IGN_COLUMNS = 4, 2
IGN_CREDIT = "IGN - RGE ALTI, 2024, Licence Ouverte 2.0 (modified)"
# No deadline
IN_TIME = math.inf
LONDON = around(-0.12, 51.5, 10_000.0, 5_000.0)


def with_gap(height: float, gap: tuple[slice, slice], missing: float = IGN_MISSING) -> Ground:
    """A flat ground without heights in some rows and columns of cells of the IGN."""

    def ground(xs: Heights, ys: Heights) -> Heights:
        heights = np.full((ys.size // IGN_ROWS, xs.size // IGN_COLUMNS), height)
        heights[gap] = missing
        return heights.repeat(IGN_ROWS, axis=0).repeat(IGN_COLUMNS, axis=1)

    return ground


def test_ign_heights_inside_france(servers: FakeServers) -> None:
    servers.ign = sloping_from(cells_of(CHAMONIX, 100))
    grid = fetch_either(CHAMONIX, 100)

    assert grid.heights.shape == (50, 100)
    assert grid.heights.dtype == np.float64
    assert grid.bounds_3857 == pytest.approx(cells_of(CHAMONIX, 100))
    # North row first: the highest heights
    assert grid.heights[0, 0] > grid.heights[-1, 0]
    assert grid.heights == pytest.approx(servers.ign(*cell_centres(grid)), rel=1e-6)
    # Metres of Web Mercator are shorter on the ground
    _, south, _, north = grid.bounds_3857
    stretch = math.cosh((south + north) / 2 / EARTH_RADIUS)
    assert grid.spacing == pytest.approx(cell_size(CHAMONIX, 100) / stretch, rel=1e-6)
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
        "HEIGHT": "200",
        "FORMAT": "image/x-bil;bits=32",
    }


def repeating_rows(xs: Heights, ys: Heights) -> Heights:
    """A regular slope, as a server taking the nearest row of a coarser grid answers it.

    About one row of pixels in four repeats the one above.
    """
    rows = (np.arange(ys.size) * 0.73).astype(int) / 0.73 / ys.size
    heights: Heights = 1000.0 + 1000.0 * rows[:, None] + np.arange(xs.size) / xs.size
    return heights


def ask_ign_for(monkeypatch: pytest.MonkeyPatch, rows: int, columns: int) -> None:
    """Only the IGN, asked for other numbers of pixels per cell."""
    ign = topography_providers.NATIONAL_PROVIDERS[0]
    assert isinstance(ign, topography_services.CellsProvider)
    changed = dataclasses.replace(ign, pixels_per_cell=(rows, columns))
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))


def uneven_steps(servers: FakeServers) -> float:
    """How far a step between two rows is from the mean one, as a part of it, at the most."""
    servers.ign = repeating_rows
    heights = fetch_either(CHAMONIX, 100).heights
    assert heights.shape == (50, 100)
    steps = -np.diff(heights, axis=0)
    return float(np.abs(steps / steps.mean() - 1).max())


def test_rows_repeated_by_the_ign_give_no_steps(servers: FakeServers) -> None:
    pixels = repeating_rows(np.zeros(200), np.zeros(200))
    assert (np.diff(pixels, axis=0) == 0).all(axis=1).any()
    assert uneven_steps(servers) < 0.1


def test_two_rows_per_cell_would_leave_steps(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask_ign_for(monkeypatch, 2, 2)
    assert uneven_steps(servers) > 0.3


@pytest.mark.parametrize(("rows", "columns"), [(1, 1), (2, 2), (4, 2), (2, 4), (3, 1)])
def test_the_pixels_asked_follow_the_provider(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, rows: int, columns: int
) -> None:
    ask_ign_for(monkeypatch, rows, columns)
    servers.ign = sloping_from(cells_of(CHAMONIX, 100))
    grid = fetch_either(CHAMONIX, 100)
    (query,) = servers.queries
    assert (query["WIDTH"], query["HEIGHT"]) == (str(100 * columns), str(50 * rows))
    assert grid.heights == pytest.approx(servers.ign(*cell_centres(grid)), rel=1e-6)


def test_a_cell_of_the_ign_needs_half_of_its_pixels(servers: FakeServers) -> None:
    def holes(xs: Heights, ys: Heights) -> Heights:
        heights = np.full((ys.size, xs.size), 1000.0)
        heights[80:82, 60:62] = IGN_MISSING  # 4 of the 8 pixels of a cell
        heights[100:102, 70:72] = IGN_MISSING  # 5 of another
        heights[102, 70] = IGN_MISSING
        return heights

    servers.ign = holes
    heights = fetch_either(CHAMONIX, 100).heights
    assert missing_cells(heights) == [[25, 35]]
    assert heights[20, 30] == 1000.0


@pytest.mark.parametrize(("max_side", "requests"), [(512, 1), (1024, 4)])
def test_the_ign_is_asked_by_blocks_of_pixels(
    servers: FakeServers, max_side: int, requests: int
) -> None:
    area = on_cells(around(6.87, 45.92, 10_000.0, 10_000.0), max_side)
    servers.ign = sloping_from(area)
    assert IGN in [provider.source for provider in possible_providers(area, max_side)]
    grid = fetch_either(area, max_side)

    assert servers.hosts == [IGN_HOST] * requests
    # It refuses more than 5010, and answers larger requests too late
    sizes = {(query["WIDTH"], query["HEIGHT"]) for query in servers.queries}
    assert sizes == {(str(512 * IGN_COLUMNS), str(512 * IGN_ROWS))}
    assert grid.heights.shape == (max_side, max_side)
    assert grid.heights == pytest.approx(servers.ign(*cell_centres(grid)), abs=1e-3)


@pytest.mark.parametrize("missing", [IGN_MISSING, math.nan])
def test_a_complete_second_wins_over_a_partial_first(servers: FakeServers, missing: float) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :10], missing)
    servers.second = flat(7.0)
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    # Nothing is left of the first
    assert np.all(grid.heights == 7.0)
    assert (grid.source, grid.name) == (SECOND, "Second")
    assert (grid.attribution, grid.height_reference) == ("Second credit", "Second reference")


def test_a_partial_answer_is_used_with_its_holes(servers: FakeServers) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :10])
    servers.second = flat(math.nan)
    grid = fetch_either(CHAMONIX, 100)

    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    assert (grid.source, grid.attribution) == (IGN, IGN_CREDIT)
    assert np.all(np.isnan(grid.heights[:, :10]))
    assert np.all(grid.heights[:, 10:] == 1000.0)


@pytest.mark.parametrize(
    ("ign_gap", "second_gap", "source"), [(20, 10, SECOND), (10, 20, IGN), (10, 10, IGN)]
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
    partial = with_gap(7.0, np.s_[:, :10])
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

    monkeypatch.setattr(topography_sources, "download", downloading(get))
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

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 2)
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == SECOND


def test_a_partial_answer_is_used_at_the_deadline(
    servers: FakeServers, hanging_host: list[str]
) -> None:
    hanging_host.append(SECOND_HOST)
    servers.ign = with_gap(1000.0, np.s_[:, :10])
    servers.second = flat(7.0)
    grid = fetch_either(CHAMONIX, 100)
    assert (grid.source, grid.failed_sources) == (IGN, (SECOND,))


def test_a_source_not_asked_in_time_is_told(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    servers.ign = with_gap(1000.0, np.s_[:, :10])
    ask = vars(topography_sources)["_provider_heights"]
    now = time.monotonic

    def late(provider: Provider, cells: Cells, connection: Connection) -> Found:
        found: Found = ask(provider, cells, connection)
        monkeypatch.setattr(time, "monotonic", lambda: now() + 1_000.0)
        return found

    monkeypatch.setattr(topography_sources, "_provider_heights", late)
    with caplog.at_level(logging.WARNING):
        assert fetch_either(CHAMONIX, 100).failed_sources == (SECOND,)
    assert servers.hosts == [IGN_HOST]
    assert caplog.messages == ["Not asked, as no time was left: Second"]


@pytest.mark.parametrize(
    ("ign", "second", "source", "failed"),
    [
        (http_error(503), flat(7.0), SECOND, (IGN,)),
        (with_gap(1000.0, np.s_[:, :10]), TimeoutError(), IGN, (SECOND,)),
        (with_gap(1000.0, np.s_[:, :10]), flat(math.nan), IGN, ()),
        # Not asked, as it is not needed
        (flat(1000.0), http_error(503), IGN, ()),
    ],
)
def test_the_sources_that_failed_are_told(
    servers: FakeServers,
    ign: Ground | Exception,
    second: Ground | Exception,
    source: str,
    failed: tuple[str, ...],
) -> None:
    servers.ign, servers.second = ign, second
    grid = fetch_either(CHAMONIX, 100)
    assert (grid.source, grid.failed_sources) == (source, failed)


def test_outside_france_ign_is_not_asked(servers: FakeServers) -> None:
    servers.ign = flat(1.0)
    servers.second = flat(7.0)
    assert fetch_either(LONDON, 100).source == SECOND
    assert servers.hosts == [SECOND_HOST]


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
    with pytest.raises(NoTopographyError, match="No height in this area"):
        fetch_either(CHAMONIX, 100)
    assert servers.hosts == [IGN_HOST, SECOND_HOST]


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
        assert download(f"{address}/", 4, IN_TIME) == b"body"

    (headers,) = received
    assert headers["User-Agent"] == USER_AGENT
    assert {name.lower() for name in headers} == {
        "host",
        "user-agent",
        "accept-encoding",
        "connection",
    }


@contextlib.contextmanager
def range_server(
    received: list[Message], status: int, headers: dict[str, str], body: bytes
) -> Iterator[str]:
    """The address of a server giving the same answer to any request."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append(self.headers)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            with contextlib.suppress(OSError):  # the client may leave before the end
                for start in range(0, len(body), 1 << 16):
                    self.wfile.write(body[start : start + (1 << 16)])
                    sent[0] += 1

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    sent = [0]
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/file.tif"
        finally:
            server.shutdown()
            thread.join()
    # Far from the whole of a large file
    assert sent[0] <= 200


def test_a_part_of_a_file_is_asked() -> None:
    received: list[Message] = []
    headers = {"Content-Range": "bytes 100-103/9000"}
    with range_server(received, 206, headers, b"body") as address:
        assert download_range(address, 100, 4, IN_TIME) == b"body"
    (asked,) = received
    assert asked["Range"] == "bytes=100-103"
    assert asked["User-Agent"] == USER_AGENT


def test_the_end_of_a_file_is_shorter() -> None:
    headers = {"Content-Range": "bytes 100-103/104"}
    with range_server([], 206, headers, b"body") as address:
        assert download_range(address, 100, 50, IN_TIME) == b"body"


@pytest.mark.parametrize("body", [b"", b"bod"])
def test_a_part_cut_short_is_a_failed_connection(body: bytes) -> None:
    headers = {"Content-Range": "bytes 100-103/9000"}
    with (
        range_server([], 206, headers, body) as address,
        pytest.raises(http.client.IncompleteRead),
    ):
        download_range(address, 100, 4, IN_TIME)


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        pytest.param(200, {}, id="whole file"),
        pytest.param(206, {}, id="unknown part"),
        pytest.param(206, {"Content-Range": "bytes 0-3/9000"}, id="another part"),
        pytest.param(206, {"Content-Range": "bytes 100-9000/9000"}, id="larger part"),
        pytest.param(206, {"Content-Range": "bytes 100-101/9000"}, id="smaller part"),
        pytest.param(206, {"Content-Range": "bytes 100-101/*"}, id="smaller part of any size"),
        pytest.param(206, {"Content-Range": "bytes 100-99/9000"}, id="nothing"),
    ],
)
def test_another_part_than_asked_is_refused_without_reading_it(
    status: int, headers: dict[str, str]
) -> None:
    with (
        range_server([], status, headers, bytes(1 << 26)) as address,
        pytest.raises(NotHeightsError),
    ):
        download_range(address, 100, 4, IN_TIME)


@pytest.mark.parametrize("headers", [{}, {"Content-Length": str(1 << 26)}])
def test_a_body_larger_than_any_true_one_is_not_read(headers: dict[str, str]) -> None:
    with (
        range_server([], 200, headers, bytes(1 << 26)) as address,
        pytest.raises(NotHeightsError),
    ):
        download(address, 1 << 16, IN_TIME)


@pytest.mark.parametrize("has_length", [True, False])
def test_a_body_as_large_as_allowed_is_read(*, has_length: bool) -> None:
    body = bytes(1 << 20)
    headers = {"Content-Length": str(len(body))} if has_length else {}
    with range_server([], 200, headers, body) as address:
        assert download(address, len(body), IN_TIME) == body
        with pytest.raises(NotHeightsError):
            download(address, len(body) - 1, IN_TIME)


def test_a_body_cut_short_is_a_failed_connection() -> None:
    with (
        range_server([], 200, {"Content-Length": "5"}, b"body") as address,
        pytest.raises(http.client.IncompleteRead),
    ):
        download(address, 100, IN_TIME)


@pytest.mark.usefixtures("unexpected_errors_handled")
def test_after_an_unexpected_error_the_next_is_used(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    servers.second = flat(20.0)
    # A chunk of a negative size
    with range_server([], 200, {"Transfer-Encoding": "chunked"}, b"-5\r\nbody\r\n") as address:

        def get(url: str) -> bytes:
            return download(address, 100, IN_TIME) if IGN_HOST in url else servers.get(url)

        monkeypatch.setattr(topography_sources, "download", downloading(get))
        grid = fetch_either(CHAMONIX, 100)
    assert (grid.source, grid.failed_sources) == (SECOND, (IGN,))
    # With the place of the error, which may be ours
    (unexpected, told) = caplog.records
    assert unexpected.exc_info is not None
    assert unexpected.exc_info[0] is ValueError
    assert told.getMessage() == "IGN RGE ALTI failed (ValueError)"


@pytest.mark.usefixtures("unexpected_errors_handled")
def test_an_unexpected_error_alone_is_a_failure(servers: FakeServers) -> None:
    servers.ign = servers.second = ZeroDivisionError()
    with pytest.raises(TopographyFailedError, match="Second failed \\(ZeroDivisionError\\)"):
        fetch_either(CHAMONIX, 100)


def test_the_body_of_a_redirect_is_not_read() -> None:
    received: list[Message] = []
    headers = {"Location": "/file.tif"}
    with range_server(received, 302, headers, bytes(1 << 26)) as address:
        # Always the same one
        with pytest.raises(urllib.error.HTTPError) as raised:
            download(address, 4, IN_TIME)
        raised.value.close()
    assert len(received) > 1


@contextlib.contextmanager
def late_server(clock: list[float], before: bytes) -> Iterator[str]:
    """The address of a server whose answer ends past the time 10 of a clock."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.wfile.write(before)
            clock[0] = 11.0
            rest = b"HTTP/1.0 206 \r\nContent-Range: bytes 0-3/4\r\n\r\nbody"[len(before) :]
            with contextlib.suppress(OSError):
                self.wfile.write(rest)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/file.tif"
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "get",
    [
        pytest.param(lambda url: download(url, 100, 10.0), id="body"),
        pytest.param(lambda url: download_range(url, 0, 4, 10.0), id="part"),
    ],
)
@pytest.mark.parametrize(
    "before",
    [
        b"HTTP/1.0 206 \r\nContent-Range: bytes 0-3/4\r\n\r\nbo",
        b"HTTP/1.0 206 \r\nContent-R",
        b"HTTP",
    ],
    ids=["in the body", "in the headers", "in the status"],
)
def test_an_answer_still_coming_at_the_deadline_is_left(
    monkeypatch: pytest.MonkeyPatch, get: Callable[[str], bytes], before: bytes
) -> None:
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with late_server(clock, before) as address, pytest.raises(TimeoutError):
        get(address)


@pytest.mark.parametrize(("left", "longest"), [(3.0, 3.0), (25.0, 10.0)])
def test_a_silent_server_is_not_waited_for_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch, left: float, longest: float
) -> None:
    waits: list[float | None] = []
    settimeout = socket.socket.settimeout

    def noted(self: socket.socket, value: float | None) -> None:
        waits.append(value)
        settimeout(self, value)

    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(socket.socket, "settimeout", noted)
    with range_server([], 200, {}, b"body") as address:
        assert download(address, 4, left) == b"body"
    assert {wait for wait in waits if wait is not None} == {longest}


def test_a_redirect_to_another_host_is_refused() -> None:
    received: list[Message] = []
    elsewhere: list[Message] = []
    with (
        local_server(elsewhere) as other,
        local_server(received, "/area", f"{other}/area") as address,
        pytest.raises(urllib.error.HTTPError) as raised,
    ):
        download(f"{address}/area", 4, IN_TIME)
    raised.value.close()

    assert raised.value.code == 302
    assert len(received) == 1
    assert elsewhere == []


def test_a_redirect_within_the_host_is_followed() -> None:
    received: list[Message] = []
    with local_server(received, "/area", "/moved") as address:
        assert download(f"{address}/area", 4, IN_TIME) == b"body"
    assert len(received) == 2


def test_a_small_hole_inside_is_kept(answering: Answering) -> None:
    def hole(pixels: Heights) -> None:
        pixels[40:44, 60:62] = -9999.0

    heights = heights_with(answering, hole)
    assert missing_cells(heights) == [[20, 30], [21, 30]]
    whole = heights_with(answering, lambda _pixels: None)
    assert np.array_equal(heights[~np.isnan(heights)], whole[~np.isnan(heights)])


def test_a_small_hole_does_not_ask_the_next(servers: FakeServers) -> None:
    servers.ign = with_gap(1000.0, np.s_[20:22, 30:31])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == IGN
    assert servers.hosts == [IGN_HOST]


@pytest.mark.parametrize(("row", "column"), [(0, 25), (49, 25), (25, 0), (25, 99)])
def test_a_missing_cell_on_the_edge_moves_to_the_next(
    servers: FakeServers, row: int, column: int
) -> None:
    servers.ign = with_gap(1000.0, np.s_[row : row + 1, column : column + 1])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == SECOND


@pytest.mark.parametrize(("cells", "source"), [(50, IGN), (51, SECOND)])
def test_more_than_a_hundredth_missing_moves_to_the_next(
    servers: FakeServers, cells: int, source: str
) -> None:
    # Of 5000 cells
    servers.ign = with_gap(1000.0, np.s_[10:11, 5 : 5 + cells])
    servers.second = flat(7.0)
    assert fetch_either(CHAMONIX, 100).source == source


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


def test_a_tiff_of_two_bands_moves_to_the_next(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers.second = flat(7.0)

    def get(url: str) -> bytes:
        if SECOND_HOST in url:
            return servers.get(url)
        return placed(url, geotiff(slope(*grid_asked(url)[1:]), bands=[32, 32]))

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    assert fetch_heights(place_of("ahn_dtm"), 50, ["ahn_dtm", SECOND]).source == SECOND


def test_only_agreed_sources_are_contacted(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts: list[str | None] = []

    def failing(url: str) -> bytes:
        hosts.append(urllib.parse.urlsplit(url).hostname)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", downloading(failing))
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
    with pytest.raises(NoTopographyError, match="None of the chosen sources can be asked"):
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

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    with pytest.raises(TopographyFailedError, match="AHN"):
        fetch_heights(around(5.0, 51.3, 4_000.0, 4_000.0), 10, ["ahn_dtm", "dhmv_dtm"])
