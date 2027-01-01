from __future__ import annotations

# Standard library imports
import contextlib
import dataclasses
import http.client
import io
import math
import threading
import urllib.error
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import pytest
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import (
    topography_formats,
    topography_providers,
    topography_requests,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    fetch_heights,
    possible_providers,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy_corners
from tests.topography_helpers import (
    AUSTRALIA,
    HESSE,
    JAPAN,
    OWN_GRIDS,
    SERVICES,
    WURTTEMBERG,
    XML_ERROR,
    Answering,
    Bounds,
    Ground,
    Heights,
    OwnGrid,
    Service,
    around,
    cell_centres,
    cell_size,
    cells_of,
    converted,
    declaring,
    downloading,
    flat,
    forget_heights,
    geotiff,
    grid_asked,
    ground_side,
    heights_with,
    http_error,
    inside,
    located,
    mercator,
    missing_cells,
    on_cells,
    own_area,
    place_of,
    placed,
    placed_arcgrid,
    plane_at,
    plane_of,
    seen,
    slope,
    sloping_from,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")


@pytest.mark.parametrize("service", SERVICES, ids=lambda service: service.source)
def test_each_provider_builds_its_request(service: Service, answering: Answering) -> None:

    def answer(url: str) -> bytes:
        heights = slope(*grid_asked(url)[1:])
        if service.query.get("FORMAT") == "ArcGrid":
            return placed_arcgrid(url, heights)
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
    border = service.border * cell_size(bounds, 50)
    x_min, y_min, x_max, y_max = cells_of(bounds, 50)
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


@pytest.mark.parametrize(("wider", "refused"), [(0.1, False), (0.2, True)])
def test_the_width_allowed_is_the_same_with_more_rows_than_columns(
    monkeypatch: pytest.MonkeyPatch,
    answering: Answering,
    england: topography_services.CellsProvider,
    wider: float,
    *,
    refused: bool,
) -> None:
    changed = dataclasses.replace(england, pixels_per_cell=(4, 2))
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))
    area = place_of("ea_lidar_dtm")
    ground = sloping_from(area)

    def answer(url: str) -> bytes:
        # Wider than asked to the west and to the east, by a part of the side: up to an eighth
        (left, bottom, right, top), rows, columns = grid_asked(url)
        left, right = left - wider * (right - left), right + wider * (right - left)
        pixel = ((right - left) / columns, (top - bottom) / rows)
        xs = left + (np.arange(columns) + 0.5) * pixel[0]
        ys = top - (np.arange(rows) + 0.5) * pixel[1]
        return located(geotiff(ground(xs, ys)), (left, top), pixel)

    answering(answer)
    if refused:
        with pytest.raises(TopographyFailedError, match="not a height grid"):
            fetch_heights(area, 50, ["ea_lidar_dtm"])
    else:
        grid = fetch_heights(area, 50, ["ea_lidar_dtm"])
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
        x_min, _, x_max, _ = cells_of(place_of(source), 50)
        border = x_min + (x_max - x_min) * 20 / 50
        heights[:, : round((border - left) / (right - left) * columns)] = value
        if source == "ign_es_mdt":
            return placed_arcgrid(
                url, heights, "" if nodata is None else f"NODATA_value {nodata}\n"
            )
        return placed(url, geotiff(heights, nodata=nodata))

    answering(across_a_border)
    missing = np.isnan(fetch_heights(place_of(source), 50, [source]).heights)
    assert missing[:, :20].all()
    assert not missing[:, 20:].any()


@pytest.mark.parametrize("corner", ["nan", "inf", "1e999"])
def test_an_arcgrid_placed_nowhere_is_a_failure(answering: Answering, corner: str) -> None:
    def answer(url: str) -> bytes:
        body = placed_arcgrid(url, slope(*grid_asked(url)[1:]))
        name, _, rest = body.partition(b"xllcorner ")
        return name + b"xllcorner " + corner.encode() + b"\n" + rest.partition(b"\n")[2]

    answering(answer)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(place_of("ign_es_mdt"), 50, ["ign_es_mdt"])


@pytest.mark.parametrize("moved", [(1.0, 0.0), (0.0, -1.0), (0.3, 0.0), (1_000.0, 0.0)])
def test_an_arcgrid_placed_elsewhere_is_a_failure(
    answering: Answering, moved: tuple[float, float]
) -> None:
    answering(lambda url: placed_arcgrid(url, slope(*grid_asked(url)[1:]), moved=moved))
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(place_of("ign_es_mdt"), 50, ["ign_es_mdt"])


@pytest.mark.parametrize("service", SERVICES, ids=lambda service: service.source)
def test_heights_above_any_ground_are_gaps(answering: Answering, service: Service) -> None:
    def answer(url: str) -> bytes:
        bounds, rows, columns = grid_asked(url)
        heights = np.full((rows, columns), 8_849.0)
        # A wall a little above the highest summit, and a common value for no data
        xs = bounds[0] + (np.arange(columns) + 0.5) * (bounds[2] - bounds[0]) / columns
        x_min, _, x_max, _ = cells_of(place_of(service.source), 50)
        heights[:, xs < x_min + (x_max - x_min) * 0.2] = 9_001.0
        heights[:, xs < x_min + (x_max - x_min) * 0.1] = 32_768.0
        if service.source == "ign_es_mdt":
            return placed_arcgrid(url, heights)
        return placed(url, geotiff(heights))

    answering(answer)
    heights = fetch_heights(place_of(service.source), 50, [service.source]).heights
    assert np.isnan(heights[:, :10]).all()
    assert np.all(heights[:, 10:] == 8_849.0)


def test_the_sea_at_zero_is_a_height(answering: Answering) -> None:
    # Norway tags the cells without data, and writes the sea as 0
    answering(lambda url: placed(url, geotiff(np.zeros(grid_asked(url)[1:]), nodata="-9999")))
    grid = fetch_heights(place_of("kartverket_nhm"), 50, ["kartverket_nhm"])
    assert np.all(grid.heights == 0.0)


def test_low_ground_is_a_height(answering: Answering) -> None:
    # The shore of the Dead Sea is the lowest
    answering(lambda url: placed(url, geotiff(np.full(grid_asked(url)[1:], -430.0))))
    assert np.all(fetch_heights(place_of("nrw_dgm"), 50, ["nrw_dgm"]).heights == -430.0)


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


@pytest.mark.parametrize("source", ["nrw_dgm", "brandenburg_dgm1", "mv_dgm", "gugik_nmt"])
def test_too_large_area_skips_the_provider(answering: Answering, source: str) -> None:
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    place = next(item.place for item in SERVICES if item.source == source)
    large, small = (
        around(*place, side, side)
        for side in (ground_side(place[1], 21_000.0), ground_side(place[1], 19_000.0))
    )
    with pytest.raises(NoTopographyError):
        fetch_heights(large, 128, [source])
    assert asked == []
    assert source not in [provider.source for provider in possible_providers(large, 128)]
    assert fetch_heights(small, 128, [source]).source == source
    assert source in [provider.source for provider in possible_providers(small, 128)]


@pytest.mark.parametrize(("max_side", "requests"), [(512, 1), (1000, 1), (1024, 4)])
def test_north_rhine_westphalia_is_asked_by_blocks_of_pixels(
    answering: Answering, max_side: int, requests: int
) -> None:
    bounds = place_of("nrw_dgm", cells=max_side)
    ground = sloping_from(bounds)
    asked = answering(lambda url: placed(url, geotiff(seen(ground, url))))
    grid = fetch_heights(bounds, max_side, ["nrw_dgm"])

    assert len(asked) == requests
    # It refuses more than 2020
    assert max(max(grid_asked(url)[1:]) for url in asked) <= 2_000
    assert grid.heights.shape == (max_side, max_side)
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-3)


def test_canada_is_asked_by_blocks_of_pixels(answering: Answering) -> None:
    bounds = place_of("nrcan_hrdem", cells=1024)
    ground = sloping_from(bounds)
    asked = answering(
        lambda url: placed(url, geotiff(seen(ground, url), order=">", nodata="-32767.0"))
    )
    grid = fetch_heights(bounds, 1024, ["nrcan_hrdem"])
    # A single request of 2048 pixels takes about the whole time a server gets to answer
    assert [grid_asked(url)[1:] for url in asked] == [(1024, 1024)] * 4
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-3)


@pytest.mark.parametrize(("side", "pixels"), [(200.0, 100), (78.0, 200)])
def test_poland_gets_one_pixel_per_cell_larger_than_its_data(
    answering: Answering, side: float, pixels: int
) -> None:
    # 100 cells of 2 m, then of 0.8 m, for heights every metre
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    fetch_heights(place_of("gugik_nmt", side, 100), 100, ["gugik_nmt"])
    assert [grid_asked(url)[1:] for url in asked] == [(pixels, pixels)]


@pytest.mark.parametrize("max_side", [50, 79, 80, 81, 100, 200])
def test_the_largest_request_counts_its_margin(
    monkeypatch: pytest.MonkeyPatch,
    answering: Answering,
    england: topography_services.CellsProvider,
    max_side: int,
) -> None:
    changed = dataclasses.replace(england, largest_pixels=200)
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))
    bounds = place_of("ea_lidar_dtm", cells=max_side)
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
        if bounds[0] < middle_of(place_of("gugik_nmt", 9_999.0, 128))[0] - 20:
            pixels[10:12, -1:] = 0.0
        return placed(url, geotiff(pixels))

    asked = answering(zeros_on_the_join)
    heights = fetch_heights(place_of("gugik_nmt", 9_999.0, 128), 128, ["gugik_nmt"]).heights
    assert len(asked) == 4
    assert missing_cells(heights) == [[10, 63], [11, 63], [74, 63], [75, 63]]


def middle_of(bounds: Bounds) -> tuple[float, float]:
    return (bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2


def test_a_block_without_heights_is_a_hole(answering: Answering) -> None:
    def answer(url: str) -> bytes:
        bounds, rows, columns = grid_asked(url)
        centre = middle_of(place_of("gugik_nmt", 9_999.0, 128))
        north_east = bounds[0] >= centre[0] - 20 and bounds[1] >= centre[1] - 20
        pixels = np.zeros((rows, columns)) if north_east else slope(rows, columns)
        return placed(url, geotiff(pixels))

    answering(answer)
    area = place_of("gugik_nmt", 9_999.0, 128)
    missing = np.isnan(fetch_heights(area, 128, ["gugik_nmt"]).heights)
    assert missing[:64, 64:].all()
    assert missing.sum() == 64 * 64


def corner_areas(box: Bounds, size: float, cells: int) -> list[Bounds]:
    """Areas of some cells of a size on the ground, the box holding a few rows or columns of them
    at each of its corners."""
    west, south, east, north = mercator(box)
    side = cells * size
    return [
        (x, y, x + side, y + side)
        for held_x, held_y in ((5.5, 32.5), (32.5, 5.5), (12.5, 2.5), (20.5, 20.5))
        for x in (west + held_x * size - side, east - held_x * size)
        for y in (south + held_y * size - side, north - held_y * size)
    ]


@pytest.mark.parametrize("size", [2_600.0, 1_300.0, 600.0, 160.0])
def test_a_surface_never_takes_too_many_requests(answering: Answering, size: float) -> None:
    asked = answering(lambda url: placed(url, geotiff(slope(*grid_asked(url)[1:]))))
    poland = (14.12, 49.00, 24.15, 54.84)
    offered = 0
    for area in corner_areas(poland, size / math.cos(math.radians(52)), 256):
        asked.clear()
        with contextlib.suppress(NoTopographyError):
            fetch_heights(area, 256, ["gugik_nmt"])
            offered += 1
        assert len(asked) <= 24
        for (left, bottom, right, top), rows, columns in map(grid_asked, asked):
            # It answers zeros in larger ones, and a TIFF of one pixel cannot be read
            on_the_ground = 1 / math.cosh((bottom + top) / 2 / EARTH_RADIUS)
            assert max(right - left, top - bottom) * on_the_ground <= 6_100
            assert min(rows, columns) > 1
    # Small corners of large cells are still asked
    assert offered or size > 160.0


def test_a_block_received_is_kept_when_another_fails(
    answering: Answering, monkeypatch: pytest.MonkeyPatch
) -> None:
    area = place_of("gugik_nmt", 18_000.0, 128)
    ground = sloping_from(area)
    first = answering(lambda url: placed(url, geotiff(seen(ground, url) + 1.0)))
    fetch_heights(area, 128, ["gugik_nmt"])
    blocks = sorted(first)
    assert len(blocks) == 16
    forget_heights()
    # Away from each other, so that no rectangle holds them alone
    failing = {blocks[1], blocks[6], blocks[11]}
    monkeypatch.setattr(topography_services, "BLOCK_WORKERS", 16)
    together = threading.Barrier(16, timeout=10)

    def some_fail(url: str) -> bytes:
        together.wait()
        if url in failing:
            raise http_error(500)
        return placed(url, geotiff(seen(ground, url) + 1.0))

    answering(some_fail)
    with pytest.raises(TopographyFailedError, match="HTTP 500"):
        fetch_heights(area, 128, ["gugik_nmt"])
    again = answering(lambda url: placed(url, geotiff(seen(ground, url) + 1.0)))
    grid = fetch_heights(area, 128, ["gugik_nmt"])
    assert set(again) == failing
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)) + 1.0, rel=1e-5)


def test_a_closed_connection_is_opened_again_once(answering: Answering) -> None:
    area = place_of("gugik_nmt", 9_999.0, 128)
    seen_once: set[str] = set()

    def closing(url: str) -> bytes:
        if url not in seen_once and len(seen_once) < 2:
            seen_once.add(url)
            raise http.client.RemoteDisconnected(url)
        return placed(url, geotiff(slope(*grid_asked(url)[1:])))

    asked = answering(closing)
    fetch_heights(area, 128, ["gugik_nmt"])
    assert len(asked) == 4 + 2


def test_closed_connections_are_not_opened_again_for_ever(answering: Answering) -> None:
    def closing(url: str) -> bytes:
        raise http.client.RemoteDisconnected(url)

    asked = answering(closing)
    with pytest.raises(TopographyFailedError, match="RemoteDisconnected"):
        fetch_heights(place_of("gugik_nmt", 18_000.0, 128), 128, ["gugik_nmt"])
    assert len(asked) <= 24


def polish_block(url: str) -> bytes:
    return placed(url, geotiff(slope(*grid_asked(url)[1:])))


@dataclass
class BlocksWatched:
    """What happens to the blocks of a surface, to wait for it."""

    failed: threading.Event = field(default_factory=threading.Event)  # nothing more may be asked
    ended: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(0))  # each one


@pytest.fixture
def blocks_watched(monkeypatch: pytest.MonkeyPatch) -> BlocksWatched:
    watched = BlocksWatched()
    server = vars(topography_services)["_BlockServer"]
    stop, ask = server.stop, server.ask

    def stopped(self: object) -> None:
        stop(self)
        watched.failed.set()

    def ended(self: object, get: Callable[[], bytes]) -> bytes:
        try:
            body: bytes = ask(self, get)
            return body
        finally:
            watched.ended.release()

    monkeypatch.setattr(server, "stop", stopped)
    monkeypatch.setattr(server, "ask", ended)
    return watched


def test_a_closed_connection_is_not_opened_again_once_another_block_failed(
    answering: Answering, blocks_watched: BlocksWatched
) -> None:
    together = threading.Barrier(4, timeout=10)

    def closing(url: str) -> bytes:
        place = together.wait()
        if place == 0:
            raise http_error(500)
        assert blocks_watched.failed.wait(10)
        if place == 1:
            raise http.client.RemoteDisconnected(url)
        return polish_block(url)

    asked = answering(closing)
    with pytest.raises(TopographyFailedError, match="HTTP 500"):
        fetch_heights(place_of("gugik_nmt", 9_999.0, 128), 128, ["gugik_nmt"])
    assert all(blocks_watched.ended.acquire(timeout=10) for _ in range(4))
    assert len(asked) == len(set(asked)) == 4


def test_a_closed_connection_is_not_opened_again_after_an_answer_that_cannot_be_read(
    answering: Answering, blocks_watched: BlocksWatched
) -> None:
    together = threading.Barrier(4, timeout=10)
    blocks: list[str] = []

    def closing(url: str) -> bytes:
        blocks.append(url)
        together.wait()
        # Not the first one read, which is waited for before the others
        if url == max(blocks):
            assert blocks_watched.failed.wait(10)
            raise http.client.RemoteDisconnected(url)
        return b"not heights"

    asked = answering(closing)
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(place_of("gugik_nmt", 9_999.0, 128), 128, ["gugik_nmt"])
    assert all(blocks_watched.ended.acquire(timeout=10) for _ in range(4))
    assert len(asked) == len(set(asked)) == 4


def test_a_closed_connection_is_not_opened_again_past_the_deadline(
    answering: Answering, monkeypatch: pytest.MonkeyPatch, blocks_watched: BlocksWatched
) -> None:
    monkeypatch.setattr(topography_sources, "FETCH_DEADLINE_SECONDS", 0.3)

    def closing(url: str) -> bytes:
        # The surface is over, without its only block
        assert blocks_watched.failed.wait(10)
        raise http.client.RemoteDisconnected(url)

    asked = answering(closing)
    with pytest.raises(TopographyFailedError):
        fetch_heights(place_of("maaamet_dtm"), 50, ["maaamet_dtm"])
    assert blocks_watched.ended.acquire(timeout=10)
    assert len(asked) == 1


def test_a_failing_server_is_left_alone(answering: Answering) -> None:
    together = threading.Barrier(4, timeout=10)

    def silent(_url: str) -> bytes:
        with contextlib.suppress(threading.BrokenBarrierError):
            together.wait()
        raise TimeoutError

    asked = answering(silent)
    with pytest.raises(TopographyFailedError, match="TimeoutError"):
        fetch_heights(place_of("gugik_nmt", 18_000.0, 128), 128, ["gugik_nmt"])
    # The ones sent together, and no other
    assert len(asked) == 4


def test_a_polish_block_of_zeros_is_asked_again(answering: Answering) -> None:
    area = place_of("gugik_nmt", 9_999.0, 128)
    zeros = answering(lambda url: placed(url, geotiff(np.zeros(grid_asked(url)[1:]))))
    with pytest.raises(NoTopographyError):
        fetch_heights(area, 128, ["gugik_nmt"])
    assert len(zeros) == 4
    west = min(zeros)
    answering(
        lambda url: placed(
            url, geotiff((np.zeros if url == west else np.ones)(grid_asked(url)[1:]))
        )
    )
    assert np.isnan(fetch_heights(area, 128, ["gugik_nmt"]).heights).sum() == 64 * 64
    again = answering(lambda url: placed(url, geotiff(np.ones(grid_asked(url)[1:]))))
    assert np.all(fetch_heights(area, 128, ["gugik_nmt"]).heights == 1.0)
    assert again == [west]


def test_the_sea_of_the_others_is_not_asked_again(answering: Answering) -> None:
    asked = answering(lambda url: placed(url, geotiff(np.zeros(grid_asked(url)[1:]))))
    for _ in range(2):
        with pytest.raises(NoTopographyError):
            fetch_heights(place_of("maaamet_dtm"), 50, ["maaamet_dtm"])
    assert len(asked) == 1


def own_provider(source: str) -> topography_services.GridProvider:
    (provider,) = (
        dataclasses.replace(provider, status="verified", exportable=True)
        for provider in topography_providers.NATIONAL_PROVIDERS
        if provider.source == source
    )
    assert isinstance(provider, topography_services.GridProvider)
    return provider


def test_a_corrected_extent_leaves_no_hole(
    answering: Answering, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = own_grid(HESSE)
    area = own_area(service)
    plane = plane_of(service)
    asked = answering(lambda url: own_grid_answer(url, plane))
    middle, _ = converted(service, *around(*service.place, 0.0, 0.0)[:2])
    right = own_provider(HESSE)
    assert right.extent is not None
    wrong = dataclasses.replace(right, extent=(*right.extent[:2], middle, right.extent[3]))
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (wrong,))
    holed = fetch_heights(area, 50, [HESSE]).heights
    assert np.isnan(holed[:, 30:]).all()
    # What the extent leaves out is never asked: nothing more to ask
    fetch_heights(area, 50, [HESSE])
    assert len(asked) == 1
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (right,))
    grid = fetch_heights(area, 50, [HESSE])
    assert not np.isnan(grid.heights).any()
    for row, column in ((0, 0), (24, 25), (49, 49), (10, 27)):
        assert grid.heights[row, column] == pytest.approx(
            plane_at(service, grid, row, column), abs=2e-3
        )


def test_the_heights_of_two_copies_are_not_mixed(
    answering: Answering, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = own_grid(HESSE)
    asked = answering(lambda url: own_grid_answer(url, plane_of(service)))
    url = "https://inspire-hessen.de/raster/dgm1/ows"
    for copies in ((2, 4, 8, 16), (2, 4, 8, 16, 32)):
        changed = dataclasses.replace(
            own_provider(HESSE), url=topography_requests.wcs_copies(url, "he_dgm1", copies)
        )
        if "copies" in {field.name for field in dataclasses.fields(changed)}:
            changed = dataclasses.replace(changed, copies=copies)
        monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (changed,))
        fetch_heights(own_area(service), 50, [HESSE])
    assert [own_grid_asked(url)[1] for url in asked] == [16, 32]


each_own_grid = pytest.mark.parametrize("service", OWN_GRIDS, ids=lambda service: service.source)
# The south-west corner of the cells of Hesse
HESSE_CORNER = (411_000, 5_471_000)
# The height of the sheets of Baden-Württemberg
BW_SHEET = 20_000


def own_grid(source: str) -> OwnGrid:
    return next(service for service in OWN_GRIDS if service.source == source)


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


@each_own_grid
@pytest.mark.parametrize("side", [100.0, 4_000.0])
def test_a_slope_of_another_crs_stays_linear(
    answering: Answering, service: OwnGrid, side: float
) -> None:
    plane = plane_of(service)
    asked = answering(lambda url: own_grid_answer(url, plane))
    # Not finer than the heights of Australia
    side = max(side, 300.0) if service.source == AUSTRALIA else side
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


@each_own_grid
def test_heights_of_an_own_grid_above_any_ground_are_gaps(
    answering: Answering, service: OwnGrid
) -> None:
    middle, _ = converted(service, *around(*service.place, 0.0, 0.0)[:2])

    def ground(xs: Heights, ys: Heights) -> Heights:
        return np.where(xs < middle, 9_001.0, 8_849.0) + np.zeros((ys.size, 1))

    answering(lambda url: own_grid_answer(url, ground))
    heights = fetch_heights(own_area(service), 50, [service.source]).heights
    assert np.isnan(heights[:, :20]).all()
    assert np.all(heights[:, 30:] == 8_849.0)


@each_own_grid
@pytest.mark.parametrize("corner", [(math.nan, 0.0), (0.0, math.inf)])
def test_an_own_grid_placed_nowhere_is_a_failure(
    answering: Answering, service: OwnGrid, corner: tuple[float, float]
) -> None:
    answering(lambda _url: located(geotiff(slope(50, 50)), corner, (1.0, 1.0)))
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 50, [service.source])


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
    # Cells of 64 to 128 m: a copy of Hesse, two pixels per cell in Australia
    part = {HESSE: 32 / cell_x, WURTTEMBERG: 1.0, AUSTRALIA: 1 / 2}[service.source]
    assert across / cell_x == pytest.approx(part, rel=0.1)
    assert down / cell_y == pytest.approx(part, rel=0.1)


@pytest.mark.parametrize(
    ("cell", "coverage"),
    [
        (0.4, "he_dgm1"),
        (1.5, "he_dgm1"),
        (2.1, "he_dgm1_2"),
        (6.1, "he_dgm1_4"),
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
    grid = fetch_heights(own_area(service, 128 * cell, 128), 128, [HESSE])
    (url,) = asked
    assert dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["COVERAGEID"] == coverage
    # Fewer cells than asked when they would be smaller than the ones of Hesse
    column = grid.heights.shape[1] - 8
    assert grid.heights[5, column] == pytest.approx(plane_at(service, grid, 5, column), abs=1e-2)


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


@each_own_grid
def test_an_own_grid_much_larger_than_asked_is_not_read(
    answering: Answering, monkeypatch: pytest.MonkeyPatch, service: OwnGrid
) -> None:
    def read(file: str) -> None:
        pytest.fail(f"{file} was read")

    monkeypatch.setattr(topography_formats.og, "load_light_regular_grid2D", read)
    answering(lambda _url: declaring(geotiff(slope(64, 64)), {256: 15_000, 257: 15_000}))
    with pytest.raises(TopographyFailedError, match="not a height grid"):
        fetch_heights(own_area(service), 50, [service.source])


def answered_size(url: str) -> tuple[int, int]:
    """The rows and the columns of an own grid, the larger ones a server may move it to."""
    (left, bottom, right, top), across, down = own_grid_asked(url)
    if "inspire-hessen" not in url:
        return round((top - bottom) / down), round((right - left) / across)
    # All the pixels of its grid touched, even on a side only
    return (
        math.floor(top / down) - math.ceil(bottom / down) + 2,
        math.floor(right / across) - math.ceil(left / across) + 2,
    )


def largest_tiff(rows: int, columns: int) -> int:
    """The bytes of heights without compression, in tiles going past the sides, and their places."""

    def size(side: int, pixel: int) -> int:
        tiles = math.ceil(rows / side) * math.ceil(columns / side)
        return tiles * (side * side * pixel + 16) + 10_000

    return max(size(1_024, 4), size(512, 8), size(16, 8))


def largest_body(source: str, rows: int, columns: int) -> int:
    match source:
        case "ign_rge_alti":
            return 4 * rows * columns
        case "ign_es_mdt":
            return 1_000 + rows * columns * len("-1234.1234567890123456 ")
        case _:
            return largest_tiff(rows, columns)


@pytest.mark.parametrize(
    ("source", "place"),
    [("ign_rge_alti", (6.87, 45.92)), *((service.source, service.place) for service in SERVICES)],
)
def test_the_largest_answers_are_allowed(
    monkeypatch: pytest.MonkeyPatch, source: str, place: tuple[float, float]
) -> None:
    sides: list[int] = []

    def download(url: str, most: int, **_: float) -> bytes:
        _, rows, columns = grid_asked(url)
        sides.append(max(rows, columns))
        assert largest_body(source, rows, columns) <= most
        # Not the whole memory either
        assert most < 1 << 28
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", download)
    # An area gets from 0.84 to 1.19 times as many cells as asked
    for step in range(5):
        side = ground_side(place[1], 12_000.0 * 2 ** (step / 8))
        for height in (side, side / 60):
            with pytest.raises(TopographyFailedError, match="HTTP 503"):
                fetch_heights(around(*place, side, height), 1024, [source])
    # Some are asked by smaller blocks
    assert max(sides) > 300


def test_the_largest_tile_of_japan_is_allowed(
    japan: Japan, monkeypatch: pytest.MonkeyPatch
) -> None:
    def download(url: str, most: int, **_: float) -> bytes:
        japan.asked.append((url, 0, 0, 0))
        # Without compression, in four colors of 16 bits
        assert most >= 256 * (1 + 256 * 8) + 1_000
        raise http_error(503)

    monkeypatch.setattr(topography_sources, "download", download)
    with pytest.raises(TopographyFailedError, match="HTTP 503"):
        fetch_heights(hakone(5.0), 128, [JAPAN])
    assert japan.asked


@each_own_grid
def test_the_largest_answer_of_an_own_grid_is_read(
    monkeypatch: pytest.MonkeyPatch, service: OwnGrid
) -> None:
    sizes: list[tuple[int, int]] = []

    def decode(_body: bytes, rows: int, columns: int) -> None:
        down, across = answered_size(asked[-1])
        sizes.append((down, across))
        # Without room for another grid than the one asked
        assert down <= rows <= down + 3
        assert across <= columns <= across + 3
        raise topography_formats.NotHeightsError

    def answer(url: str, most: int, **_: float) -> bytes:
        asked.append(url)
        assert largest_tiff(*answered_size(url)) <= most
        return b""

    asked: list[str] = []
    monkeypatch.setattr(topography_sources, "download", answer)
    monkeypatch.setattr(topography_services, "decode_placed_tiff", decode)
    # The pixels of Hesse are up to twice as small as the ones asked
    for side in (1_000.0, 1_900.0, 7_500.0, 19_000.0, 48_000.0):
        if side < (own_provider(service.source).largest_extent or math.inf):
            with pytest.raises(TopographyFailedError, match="not a height grid"):
                fetch_heights(own_area(service, side, 1024), 1024, [service.source])
    assert len(sizes) >= 4
    assert max(map(max, sizes)) > 1_024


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
    grid = fetch_heights(on_cells(around(*place, side, side), 64), 64, [source])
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
    area = on_cells(around(8.0, 47.85, stretched, stretched), max_side)
    grid = fetch_heights(area, max_side, [WURTTEMBERG])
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
        [
            provider.source
            for provider in possible_providers(around(*service.place, side, side), 1024)
        ]
        for side in (ground_side(service.place[1], km * 1_000.0) for km in (49, 51))
    ]
    assert HESSE in sources[0]
    assert HESSE not in sources[1]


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
    monkeypatch.setattr(topography_sources, "download", downloading(fake.get))
    return fake


def hakone(cell: float, side: int = 128) -> Bounds:
    """An area of square cells, their size in Web Mercator metres."""
    return on_cells(around(*HAKONE, side * cell, side * cell), side)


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


def test_heights_of_japan_above_any_ground_are_gaps(japan: Japan) -> None:
    area = hakone(5.0)
    middle = (area[0] + area[2]) / 2
    japan.grounds = {
        "dem5a_png": lambda xs, ys: np.where(xs < middle, 20_000.0, 8.0) + np.zeros((ys.size, 1))
    }
    heights = fetch_heights(area, 128, [JAPAN]).heights
    assert np.isnan(heights[:, :62]).all()
    assert np.all(heights[:, 66:] == 8.0)


def test_a_failed_tile_of_japan_is_tried_again(
    japan: Japan, monkeypatch: pytest.MonkeyPatch
) -> None:
    japan.grounds = {"dem5a_png": flat(7.0)}
    failed: set[str] = set()

    def get(url: str) -> bytes:
        if url not in failed:
            failed.add(url)
            raise ConnectionResetError
        return japan.get(url)

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    assert np.all(fetch_heights(hakone(5.0), 128, [JAPAN]).heights == 7.0)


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


def test_the_layers_of_japan_are_not_mixed_with_the_kept_ones(japan: Japan) -> None:
    area = hakone(5.0)
    side = area[2] - area[0]
    # The best layer ends at the east of the first area
    japan.grounds = {"dem5a_png": west_of(area[2] + 100.0, 5.0), "dem5b_png": flat(6.0)}
    assert np.all(fetch_heights(area, 128, [JAPAN]).heights == 5.0)
    assert japan.layers() == ALL_LAYERS[1:2]
    moved = (area[0] + side / 2, area[1], area[2] + side / 2, area[3])
    # All of it from the next layer, and not only the part that the best one lacks
    assert np.all(fetch_heights(moved, 128, [JAPAN]).heights == 6.0)
    japan.asked.clear()
    assert np.all(fetch_heights(moved, 128, [JAPAN]).heights == 6.0)
    assert np.all(fetch_heights(area, 128, [JAPAN]).heights == 5.0)
    assert japan.asked == []


def test_a_missing_tile_of_japan_is_a_hole(japan: Japan, monkeypatch: pytest.MonkeyPatch) -> None:
    japan.grounds = {"dem_png": flat(9.0)}
    area = hakone(24.0, 256)
    fetch_heights(area, 256, [JAPAN])
    _, zoom, column, row = max(japan.asked)

    def get(url: str) -> bytes:
        if url.endswith(f"/{zoom}/{column}/{row}.png"):
            raise http_error(404)
        return japan.get(url)

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    forget_heights()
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

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    with pytest.raises(TopographyFailedError, match=f"HTTP {code}"):
        fetch_heights(hakone(4.8, 1024), 1024, [JAPAN])
    # The tiles already started, out of 25 or more, and no other layer
    assert japan.layers() == [("dem5a_png", 15)]
    assert len(japan.asked) <= topography_services.TILE_WORKERS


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
    # Its other layers may have the missing ones
    assert (grid.source, grid.failed_sources) == (JAPAN, (JAPAN,))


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
