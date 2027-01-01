from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import math
import urllib.error
import urllib.parse

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_back.basemap import (
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    fetch_heights,
    possible_providers,
)
from tests.topography_helpers import (
    IGN,
    IGN_HOST,
    SECOND_HOST,
    Answering,
    Bounds,
    FakeServers,
    Ground,
    around,
    cell_centres,
    cell_size,
    cells_of,
    downloading,
    fetch_either,
    flat,
    geotiff,
    grid_asked,
    ground_side,
    http_error,
    inside,
    mercator,
    on_cells,
    placed,
    seen,
    slope,
    sloping_from,
)

# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")


@pytest.mark.parametrize("max_side", [100, 128, 1024])
@pytest.mark.parametrize(
    ("width", "height"),
    [
        (10_000.0, 5_000.0),
        (5_000.0, 10_000.0),
        # Lower than a cell
        (10_000.0, 1.0),
        (10_000.0, 3_340.0),
        # Cells a little larger than the finest heights
        (2_000.0, 1_500.0),
    ],
)
def test_grid_covers_the_area(
    servers: FakeServers, width: float, height: float, max_side: int
) -> None:
    servers.second = flat(7.0)
    asked = around(-0.12, 51.5, width, height)
    grid = fetch_either(asked, max_side)

    size = cell_size(asked, max_side)
    x_min, y_min, x_max, y_max = grid.bounds_3857
    rows, columns = grid.heights.shape
    assert x_max - x_min == pytest.approx(columns * size)
    assert y_max - y_min == pytest.approx(rows * size)
    # On the same grid for any area
    for side in grid.bounds_3857:
        assert side / size == pytest.approx(round(side / size), abs=1e-4)
    # The surface goes through the centres: over the whole area, and past it by less than a cell
    half, tolerance = size / 2, 1e-6
    for past in (
        asked[0] - (x_min + half),
        asked[1] - (y_min + half),
        x_max - half - asked[2],
        y_max - half - asked[3],
    ):
        assert -tolerance <= past < size
    # The nearest step: about the number of cells asked
    assert 2**-0.25 <= size / (max(width, height) / max_side) <= 2**0.25
    assert min(rows, columns) >= 2


FRANCE = (-5.5, 41.2, 9.7, 51.2)
ENGLAND = (-5.72, 49.95, 1.77, 55.82)
SAINT_PIERRE = (-56.6, 46.7, -56.0, 47.2)


def lower(ground: Ground, times: float) -> Ground:
    return lambda xs, ys: ground(xs, ys) / times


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
    # The largest area is over 200 km: lower than the highest ground
    ground = lower(sloping_from(area), 10)
    servers.ign = ground
    grid = fetch_heights(area, 100, [IGN])

    covered = inside(grid, box)
    assert 0 < covered.sum() < covered.size
    assert np.array_equal(~np.isnan(grid.heights), covered)
    assert grid.heights[covered] == pytest.approx(ground(*cell_centres(grid))[covered], rel=1e-5)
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
    area = on_cells(around(12.88, 62.0, 20_000.0, 20_000.0), 50)
    ground = sloping_from(area)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url) + 1.0)))
    grid = fetch_heights(area, 50, ["kartverket_nhm"])
    assert [grid_asked(url)[0] for url in asked] == [pytest.approx(cells_of(area, 50))]
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 1.0, abs=1e-2)


def test_the_limits_apply_to_the_cells_asked(answering: Answering) -> None:
    # 30 km, of which about 15 are in the box of North Rhine-Westphalia
    side = 30_000.0 / math.cos(math.radians(51.5))
    area = around(9.47, 51.5, side, side / 2)
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    assert "nrw_dgm" in [provider.source for provider in possible_providers(area, 100)]
    assert fetch_heights(area, 100, ["nrw_dgm"]).source == "nrw_dgm"
    assert len(asked) == 1


@pytest.mark.parametrize(("cells", "listed"), [(1, False), (2, True)])
def test_under_two_cells_in_the_box_skips_the_provider(
    servers: FakeServers, cells: int, *, listed: bool
) -> None:
    servers.ign = flat(1.0)
    # 1024 cells of about 10 m, the last ones wholly in the box of France
    x, y, _, _ = around(-5.5, 47.0, 0.0, 0.0)
    size = cell_size((0.0, 0.0, 10_240.0, 10_240.0), 1024)
    east, south = math.ceil(x / size) + cells, round(y / size)
    area = (
        (east - 1023.499) * size,
        (south + 0.501) * size,
        (east - 0.501) * size,
        (south + 1023.499) * size,
    )
    assert (IGN in [provider.source for provider in possible_providers(area, 1024)]) is listed
    if listed:
        assert np.count_nonzero(~np.isnan(fetch_heights(area, 1024, [IGN]).heights)) == 2 * 1024
    else:
        with pytest.raises(NoTopographyError):
            fetch_heights(area, 1024, [IGN])
    # Two columns of 1024 cells, by blocks of 512
    assert servers.hosts == [IGN_HOST] * 2 * listed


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

    monkeypatch.setattr(topography_sources, "download", downloading(failing))
    listed = possible_providers(area, max_side)
    with contextlib.suppress(NoTopographyError, TopographyFailedError):
        everyone = [provider.source for provider in topography_providers.NATIONAL_PROVIDERS]
        fetch_heights(area, max_side, everyone)
    # One provider may be asked several blocks
    assert list(dict.fromkeys(contacted)) == [provider.host for provider in listed]


# Close to the limits of each provider: a place, then the width and the height on the ground
AT_THE_LIMITS = [
    ("nrw_dgm", (8.3, 51.5), 19_990.0, 19_990.0),
    ("nrw_dgm", (8.3, 51.5), 19_990.0, 200.0),
    ("mv_dgm", (12.5, 53.8), 19_990.0, 19_990.0),
    ("brandenburg_dgm1", (13.5, 52.5), 19_990.0, 19_990.0),
    ("bw_dgm1", (9.0, 48.5), 19_990.0, 19_990.0),
    ("he_dgm1", (9.0, 50.5), 49_990.0, 49_990.0),
    # 4 x 4 blocks of 5 km, then 8 x 2
    ("gugik_nmt", (20.0, 52.0), 19_950.0, 19_950.0),
    ("gugik_nmt", (20.0, 52.0), 39_500.0, 9_500.0),
    ("gugik_nmt", (20.0, 52.0), 9_500.0, 39_500.0),
    # At most 7 x 7 files of 1 km, wherever they start, then 20 x 3
    ("swissalti3d", (8.0, 46.9), 4_800.0, 4_800.0),
    ("swissalti3d", (8.0, 46.9), 17_500.0, 100.0),
]


@pytest.mark.parametrize("max_side", [128, 256, 512, 1024])
@pytest.mark.parametrize(("source", "place", "width", "height"), AT_THE_LIMITS, ids=str)
def test_the_cells_around_an_area_lose_no_provider(
    source: str, place: tuple[float, float], width: float, height: float, max_side: int
) -> None:
    across, up = (ground_side(place[1], side) for side in (width, height))
    x_min, y_min, x_max, y_max = around(*place, across, up)
    # Wherever the area starts in the fixed grid
    for shift in range(0, 1_000, 90):
        area = (x_min + shift, y_min + 2 * shift, x_max + shift, y_max + 2 * shift)
        assert source in [provider.source for provider in possible_providers(area, max_side)]


def test_the_grid_asked_decides_which_providers_are_listed() -> None:
    # A strip of 300 m in the box of France: two cells of the finest grid, less than one of 128
    strip = (-715_000.0, 6_000_000.0, EARTH_RADIUS * math.radians(-5.5) + 300.0, 6_050_000.0)
    listed = [
        IGN in [provider.source for provider in possible_providers(strip, side)]
        for side in (128, 1024)
    ]
    assert listed == [False, True]


def test_the_margin_reaches_no_other_box(
    monkeypatch: pytest.MonkeyPatch,
    answering: Answering,
    england: topography_services.CellsProvider,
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
    # To the last whole cell in the box
    size = cell_size(area, 100)
    assert right == pytest.approx(math.floor((area[2] + 100.0) / size) * size)
    assert right > area[2]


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
