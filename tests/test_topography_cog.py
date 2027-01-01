from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import json
import math
import threading
import time
import urllib.error
from collections import Counter
from typing import TYPE_CHECKING, Literal

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_back.basemap import (
    topography_cog,
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_tiles import HALF_WORLD
from opengeodeweb_back.basemap.topography_formats import NotHeightsError
from opengeodeweb_back.basemap.topography_grid import cells_around
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    fetch_heights,
    possible_providers,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy_corners
from tests.cog_helpers import (
    AUSTRIA,
    COG_SERVICES,
    DEFLATE,
    LERC,
    LUXEMBOURG,
    LZW,
    NEW_ZEALAND,
    NO_COMPRESSION,
    SWITZERLAND,
    UNITED_STATES,
    WALES,
    FileServer,
    VirtualCog,
    cog_service,
    lerc,
)
from tests.topography_helpers import (
    around,
    cell_centres,
    converted,
    downloading,
    flat,
    ground_side,
    http_error,
    mercator,
    own_area,
    plane_at,
    plane_of,
    reading,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.topography_helpers import Bounds, Ground, OwnGrid

# The reading is tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

each_service = pytest.mark.parametrize("service", COG_SERVICES, ids=lambda service: service.source)
# Of a range: what is read of a file at once
LARGEST_RANGE = 1 << 21

type Serving = Callable[[OwnGrid, Ground], FileServer]


@pytest.fixture
def serving(monkeypatch: pytest.MonkeyPatch) -> Serving:
    """Makes the files of a service answer, and no other server."""

    def install(service: OwnGrid, ground: Ground) -> FileServer:
        server = FileServer(service, ground)
        monkeypatch.setattr(topography_sources, "download", downloading(server.get))
        monkeypatch.setattr(topography_sources, "download_range", reading(server.get_range))
        return server

    return install


def provider_of(source: str) -> topography_services.Provider:
    (provider,) = (
        entry for entry in topography_providers.NATIONAL_PROVIDERS if entry.source == source
    )
    return dataclasses.replace(provider, status="verified", exportable=True)


def area_at(longitude: float, latitude: float, side: float) -> Bounds:
    """A square area, its side in metres on the ground."""
    stretched = ground_side(latitude, side)
    return around(longitude, latitude, stretched, stretched)


@each_service
@pytest.mark.parametrize("side", [100.0, 4_000.0])
def test_the_heights_of_the_files_are_at_their_place(
    serving: Serving, service: OwnGrid, side: float
) -> None:
    server = serving(service, plane_of(service))
    # Not finer than the heights of the United States
    side = max(side, 600.0) if service.source == UNITED_STATES else side
    grid = fetch_heights(own_area(service, side), 50, [service.source])

    assert grid.source == service.source
    assert grid.heights.shape == (50, 50)
    assert not np.isnan(grid.heights).any()
    for row, column in ((0, 0), (0, 49), (49, 0), (49, 49), (24, 25), (10, 40)):
        # In millimetres: a shift of a tenth of a metre would show
        assert grid.heights[row, column] == pytest.approx(
            plane_at(service, grid, row, column), abs=2e-3
        )
    # Parts of the files, never a whole one
    assert server.asked
    assert server.largest_range <= LARGEST_RANGE


@pytest.mark.parametrize(
    ("service", "cell"),
    [
        pytest.param(service, cell, id=f"{service.source}-{cell}")
        for service in COG_SERVICES
        for cell in (5.0, 33.0, 140.0, 520.0, 1_100.0)
        # Larger areas need more Swiss files than allowed, and the American heights are every 8 m
        if {SWITZERLAND: cell <= 33.0, UNITED_STATES: cell > 5.0}.get(service.source, True)
    ],
)
def test_the_smaller_copies_are_at_their_place(
    serving: Serving, service: OwnGrid, cell: float
) -> None:
    server = serving(service, plane_of(service))
    grid = fetch_heights(own_area(service, 64 * cell, 64), 64, [service.source])
    read = {level for file in server.files.values() if file for level in file.levels_read}
    assert 0 not in read or cell == 5.0
    for row, column in ((5, 5), (5, 58), (58, 5), (31, 33)):
        expected = plane_at(service, grid, row, column)
        next_one = plane_at(service, grid, row, column + 1)
        found = grid.heights[row, column]
        # Missing where a single file ends. Half a pixel away would show
        assert np.isnan(found) or found == pytest.approx(
            expected, abs=max(abs(next_one - expected) / 50, 5e-3)
        )
    assert not np.isnan(grid.heights[31, 33])


@each_service
def test_few_requests_are_enough(serving: Serving, service: OwnGrid) -> None:
    server = serving(service, plane_of(service))
    fetch_heights(own_area(service), 1024, [service.source])
    assert len(server.asked) <= 200
    # The directories are read by blocks, each once
    assert len(set(server.asked)) == len(server.asked)


@pytest.mark.parametrize(
    ("cell", "level"),
    [(0.7, 0), (1.9, 0), (2.1, 1), (6.5, 2), (9.0, 3), (100.0, 6), (290.0, 8)],
)
def test_the_coarsest_level_not_coarser_than_the_cells_is_read(
    serving: Serving, cell: float, level: int
) -> None:
    service = cog_service(AUSTRIA)
    server = serving(service, plane_of(service))
    grid = fetch_heights(own_area(service, 64 * cell, 64), 64, [AUSTRIA])
    read = {level for file in server.files.values() if file for level in file.levels_read}
    assert read == {level}
    assert grid.heights[5, 60] == pytest.approx(plane_at(service, grid, 5, 60), abs=5e-3)


@pytest.mark.parametrize(
    ("source", "place", "side"),
    [
        # Across the corner of four files each
        pytest.param(AUSTRIA, (12.349192, 46.937986), 3_000.0, id="Austria"),
        pytest.param(SWITZERLAND, (7.438632, 46.951083), 1_500.0, id="Switzerland"),
        pytest.param(NEW_ZEALAND, (174.868551, -41.48244), 3_000.0, id="New Zealand"),
        pytest.param(UNITED_STATES, (-105.0, 40.0), 3_000.0, id="United States"),
    ],
)
@pytest.mark.parametrize("max_side", [64, 300])
def test_the_joins_of_the_files_leave_no_line(
    serving: Serving,
    source: str,
    place: tuple[float, float],
    side: float,
    max_side: int,
) -> None:
    service = dataclasses.replace(cog_service(source), place=place)
    server = serving(service, plane_of(service))
    grid = fetch_heights(area_at(*place, side), max_side, [source])
    assert len(server.files) == 4
    assert not np.isnan(grid.heights).any()
    # Linear everywhere: each height is the mean of the ones on both sides
    heights = grid.heights
    step = np.abs(np.diff(heights)).max()
    # The last pixels of the smaller Austrian copies are only partly inside the file
    most = step / 3 if source == AUSTRIA else 5e-3
    assert heights[1:-1] == pytest.approx((heights[:-2] + heights[2:]) / 2, abs=most)
    assert heights[:, 1:-1] == pytest.approx((heights[:, :-2] + heights[:, 2:]) / 2, abs=most)
    middle = max_side // 2
    assert heights[middle, middle] == pytest.approx(
        plane_at(service, grid, middle, middle), abs=5e-3
    )


def test_a_missing_file_is_a_gap(serving: Serving) -> None:
    place = (-105.0, 39.5)
    service = dataclasses.replace(cog_service(UNITED_STATES), place=place)
    server = serving(service, plane_of(service))
    server.change = lambda url, file: None if "w106" in url else file
    grid = fetch_heights(area_at(*place, 3_000.0), 64, [UNITED_STATES])
    missing = np.isnan(grid.heights)
    west_of_the_file = cell_centres(grid)[0] < around(*place, 0.0, 0.0)[0]
    assert np.array_equal(missing, np.broadcast_to(west_of_the_file, missing.shape))
    assert 0 < np.count_nonzero(west_of_the_file) < west_of_the_file.size


@pytest.mark.parametrize("source", [AUSTRIA, SWITZERLAND, WALES, LUXEMBOURG])
def test_a_file_known_to_exist_is_not_a_gap(serving: Serving, source: str) -> None:
    server = serving(cog_service(source), flat(1.0))
    server.change = lambda _url, _file: None
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(cog_service(source)), 64, [source])


def test_one_missing_austrian_file_is_a_failure(serving: Serving) -> None:
    # Across the corner of four files
    server = serving(cog_service(AUSTRIA), flat(1.0))
    server.change = lambda url, file: None if url.endswith("N2600000E4450000.tif") else file
    with pytest.raises(TopographyFailedError):
        fetch_heights(area_at(12.349192, 46.937986, 3_000.0), 64, [AUSTRIA])


def test_no_austrian_file_is_asked_where_there_is_none(serving: Serving) -> None:
    # In Bavaria, in the box of the provider
    server = serving(cog_service(AUSTRIA), flat(1.0))
    with pytest.raises(NoTopographyError):
        fetch_heights(area_at(11.6, 48.6, 4_000.0), 64, [AUSTRIA])
    assert server.asked == []


WITNESSES = [(NEW_ZEALAND, "BQ31.tiff"), (UNITED_STATES, "USGS_13_n40w106.tif")]


@pytest.mark.parametrize(("source", "witness"), WITNESSES)
def test_missing_files_are_the_sea_while_others_exist(
    serving: Serving, source: str, witness: str
) -> None:
    server = serving(cog_service(source), flat(1.0))
    server.change = lambda url, file: file if url.endswith(witness) else None
    places = {NEW_ZEALAND: (172.5, -42.0), UNITED_STATES: (-70.0, 30.0)}
    with pytest.raises(NoTopographyError):
        fetch_heights(area_at(*places[source], 4_000.0), 64, [source])
    # Only the start of it
    assert [length for url, _, length in server.asked if url.endswith(witness)] == [1]


@pytest.mark.parametrize(("source", "witness"), WITNESSES)
def test_missing_files_are_a_failure_when_they_all_are(
    serving: Serving, source: str, witness: str
) -> None:
    server = serving(cog_service(source), flat(1.0))
    server.change = lambda _url, _file: None
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(cog_service(source)), 64, [source])
    assert any(url.endswith(witness) for url, _, _ in server.asked)


def test_heights_of_a_file_above_any_ground_are_gaps(serving: Serving) -> None:
    service = cog_service(AUSTRIA)
    middle, _ = converted(service, *around(*service.place, 0.0, 0.0)[:2])
    serving(
        service, lambda xs, ys: np.where(xs < middle, 9_001.0, 8_849.0) + np.zeros((ys.size, 1))
    )
    heights = fetch_heights(own_area(service), 50, [AUSTRIA]).heights
    assert np.isnan(heights[:, :22]).all()
    assert np.all(heights[:, 28:] == 8_849.0)


@pytest.mark.parametrize(("side", "listed"), [(4_000.0, True), (9_500.0, False)])
def test_too_many_files_skip_the_provider(serving: Serving, side: float, *, listed: bool) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))
    area = own_area(service, side)
    assert (
        SWITZERLAND in [provider.source for provider in possible_providers(area, 128)]
    ) is listed
    if listed:
        assert fetch_heights(area, 128, [SWITZERLAND]).source == SWITZERLAND
        assert len(server.files) <= 64
    else:
        with pytest.raises(NoTopographyError):
            fetch_heights(area, 128, [SWITZERLAND])
        assert server.asked == []
        assert server.lists == []


def test_large_cells_on_the_side_of_the_box_may_need_too_many_files() -> None:
    # The box of Switzerland has 21 columns and 5 rows of the cells of this area, 1.7 km wide on the
    # ground: they are in 306 files
    area = around(5.1314361, 47.5712925, 282_899.4, 5_658.0)
    assert SWITZERLAND not in [provider.source for provider in possible_providers(area, 128)]


@pytest.mark.parametrize("source", [AUSTRIA, SWITZERLAND, UNITED_STATES, NEW_ZEALAND])
def test_a_surface_never_takes_too_many_files(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    provider = provider_of(source)
    assert isinstance(provider, topography_services.FilesProvider)
    listed: list[int] = []

    def addresses(self: object, places: list[tuple[int, int]], *_: object) -> dict[object, str]:
        del self
        files = getattr(provider, "files", None)
        listed.append(len([place for place in places if files is None or place in files]))
        return {}

    monkeypatch.setattr(type(provider), "_addresses", addresses)
    west, south, east, north = mercator(provider.areas[0])
    offered = 0
    for size in (60.0, 300.0, 1_400.0, 6_000.0, 20_000.0):
        for held in (3.5, 9.5, 20.5):
            for x, y in ((west, south), (east, north)):
                side = 128 * size
                left = x + held * size - side if x == west else x - held * size
                bottom = y + held * size - side if y == south else y - held * size
                with contextlib.suppress(NoTopographyError, TopographyFailedError):
                    fetch_heights((left, bottom, left + side, bottom + side), 128, [source])
    offered = len(listed)
    assert offered
    assert max(listed) <= 64


def test_an_empty_swiss_list_is_not_kept(serving: Serving) -> None:
    server = serving(cog_service(SWITZERLAND), flat(500.0))
    years = server.years
    server.years = lambda _column, _row: ()
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(cog_service(SWITZERLAND)), 64, [SWITZERLAND])
    server.years = years
    grid = fetch_heights(own_area(cog_service(SWITZERLAND)), 64, [SWITZERLAND])
    assert np.all(grid.heights == 500.0)


def test_an_empty_swiss_list_is_kept_when_the_service_answers(serving: Serving) -> None:
    server = serving(cog_service(SWITZERLAND), flat(500.0))
    # Only around Bern
    server.years = lambda column, row: (2019,) if (column, row) == (2_600, 1_199) else ()
    abroad = area_at(8.9, 45.9, 2_000.0)
    for _ in range(2):
        with pytest.raises(NoTopographyError):
            fetch_heights(abroad, 64, [SWITZERLAND])
    # The area, then the witness: nothing the second time
    assert len(server.lists) == 2


def test_a_corrected_list_of_files_leaves_no_hole(
    serving: Serving, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = cog_service(AUSTRIA)
    server = serving(service, flat(500.0))
    right = provider_of(AUSTRIA)
    assert isinstance(right, topography_services.NamedFilesProvider)
    assert right.files is not None
    # Across two files, side by side at E 4 500 000
    x, y = convert_xy_corners(
        (4_500_000.0, 2_675_000.0) * 2, topography_providers.ETRS89_LAEA, WEB_MERCATOR
    )[0]
    area = (x - 3_000.0, y - 3_000.0, x + 3_000.0, y + 3_000.0)
    wrong = dataclasses.replace(right, files=right.files - {(90, 53)})
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (wrong,))
    holes = np.isnan(fetch_heights(area, 64, [AUSTRIA]).heights)
    assert 0.3 < holes.mean() < 0.7
    requests = len(server.asked)
    # The file left out is never asked: nothing more to ask
    fetch_heights(area, 64, [AUSTRIA])
    assert len(server.asked) == requests
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (right,))
    assert np.all(fetch_heights(area, 64, [AUSTRIA]).heights == 500.0)


def test_the_levels_of_a_file_are_not_mixed(serving: Serving) -> None:
    # The same cells are narrower on the ground at the north: another level of the file is read
    service = cog_service(UNITED_STATES)
    server = serving(service, flat(500.0))
    origins = set()
    provider = provider_of(UNITED_STATES)
    connection = topography_services.Connection(
        server.get, server.get_range, time.monotonic() + 10.0
    )
    size = 2 * HALF_WORLD / 256 / 2**12.5
    for latitude in (36.0, 45.0):
        x, y, _, _ = around(-105.0, latitude, 0.0, 0.0)
        cells = cells_around((x, y, x + 63 * size, y + 63 * size), 64)
        assert cells.size == pytest.approx(size)
        origins |= {answer.origin for answer in provider.answers(cells, connection)}
    assert len(origins) == 2


def test_the_newest_swiss_survey_is_used(serving: Serving) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))
    # No survey in the east
    server.years = lambda column, _row: (2019, 2022, 2025)[: max(0, 2_602 - column)]
    grid = fetch_heights(own_area(service), 64, [SWITZERLAND])
    for url in server.files:
        name = url.rsplit("/", 1)[1]
        _, year, place, *_ = name.split("_")
        column = int(place.split("-")[0])
        assert int(year) == (2019, 2022, 2025)[min(2_601 - column, 2)]
    missing = np.isnan(grid.heights)
    assert missing[:, -5:].all()
    assert not missing[:, :30].any()


def test_the_pages_of_the_swiss_list_are_followed(serving: Serving) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))
    server.years = lambda _column, _row: (2018, 2019, 2022, 2025)
    grid = fetch_heights(own_area(service), 64, [SWITZERLAND])
    assert len(server.lists) > 1
    assert not np.isnan(grid.heights).any()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"<html>maintenance</html>", id="text"),
        pytest.param(b"[]", id="list"),
        pytest.param(b'{"features": 3}', id="number"),
        pytest.param(b'{"features": [], "links": [3]}', id="links"),
        pytest.param(b"[" * 200_000, id="nested"),
        pytest.param(b'{"features": [{"id": "swissalti3d-2025-2600-1199"}]}', id="other names"),
        pytest.param(
            json.dumps(
                {
                    "features": [],
                    "links": [
                        {
                            "rel": "next",
                            "href": "https://data.geo.admin.ch/api/stac/v1/collections/"
                            "ch.swisstopo.swissalti3d/items?cursor=é",
                        }
                    ],
                },
            ).encode(),
            id="not ASCII",
        ),
        pytest.param(
            json.dumps(
                {"features": [], "links": [{"rel": "next", "href": "https://other.test/items?a"}]}
            ).encode(),
            id="other host",
        ),
    ],
)
def test_a_damaged_swiss_list_is_a_failure(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        return body

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 64, [SWITZERLAND])
    assert len(asked) == 1
    assert server.asked == []


def test_an_endless_swiss_list_is_a_failure(
    serving: Serving, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = cog_service(SWITZERLAND)
    serving(service, flat(500.0))
    asked: list[str] = []

    def get(url: str) -> bytes:
        asked.append(url)
        address = f"{url.split('?', maxsplit=1)[0]}?page={len(asked)}"
        return json.dumps({"features": [], "links": [{"rel": "next", "href": address}]}).encode()

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 64, [SWITZERLAND])
    assert len(asked) <= 10


@each_service
def test_no_data_is_a_gap(serving: Serving, service: OwnGrid) -> None:
    nodata = -999_999.0 if service.source == UNITED_STATES else -9_999.0
    middle, _ = converted(service, *around(*service.place, 0.0, 0.0)[:2])

    def ground(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
        return np.where(xs < middle, nodata, 500.0) + np.zeros((ys.size, 1))

    serving(service, ground)
    heights = fetch_heights(own_area(service), 50, [service.source]).heights
    assert np.isnan(heights[:, :22]).all()
    assert np.all(heights[:, 28:] == 500.0)
    assert set(np.unique(heights[~np.isnan(heights)])) == {500.0}


def test_an_empty_tile_is_a_gap(serving: Serving) -> None:
    service = cog_service(UNITED_STATES)
    server = serving(service, flat(500.0))
    row, column = (int((40 + 6 / 10_800 - 39.9) * 10_800), int((106 - 105.3) * 10_800))
    tile = row // 512 * 22 + column // 512

    def without(_url: str, file: VirtualCog) -> VirtualCog:
        file.empty = [tile]
        return file

    server.change = without
    heights = fetch_heights(own_area(service, 6_000.0, 400), 400, [UNITED_STATES]).heights
    assert np.isnan(heights[200, 200])
    assert set(np.unique(heights[~np.isnan(heights)])) == {500.0}


def damaged(**changes: object) -> Callable[[str, VirtualCog], VirtualCog]:
    """Files with other attributes."""

    def change(_url: str, file: VirtualCog) -> VirtualCog:
        for name, value in changes.items():
            setattr(file, name, value)
        return file

    return change


HUGE = (1 << 31) - 1


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(damaged(next_directory=lambda _index, starts: starts[0]), id="same again"),
        pytest.param(
            damaged(next_directory=lambda index, starts: starts[1 - index % 2]), id="loop"
        ),
        pytest.param(damaged(next_directory=lambda _index, _starts: 1 << 31), id="past the end"),
        pytest.param(damaged(next_directory=lambda _index, _starts: 3), id="not a directory"),
        pytest.param(damaged(changed={256: ("I", [HUGE]), 257: ("I", [HUGE])}), id="huge image"),
        pytest.param(damaged(changed={322: ("I", [HUGE])}), id="huge tiles"),
        pytest.param(damaged(changed={322: ("I", [0])}), id="tiles of no width"),
        pytest.param(damaged(changed={322: ("I", [16]), 323: ("I", [16])}), id="other tiles"),
        pytest.param(damaged(changed={324: ("I", [8])}), id="one place"),
        pytest.param(damaged(changed={324: ("I", np.full(484, HUGE))}), id="places past the end"),
        pytest.param(damaged(changed={325: ("I", np.full(484, HUGE))}), id="huge sizes"),
        pytest.param(damaged(changed={325: ("I", np.full(484, 50))}), id="small sizes"),
        pytest.param(damaged(changed={258: ("H", [16])}), id="16 bits"),
        pytest.param(damaged(changed={259: ("H", [7])}), id="JPEG"),
        pytest.param(damaged(changed={277: ("H", [3])}), id="colors"),
        pytest.param(damaged(changed={339: ("H", [1])}), id="integers"),
        pytest.param(damaged(changed={256: ("d", [math.nan])}), id="no number"),
        pytest.param(damaged(changed={33550: ("d", [math.nan, 1.0, 0.0])}), id="no pixel"),
        pytest.param(damaged(changed={33550: ("d", [0.0, 0.0, 0.0])}), id="empty pixel"),
        pytest.param(damaged(changed={33550: ("d", [1.0])}), id="half a pixel size"),
        pytest.param(damaged(changed={33922: ("d", [0.0])}), id="no corner"),
        pytest.param(damaged(change_tile=lambda _tile: b"\xff" * len(_tile)), id="noise"),
        pytest.param(damaged(corner=(-105.0, 40.0)), id="elsewhere"),
        pytest.param(damaged(corner=(-106.0, 40.0)), id="six pixels away"),
        pytest.param(damaged(pixel=1 / 3_600, columns=3_604, rows=3_604), id="coarser"),
        # The same bounds
        pytest.param(
            damaged(pixel=10_812 / 8_650 / 10_800, columns=8_650, rows=8_650), id="a little coarser"
        ),
        pytest.param(damaged(pixel=0.5 / 10_800, columns=21_624, rows=21_624), id="finer"),
        pytest.param(damaged(epsg=32613), id="another CRS"),
        pytest.param(
            damaged(changed={34735: ("H", [1, 1, 0, 1, 1025, 0, 1, 2])}), id="pixels as points"
        ),
    ],
)
def test_a_damaged_file_is_a_failure(
    serving: Serving, change: Callable[[str, VirtualCog], VirtualCog]
) -> None:
    service = cog_service(UNITED_STATES)
    server = serving(service, flat(500.0))
    server.change = change
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(service), 64, [UNITED_STATES])
    # A bounded number of requests, of a bounded size
    assert len(server.asked) <= 64
    assert server.largest_range <= LARGEST_RANGE


@pytest.mark.parametrize("big", [True, False])
def test_a_directory_of_many_tags_is_refused(*, big: bool) -> None:
    count = b"\xff" * 8 if big else b"\xff" * 2
    head = b"II+\0\x08\0\0\0" + (16).to_bytes(8, "little") if big else b"II*\0\x08\0\0\0"
    body = head + count + bytes(1 << 17)
    asked: list[tuple[int, int]] = []

    def read(start: int, length: int) -> bytes:
        asked.append((start, length))
        return body[start : start + length]

    with pytest.raises(NotHeightsError):
        topography_cog.Cog(read)
    assert len(asked) == 1


def test_an_endless_chain_of_directories_is_refused() -> None:
    def read(start: int, length: int) -> bytes:
        # Each directory has one tag, and is followed by another one 1 MB further
        body = bytearray(length)
        body[:8] = b"II*\0" + (1 << 20).to_bytes(4, "little")
        if start:
            body[:2] = b"\1\0"
            body[2:14] = bytes.fromhex("fe0004000100000001000000")
            body[14:18] = (start + (1 << 20)).to_bytes(4, "little")
        asked.append(start)
        return bytes(body)

    asked: list[int] = []
    with pytest.raises(NotHeightsError):
        topography_cog.Cog(read)
    assert len(asked) <= 64


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("compression", [LZW, LERC])
@pytest.mark.parametrize("big", [True, False])
def test_a_damaged_directory_is_never_another_error(
    *, seed: int, compression: int, big: bool
) -> None:
    file = VirtualCog(
        flat(500.0), (0.0, 1_000.0), 2.0, 500, 500, side=128, compression=compression, big=big
    )
    head = file.layout[0]
    random = np.random.default_rng(seed)
    decoded = 0
    for _ in range(60):
        broken = bytearray(head)
        for place in random.integers(0, len(head), 3):
            broken[place] = int(random.integers(256))
        asked: list[int] = []

        def read(
            start: int, length: int, broken: bytearray = broken, asked: list[int] = asked
        ) -> bytes:
            asked.append(length)
            body = bytearray(file.read(start, length))
            known = broken[start : start + length]
            body[: len(known)] = known
            return bytes(body)

        # An HTTPError: what the server answers past the end of the file
        with contextlib.suppress(NotHeightsError, urllib.error.HTTPError):
            cog = topography_cog.Cog(read)
            window = cog.window((200.0, 500.0, 600.0, 900.0), 0)
            assert sum(part.length for part in window.parts) <= 100_000_000
            window.heights([read(part.start, part.length) for part in window.parts])
            decoded += 1
        assert len(asked) <= 64 + 1_024
    assert decoded


@pytest.mark.parametrize("values", [[4, 1 << 32], [1 << 40, 0]])
def test_lerc_parameters_too_large_are_refused(values: list[int]) -> None:
    file = VirtualCog(
        flat(1.0), (0.0, 256.0), 1.0, 256, 256, compression=LERC, changed={50674: ("Q", values)}
    )
    with pytest.raises(NotHeightsError):
        topography_cog.Cog(file.read).window((0.0, 0.0, 256.0, 256.0), 0)


def test_a_short_block_is_never_followed_by_another() -> None:
    file = VirtualCog(flat(1.0), (0.0, 8_192.0), 1.0, 8_192, 8_192, side=64)
    assert len(file.layout[0]) > 1 << 17

    def read(start: int, length: int) -> bytes:
        return file.read(start, length - 8 if start == 1 << 16 else length)

    with pytest.raises(NotHeightsError):
        topography_cog.Cog(read).window((0.0, 0.0, 8_192.0, 8_192.0), 0)


@pytest.mark.parametrize("size", [(512, 512), (256, 128)])
def test_a_lerc_tile_of_another_size_is_a_failure(serving: Serving, size: tuple[int, int]) -> None:
    service = cog_service(WALES)
    server = serving(service, flat(500.0))
    other = lerc(np.arange(math.prod(size), dtype=float).reshape(size))

    def change(_url: str, file: VirtualCog) -> VirtualCog:
        return dataclasses.replace(
            file,
            compression=LERC,
            predictor=1,
            change_tile=lambda tile: other[: len(tile)].ljust(len(tile), b"\0"),
        )

    server.change = change
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 64, [WALES])


@pytest.mark.parametrize(
    ("compression", "bits", "predictor"),
    [
        (NO_COMPRESSION, 32, 1),
        (NO_COMPRESSION, 64, 1),
        *(
            (kind, bits, predictor)
            for kind in (LZW, DEFLATE)
            for bits in (32, 64)
            for predictor in (1, 3)
        ),
        (LERC, 32, 1),
    ],
)
@pytest.mark.parametrize(("order", "big"), [("<", True), ("<", False), (">", True), (">", False)])
def test_each_kind_of_file_is_read(
    *, compression: int, order: Literal["<", ">"], big: bool, bits: int, predictor: int
) -> None:
    if compression == LERC:
        order = "<"  # LERC has an order of its own
    file = VirtualCog(
        lambda xs, ys: 100.0 + xs + 2 * ys[:, None],
        (10.0, 900.0),
        2.0,
        300,
        200,
        side=64,
        compression=compression,
        predictor=predictor,
        bits=bits,
        big=big,
        order=order,
    )
    cog = topography_cog.Cog(file.read)
    assert cog.bounds == (10.0, 500.0, 610.0, 900.0)
    assert cog.pixel == (2.0, 2.0)
    window = cog.window((300.0, 500.0, 610.0, 620.0), 0)
    heights, bounds = window.heights([file.read(part.start, part.length) for part in window.parts])
    # From the tiles around, to the sides of the file
    left, bottom, right, top = bounds
    assert (right, bottom) == (610.0, 500.0)
    assert left <= 298.0
    assert top >= 622.0
    rows, columns = heights.shape
    xs = left + (np.arange(columns) + 0.5) * 2.0
    ys = top - (np.arange(rows) + 0.5) * 2.0
    assert (right - left, top - bottom) == (columns * 2.0, rows * 2.0)
    assert np.array_equal(heights, file.ground(xs, ys))


@pytest.mark.parametrize("held", [7.999, 8.002])
def test_the_copy_read_is_the_one_the_kept_heights_are_named_after(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, held: float
) -> None:
    # The real American files: 10 812 pixels, then 1 351, which are 8.003 times wider and not 8
    service = cog_service(UNITED_STATES)
    server = serving(service, flat(300.0))
    pixel = 1 / 10_800
    monkeypatch.setattr(topography_services, "_cell_sides", lambda *_: (held * pixel, held * pixel))
    fetch_heights(own_area(service, 20_000.0), 256, [UNITED_STATES])
    levels = {level for file in server.files.values() if file for level in file.levels_read}
    assert levels == {math.floor(math.log2(held))}


def test_neighbouring_tiles_are_asked_together() -> None:
    file = VirtualCog(flat(1.0), (0.0, 1_024.0), 1.0, 1_024, 1_024, compression=NO_COMPRESSION)
    window = topography_cog.Cog(file.read).window((0.0, 0.0, 1_024.0, 1_024.0), 0)
    # 16 tiles of 256 KB, 1 MB at most at once
    assert len(window.parts) <= 6
    assert sum(part.length for part in window.parts) < 16 * (1 << 18) + 1_000


def test_a_truncated_part_is_refused() -> None:
    file = VirtualCog(flat(1.0), (0.0, 256.0), 1.0, 256, 256)
    window = topography_cog.Cog(file.read).window((0.0, 0.0, 256.0, 256.0), 0)
    (part,) = window.parts
    with pytest.raises(NotHeightsError):
        window.heights([file.read(part.start, part.length - 1)])


@pytest.mark.parametrize("code", [429, 503])
@pytest.mark.parametrize("before", [0, 12])
def test_a_host_is_left_alone_once_it_refuses(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, code: int, before: int
) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))

    def get_range(url: str, start: int, length: int) -> bytes:
        body = server.get_range(url, start, length)
        if len(server.asked) > before:
            raise http_error(code)
        return body

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    with pytest.raises(TopographyFailedError, match=f"HTTP {code}"):
        fetch_heights(own_area(service), 512, [SWITZERLAND])
    # The ones already started, out of 50 or more
    assert len(server.asked) <= before + topography_services.TILE_WORKERS


@pytest.mark.parametrize("error", [ConnectionResetError(), urllib.error.URLError("reset")])
def test_a_failed_connection_is_tried_again_once(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    service = cog_service(SWITZERLAND)
    server = serving(service, flat(500.0))
    tried: Counter[tuple[str, int, int]] = Counter()
    lock = threading.Lock()

    def get_range(url: str, start: int, length: int) -> bytes:
        with lock:
            tried[url, start, length] += 1
            first = tried[url, start, length] == 1
        if first:
            raise error
        return server.get_range(url, start, length)

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    grid = fetch_heights(own_area(service), 64, [SWITZERLAND])
    assert np.all(grid.heights == 500.0)
    assert set(tried.values()) == {2}


def test_a_connection_failing_twice_is_a_failure(
    serving: Serving, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = cog_service(WALES)
    serving(service, flat(500.0))
    asked: list[int] = []

    def get_range(_url: str, start: int, _length: int) -> bytes:
        asked.append(start)
        raise ConnectionResetError

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    with pytest.raises(TopographyFailedError, match="ConnectionResetError"):
        fetch_heights(own_area(service), 64, [WALES])
    assert asked == [0, 0]


@pytest.mark.parametrize("code", [403, 404, 429, 500, 503])
def test_an_answer_of_the_server_is_not_asked_again(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    service = cog_service(WALES)
    serving(service, flat(500.0))
    asked: list[int] = []

    def get_range(_url: str, start: int, _length: int) -> bytes:
        asked.append(start)
        raise http_error(code)

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(service), 64, [WALES])
    assert asked == [0]


@pytest.mark.parametrize("code", [429, 503])
def test_a_refusal_forbids_the_second_try(
    serving: Serving, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    service = cog_service(SWITZERLAND)
    serving(service, flat(500.0))
    refused = threading.Event()
    asked: list[str] = []

    def get_range(url: str, _start: int, _length: int) -> bytes:
        first = not asked
        asked.append(url)
        if first:
            refused.set()
            raise http_error(code)
        # Started before the refusal, cut after it
        refused.wait(5)
        time.sleep(0.2)
        raise ConnectionResetError

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(service), 64, [SWITZERLAND])
    time.sleep(0.4)
    assert max(Counter(asked).values()) == 1


def test_no_second_try_past_the_deadline(serving: Serving, monkeypatch: pytest.MonkeyPatch) -> None:
    service = cog_service(WALES)
    serving(service, flat(500.0))
    asked: list[int] = []

    def get_range(_url: str, start: int, _length: int) -> bytes:
        asked.append(start)
        time.sleep(0.3)
        raise ConnectionResetError

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 0.2)
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(service), 64, [WALES])
    time.sleep(0.4)
    assert asked == [0]


def test_no_request_follows_the_deadline(serving: Serving, monkeypatch: pytest.MonkeyPatch) -> None:
    service = cog_service(AUSTRIA)
    server = serving(service, flat(500.0))

    def slow(url: str, start: int, length: int) -> bytes:
        time.sleep(0.25)
        return server.get_range(url, start, length)

    monkeypatch.setattr(topography_sources, "download_range", reading(slow))
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 0.3)
    with pytest.raises(TopographyFailedError, match="TimeoutError"):
        fetch_heights(own_area(service), 64, [AUSTRIA])
    time.sleep(0.6)
    assert len(server.asked) <= 2


def test_a_file_failing_midway_is_a_failure(
    serving: Serving, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = cog_service(AUSTRIA)
    server = serving(service, flat(500.0))

    def get_range(url: str, start: int, length: int) -> bytes:
        if start:
            raise http_error(404)
        return server.get_range(url, start, length)

    monkeypatch.setattr(topography_sources, "download_range", reading(get_range))
    with pytest.raises(TopographyFailedError):
        fetch_heights(own_area(service), 64, [AUSTRIA])


def test_luxembourg_gives_no_code_for_its_crs(serving: Serving) -> None:
    service = cog_service(LUXEMBOURG)
    server = serving(service, flat(300.0))
    assert np.all(fetch_heights(own_area(service), 64, [LUXEMBOURG]).heights == 300.0)
    (file,) = server.files.values()
    assert file is not None
    assert file.epsg is None


def test_the_edge_of_a_single_file_is_a_gap(serving: Serving) -> None:
    # The east of Wales: the file ends at E 356 000, in the box of the provider
    service = cog_service(WALES)
    serving(service, flat(200.0))
    grid = fetch_heights(area_at(-2.66, 52.0, 4_000.0), 64, [WALES])
    xs, ys = cell_centres(grid)
    for column in (0, 20, 40):
        east, _ = converted(service, xs[column], ys[32])
        assert np.isnan(grid.heights[32, column]) == (east > 356_000)
