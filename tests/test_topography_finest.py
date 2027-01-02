"""No heights are asked finer than the ones a provider has."""

from __future__ import annotations

# Standard library imports
import dataclasses
import functools
import math
import urllib.parse
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_back.basemap import topography_providers, topography_sources
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD
from opengeodeweb_back.basemap.topography_grid import LARGEST_CELL, cells_around
from opengeodeweb_back.basemap.topography_mesh import build_topography
from opengeodeweb_back.basemap.topography_services import (
    FilesProvider,
    TileProvider,
)
from opengeodeweb_back.basemap.topography_sources import fetch_heights, possible_providers
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR
from tests.cog_helpers import LUXEMBOURG, SWITZERLAND, UNITED_STATES, FileServer, cog_service
from tests.topography_helpers import (
    IGN,
    IGN_HOST,
    JAPAN,
    SECOND,
    SECOND_HOST,
    Answering,
    Bounds,
    FakeServers,
    Heights,
    around,
    cell_centres,
    downloading,
    flat,
    forget_heights,
    geotiff,
    grid_asked,
    ground_side,
    http_error,
    placed,
    reading,
    second_provider,
    seen,
    sloping_from,
)

if TYPE_CHECKING:
    from opengeodeweb_back.basemap.topography_sources import HeightGrid

pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

ITALY, NORWAY = "ingv_tinitaly", "kartverket_nhm"
CHAMONIX = (6.87, 45.92)
# Metres at the equator
THIRD_OF_A_SECOND = math.radians(1 / 10_800) * EARTH_RADIUS
PIXEL_OF_ZOOM_17 = 2 * HALF_WORLD / 256 / 2**17


def square(place: tuple[float, float], side: float) -> Bounds:
    """A square area, its side in metres on the ground."""
    stretched = ground_side(place[1], side)
    return around(*place, stretched, stretched)


def size_of(grid: HeightGrid) -> float:
    """The side of its cells in Web Mercator."""
    columns: int = grid.heights.shape[1]
    return (grid.bounds_3857[2] - grid.bounds_3857[0]) / columns


def check_finest(grid: HeightGrid, finest: float) -> None:
    """Its step is the coarsest one not above the finest spacing."""
    assert grid.finest_spacing == pytest.approx(finest, rel=1e-4)
    assert grid.spacing <= grid.finest_spacing < grid.spacing * math.sqrt(2) * (1 + 1e-6)


def test_the_finest_spacing_of_each_provider() -> None:
    finest = {
        provider.source: provider.finest_spacing
        for provider in topography_providers.NATIONAL_PROVIDERS
    }
    others = {
        "ahn_dtm": 0.5,
        LUXEMBOURG: 0.5,
        SWITZERLAND: 2.0,
        "cuzk_dmr5g": 2.0,
        "ign_es_mdt": 5.0,
        "ga_lidar_5m": 5.0,
        ITALY: 10.0,
        JAPAN: pytest.approx(PIXEL_OF_ZOOM_17),
        UNITED_STATES: pytest.approx(THIRD_OF_A_SECOND),
    }
    assert finest == dict.fromkeys(finest, 1.0) | others


def test_the_finest_spacing_is_the_one_of_the_pixels_read() -> None:
    for provider in topography_providers.NATIONAL_PROVIDERS:
        if isinstance(provider, FilesProvider):
            in_degrees = provider.source == UNITED_STATES
            unit = math.radians(1) * EARTH_RADIUS if in_degrees else 1.0
            assert provider.finest_spacing == pytest.approx(provider.pixel * unit)
            assert provider.narrows is in_degrees
        elif isinstance(provider, TileProvider):
            zoom = max(layer.largest_zoom for layer in provider.layers)
            assert provider.finest_spacing == 2 * HALF_WORLD / 256 / 2**zoom
            assert provider.narrows
        else:
            assert not provider.narrows


@pytest.mark.parametrize("smallest", [0.3, 1.0, 1.5, 9.99, 14.0])
def test_the_cells_are_never_smaller_than_needed(smallest: float) -> None:
    area = around(*CHAMONIX, 100.0, 60.0)
    cells = cells_around(area, 512, smallest)
    assert cells.size <= smallest < cells.size * math.sqrt(2)
    assert min(cells.whole.rows, cells.whole.columns) >= 2
    # Larger cells than the smallest ones are not changed
    wide = around(*CHAMONIX, 20_000.0, 10_000.0)
    assert cells_around(wide, 512, smallest) == cells_around(wide, 512)


def test_a_size_of_the_grid_is_kept_as_the_smallest() -> None:
    size = PIXEL_OF_ZOOM_17
    for shift in (-1e-13, 0.0, 1e-13):
        cells = cells_around(around(139.0, 35.2, 20.0, 20.0), 1024, size * (1 + shift))
        assert cells.size == size


@pytest.mark.parametrize("side", [10.0, 120.0, 700.0])
@pytest.mark.parametrize(
    ("source", "place", "finest"),
    [
        (ITALY, (11.0, 44.1), 10.0),
        ("cuzk_dmr5g", (15.74, 50.74), 2.0),
        ("ahn_dtm", (5.95, 52.07), 0.5),
        # Web Mercator stretches the ground 2.9 times there
        (NORWAY, (25.0, 70.0), 1.0),
    ],
)
def test_a_service_is_asked_at_its_finest_spacing(
    answering: Answering, source: str, place: tuple[float, float], finest: float, side: float
) -> None:
    area = square(place, side)
    ground = sloping_from(area)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url) + 10.0)))
    grid = fetch_heights(area, 1024, [source])
    if side / 1024 > finest:
        assert grid.spacing > finest
    else:
        check_finest(grid, finest)
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 10.0, abs=1e-2)
    (url,) = asked
    bounds, _, columns = grid_asked(url)
    # Two pixels per cell, as for any surface
    assert (bounds[2] - bounds[0]) / columns == pytest.approx(size_of(grid) / 2)


def test_a_coarse_enough_surface_is_not_changed(servers: FakeServers) -> None:
    servers.ign = flat(5.0)
    grid = fetch_heights(square(CHAMONIX, 5_000.0), 512, [IGN])
    assert grid.spacing > grid.finest_spacing == 1.0
    assert 430 <= max(grid.heights.shape) <= 612


@pytest.mark.parametrize(
    ("place", "narrowed"),
    [((-81.5, 25.5), 0.9026), ((-105.3, 39.9), 0.7672), ((-150.5, 64.5), 0.4305)],
)
def test_a_grid_in_degrees_is_finer_near_the_poles(
    monkeypatch: pytest.MonkeyPatch, place: tuple[float, float], narrowed: float
) -> None:
    server = FileServer(cog_service(UNITED_STATES), flat(300.0))
    monkeypatch.setattr(topography_sources, "download_range", reading(server.get_range))
    grid = fetch_heights(square(place, 500.0), 512, [UNITED_STATES])
    check_finest(grid, THIRD_OF_A_SECOND * narrowed)
    assert np.all(grid.heights == 300.0)
    # The files themselves, and not their copies
    assert {level for file in server.files.values() if file for level in file.levels_read} == {0}


@pytest.mark.parametrize("side", [5.0, 60.0, 200.0])
def test_the_tiles_of_japan_give_their_own_pixels(side: float) -> None:
    area = square((139.02, 35.22), side)
    (japan,) = possible_providers(area, 1024)
    cells = topography_sources.cells_for(japan, area, 1024)
    assert cells is not None
    # Zoom 17, the finest one
    assert cells.size == PIXEL_OF_ZOOM_17
    assert cells.spacing == japan.finest_spacing_at(cells.stretch)


@pytest.mark.parametrize("side", [0.01, 0.9, 3.0, 25.0])
def test_a_tiny_area_still_gives_a_surface(answering: Answering, side: float) -> None:
    area = square((11.0, 44.1), side)
    ground = sloping_from(area)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url) + 10.0)))
    grid = fetch_heights(area, 512, [ITALY])
    # Two heights on each side at least, and the surface through them covers the area
    rows, columns = grid.heights.shape
    assert 2 <= min(rows, columns) <= max(rows, columns) <= 7
    xs, ys = cell_centres(grid)
    assert xs[0] <= area[0] < area[2] <= xs[-1]
    assert ys[-1] <= area[1] < area[3] <= ys[0]
    surface = build_topography(grid, WEB_MERCATOR).triangulated_surface
    assert surface.nb_polygons() == 2 * (rows - 1) * (columns - 1)
    assert grid.heights == pytest.approx(ground(xs, ys) + 10.0, abs=1e-2)
    assert len(asked) == 1


@pytest.fixture
def coarse_second(servers: FakeServers, monkeypatch: pytest.MonkeyPatch) -> FakeServers:
    """The second provider has heights every 10 m only."""
    second = dataclasses.replace(second_provider(), finest_spacing=10.0)
    providers = (topography_providers.NATIONAL_PROVIDERS[0], second)
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", providers)
    return servers


def test_each_provider_has_its_own_finest_spacing(coarse_second: FakeServers) -> None:
    area = square(CHAMONIX, 300.0)
    coarse_second.ign = flat(1.0)
    first = fetch_heights(area, 512, [IGN, SECOND])
    assert first.source == IGN
    check_finest(first, 1.0)
    coarse_second.ign = http_error(503)
    coarse_second.second = flat(2.0)
    forget_heights()
    second = fetch_heights(area, 512, [IGN, SECOND])
    assert second.source == SECOND
    check_finest(second, 10.0)


@pytest.mark.parametrize(
    ("sources", "ign_part", "source"),
    [
        ([IGN, SECOND], 1.0, IGN),
        ([SECOND, IGN], 1.0, SECOND),
        # The closer heights of the first one do not hide its holes
        ([IGN, SECOND], 0.9, SECOND),
    ],
)
def test_the_providers_are_asked_in_the_order_of_the_request(
    coarse_second: FakeServers, sources: list[str], ign_part: float, source: str
) -> None:
    area = square(CHAMONIX, 300.0)
    limit = area[0] + ign_part * (area[2] - area[0]) + 100.0 * (ign_part == 1.0)
    coarse_second.ign = lambda xs, ys: np.where(xs < limit, 5.0, math.nan) + np.zeros((ys.size, 1))
    coarse_second.second = flat(2.0)
    assert fetch_heights(area, 512, sources).source == source


@pytest.mark.parametrize(
    ("ign_part", "second_part", "source"), [(0.5, 0.7, SECOND), (0.7, 0.5, IGN), (0.5, 0.5, IGN)]
)
def test_the_largest_part_wins_whatever_the_number_of_heights(
    coarse_second: FakeServers, ign_part: float, second_part: float, source: str
) -> None:
    area = square(CHAMONIX, 300.0)
    width = area[2] - area[0]

    def western(part: float, xs: Heights, ys: Heights) -> Heights:
        return np.where(xs < area[0] + part * width, 5.0, math.nan) + np.zeros((ys.size, 1))

    coarse_second.ign = functools.partial(western, ign_part)
    coarse_second.second = functools.partial(western, second_part)
    grid = fetch_heights(area, 512, [IGN, SECOND])
    assert coarse_second.hosts == [IGN_HOST, SECOND_HOST]
    assert grid.source == source
    check_finest(grid, 1.0 if source == IGN else 10.0)


def strip(metres: float, width: float = 60.0) -> Bounds:
    """An area of which only some metres of Web Mercator are in the box of Italy, in the west."""
    x, y, _, _ = around(6.62, 45.5, 0.0, 0.0)
    return (x + metres - width, y, x + metres, y + width)


@pytest.mark.parametrize("metres", [2.0, 5.0, 11.0, 19.0, 31.0])
def test_no_provider_is_lost_on_the_side_of_its_box(answering: Answering, metres: float) -> None:
    asked = answering(lambda url: placed(url, geotiff(np.full(grid_asked(url)[1:], 5.0))))
    grid = fetch_heights(strip(metres), 128, [ITALY])
    assert ITALY in [provider.source for provider in possible_providers(strip(metres), 128)]
    assert np.count_nonzero(~np.isnan(grid.heights)) > 0
    assert len(asked) == 1


@pytest.mark.parametrize("max_side", [128, 1024])
@pytest.mark.parametrize("metres", [2.0, 5.0, 11.0, 19.0, 31.0])
def test_the_cells_on_the_side_of_a_box_are_the_largest_that_can_be_answered(
    metres: float, max_side: int
) -> None:
    area = strip(metres)
    (italy,) = (found for found in possible_providers(area, max_side) if found.source == ITALY)
    cells = topography_sources.cells_for(italy, area, max_side)
    assert cells is not None
    assert italy.can_answer(cells)
    finest = cells_around(area, max_side, italy.finest_spacing * cells.stretch)
    # Larger ones, down from the finest spacing, have too few cells inside the box
    for step in range(finest.step, cells.step):
        larger = cells_around(area, max_side, LARGEST_CELL / 2 ** (step / 2))
        assert larger.step == step
        assert not italy.can_answer(larger)


@pytest.mark.parametrize("max_side", [128, 1024])
@pytest.mark.parametrize(
    "area",
    [
        square((5.9, 50.85), 3.0),
        square((5.9, 50.85), 80.0),
        square((8.9, 49.5), 300.0),
        square((7.0, 45.9), 1_000.0),
        strip(5.0),
    ],
)
def test_the_listed_providers_of_a_small_area_are_the_ones_contacted(
    monkeypatch: pytest.MonkeyPatch, area: Bounds, max_side: int
) -> None:
    contacted: list[str] = []

    def failing(url: str, *_: int) -> bytes:
        contacted.append(urllib.parse.urlsplit(url).netloc)
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", downloading(failing))
    monkeypatch.setattr(topography_sources, "download_range", reading(failing))
    listed = possible_providers(area, max_side)
    assert listed
    with pytest.raises(topography_sources.TopographyFailedError):
        fetch_heights(
            area,
            max_side,
            [provider.source for provider in topography_providers.NATIONAL_PROVIDERS],
        )
    # The list of the Swiss files is on the host of the files
    assert list(dict.fromkeys(contacted)) == [provider.host for provider in listed]


def test_closer_views_of_a_surface_at_its_finest_ask_nothing(answering: Answering) -> None:
    asked = answering(lambda url: placed(url, geotiff(np.full(grid_asked(url)[1:], 5.0))))
    fetch_heights(square((11.0, 44.1), 2_000.0), 512, [ITALY])
    assert len(asked) == 1
    for side in (1_500.0, 400.0, 30.0):
        check_finest(fetch_heights(square((11.0, 44.1), side), 512, [ITALY]), 10.0)
    assert len(asked) == 1
