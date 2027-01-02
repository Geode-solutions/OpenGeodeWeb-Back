"""The downloaded heights are kept on the computer: nothing is downloaded twice."""

from __future__ import annotations

# Standard library imports
import dataclasses
import datetime as dt
import itertools
import math
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_back.basemap import (
    topography_providers,
    topography_sources,
    topography_store,
)
from opengeodeweb_back.basemap.topography_services import CellsProvider
from opengeodeweb_back.basemap.topography_sources import (
    NoTopographyError,
    TopographyFailedError,
    fetch_heights,
)
from tests.topography_helpers import (
    CHAMONIX,
    IGN,
    IGN_HOST,
    SECOND,
    SECOND_HOST,
    Bounds,
    FakeServers,
    Ground,
    Heights,
    around,
    cell_centres,
    downloading,
    fetch_either,
    flat,
    http_error,
    inside,
    sloping_from,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from opengeodeweb_back.basemap.topography_sources import HeightGrid

pytestmark = pytest.mark.usefixtures("every_height_provider_offered")

IGN_MISSING = -99999.0
# Asked per cell of the IGN
ROWS, COLUMNS = 4, 2
AREA = around(6.87, 45.92, 10_000.0, 10_000.0)
# Cells a strip has at least, in both directions
THINNEST = 16


def moved(bounds: Bounds, across: float, up: float) -> Bounds:
    return (bounds[0] + across, bounds[1] + up, bounds[2] + across, bounds[3] + up)


def cell_of(grid: HeightGrid) -> float:
    columns: int = grid.heights.shape[1]
    return (grid.bounds_3857[2] - grid.bounds_3857[0]) / columns


def cells_asked(servers: FakeServers) -> list[tuple[int, int]]:
    """The rows and the columns of cells of each request."""
    return [
        (int(query["HEIGHT"]) // ROWS, int(query["WIDTH"]) // COLUMNS) for query in servers.queries
    ]


def new_cells(before: HeightGrid, after: HeightGrid) -> int:
    """How many cells of a grid are not in another one of the same step."""
    size = cell_of(before)
    first, second = (np.array(grid.bounds_3857) / size for grid in (before, after))
    common = np.minimum(first[2:], second[2:]) - np.maximum(first[:2], second[:2])
    return after.heights.size - round(float(np.prod(np.maximum(common, 0.0))))


@pytest.fixture
def hills(servers: FakeServers) -> Ground:
    """What both providers answer, the second one a metre higher."""
    ground = sloping_from(moved(AREA, -20_000.0, -20_000.0))
    servers.ign = ground
    servers.second = lambda xs, ys: ground(xs, ys) + 1.0
    return ground


def check_heights(grid: HeightGrid, ground: Ground) -> None:
    assert grid.heights == pytest.approx(ground(*cell_centres(grid)), abs=1e-3)


def test_the_same_area_sends_nothing_the_second_time(servers: FakeServers, hills: Ground) -> None:
    first = fetch_either(AREA, 128)
    assert servers.hosts == [IGN_HOST]
    second = fetch_either(AREA, 128)
    assert servers.hosts == [IGN_HOST]
    assert np.array_equal(second.heights, first.heights)
    assert second.bounds_3857 == first.bounds_3857
    assert second.source == IGN
    check_heights(second, hills)


def test_the_heights_are_read_from_the_folder(
    servers: FakeServers, hills: Ground, empty_basemap_cache: Path
) -> None:
    first = fetch_either(AREA, 128)
    folder = empty_basemap_cache / "topography"
    assert [path.name for path in folder.iterdir()] == [IGN]
    # Nothing is left of the temporary files
    assert not [path for path in folder.rglob("*") if path.name.startswith(".")]
    shutil.move(folder, folder.with_name("elsewhere"))
    assert np.array_equal(fetch_either(AREA, 128).heights, first.heights)
    assert len(servers.hosts) == 2
    check_heights(first, hills)


@pytest.mark.parametrize(("across", "up"), [(2_500.0, 0.0), (-2_500.0, 0.0), (0.0, 2_500.0)])
def test_a_neighbouring_area_asks_only_for_what_is_missing(
    servers: FakeServers, hills: Ground, across: float, up: float
) -> None:
    before = fetch_either(AREA, 128)
    servers.queries.clear()
    after = fetch_either(moved(AREA, across, up), 128)
    ((rows, columns),) = cells_asked(servers)
    assert rows * columns == new_cells(before, after) > 0
    check_heights(after, hills)


@pytest.mark.parametrize(("across", "up"), [(1, 1), (-1, 1), (1, -1), (-1, -1)])
def test_a_diagonal_move_asks_two_strips(
    servers: FakeServers, hills: Ground, across: int, up: int
) -> None:
    before = fetch_either(AREA, 128)
    servers.queries.clear()
    after = fetch_either(moved(AREA, across * 2_500.0, up * 3_500.0), 128)
    asked = cells_asked(servers)
    assert len(asked) == 2
    # No known cell is asked again
    assert sum(itertools.starmap(int.__mul__, asked)) == new_cells(before, after)
    check_heights(after, hills)


def test_an_area_around_the_known_one_is_asked_in_two_strips_at_most(
    servers: FakeServers, hills: Ground
) -> None:
    fetch_either(AREA, 128)
    x_min, y_min, x_max, y_max = AREA
    servers.queries.clear()
    wider = fetch_either((x_min - 2_500.0, y_min - 2_500.0, x_max + 2_500.0, y_max + 2_500.0), 192)
    assert 1 <= len(servers.queries) <= 2
    check_heights(wider, hills)


@pytest.mark.parametrize(("across", "up"), [(1, 0), (0, 1), (-1, 0), (0, -1)])
def test_a_thin_strip_is_widened(servers: FakeServers, hills: Ground, across: int, up: int) -> None:
    before = fetch_either(AREA, 128)
    servers.queries.clear()
    cell = cell_of(before)
    after = fetch_either(moved(AREA, across * cell, up * cell), 128)
    ((rows, columns),) = cells_asked(servers)
    assert min(rows, columns) == THINNEST
    # Over the known cells, never past the area
    assert max(rows, columns) <= max(after.heights.shape)
    left, bottom, right, top = map(float, servers.queries[0]["BBOX"].split(","))
    x_min, y_min, x_max, y_max = after.bounds_3857
    assert x_min - 1e-3 <= left < right <= x_max + 1e-3
    assert y_min - 1e-3 <= bottom < top <= y_max + 1e-3
    check_heights(after, hills)


def test_two_steps_are_never_mixed(servers: FakeServers, hills: Ground) -> None:
    coarse = fetch_either(AREA, 128)
    fine = fetch_either(AREA, 256)
    assert cell_of(coarse) == pytest.approx(2 * cell_of(fine))
    assert servers.hosts == [IGN_HOST] * 2
    check_heights(fine, hills)
    assert np.array_equal(fetch_either(AREA, 128).heights, coarse.heights)
    assert len(servers.hosts) == 2


def test_two_providers_are_never_mixed(servers: FakeServers, hills: Ground) -> None:
    fetch_heights(AREA, 128, [IGN])
    second = fetch_heights(AREA, 128, [SECOND])
    assert servers.hosts == [IGN_HOST, SECOND_HOST]
    check_heights(second, lambda xs, ys: hills(xs, ys) + 1.0)
    check_heights(fetch_heights(AREA, 128, [IGN]), hills)
    assert len(servers.hosts) == 2


def ign_provider() -> CellsProvider:
    ign = topography_providers.NATIONAL_PROVIDERS[0]
    assert isinstance(ign, CellsProvider)
    return ign


def only(monkeypatch: pytest.MonkeyPatch, provider: CellsProvider) -> None:
    monkeypatch.setattr(topography_sources, "NATIONAL_PROVIDERS", (provider,))


def of_another_year(bounds: Bounds, columns: int, rows: int) -> str:
    return f"{ign_provider().url(bounds, columns, rows)}&TIME=2030"


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(dataclasses.replace(ign_provider(), pixels_per_cell=(2, 2)), id="pixels"),
        pytest.param(dataclasses.replace(ign_provider(), missing=(12.0,)), id="missing"),
        pytest.param(dataclasses.replace(ign_provider(), url=of_another_year), id="address"),
    ],
)
def test_a_changed_source_is_not_mixed_with_the_former_one(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, changed: CellsProvider
) -> None:
    servers.ign = flat(1.0)
    fetch_heights(AREA, 128, [IGN])
    servers.ign = flat(2.0)
    only(monkeypatch, changed)
    assert np.all(fetch_heights(AREA, 128, [IGN]).heights == 2.0)


def test_no_height_is_kept(servers: FakeServers) -> None:
    servers.ign = flat(IGN_MISSING)
    for _ in range(2):
        with pytest.raises(NoTopographyError):
            fetch_heights(AREA, 128, [IGN])
    assert servers.hosts == [IGN_HOST]


def test_holes_are_kept_apart_from_the_cells_never_asked(servers: FakeServers) -> None:
    middle = (AREA[0] + AREA[2]) / 2

    def western(xs: Heights, ys: Heights) -> Heights:
        return np.where(xs < middle, 5.0, IGN_MISSING) + np.zeros((ys.size, 1))

    servers.ign = western
    before = fetch_heights(AREA, 128, [IGN])
    # The server would now have heights in the holes: they are not asked again
    servers.ign = flat(6.0)
    servers.queries.clear()
    after = fetch_heights(moved(AREA, 2_500.0, 0.0), 128, [IGN])
    ((rows, columns),) = cells_asked(servers)
    assert rows * columns == new_cells(before, after)
    xs, _ = cell_centres(after)
    size = cell_of(before)
    new = xs > before.bounds_3857[2]
    hole = (xs > middle + size) & ~new
    known = xs < middle - size
    assert np.all(after.heights[:, new] == 6.0)
    assert np.isnan(after.heights[:, hole]).all()
    assert np.all(after.heights[:, known] == 5.0)


def test_the_cells_outside_the_boxes_are_not_taken_for_holes(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    west = (-5.5, 41.2, 6.87, 51.2)
    only(monkeypatch, dataclasses.replace(ign_provider(), areas=(west,)))
    servers.ign = flat(5.0)
    partial = fetch_heights(AREA, 128, [IGN])
    covered = inside(partial, west)
    assert np.array_equal(~np.isnan(partial.heights), covered)
    fetch_heights(AREA, 128, [IGN])
    assert len(servers.hosts) == 1
    # The same source, its box once corrected
    only(monkeypatch, ign_provider())
    servers.queries.clear()
    assert np.all(fetch_heights(AREA, 128, [IGN]).heights == 5.0)
    ((rows, columns),) = cells_asked(servers)
    assert rows * columns == np.count_nonzero(~covered)


@pytest.mark.parametrize(
    "failure", [http_error(503), http_error(404), TimeoutError(), lambda _xs, _ys: np.zeros((2, 2))]
)
def test_a_failure_is_not_kept(
    servers: FakeServers, empty_basemap_cache: Path, failure: Exception | Ground
) -> None:
    servers.ign = failure
    with pytest.raises(TopographyFailedError):
        fetch_heights(AREA, 128, [IGN])
    assert not empty_basemap_cache.exists()
    servers.ign = flat(3.0)
    assert np.all(fetch_heights(AREA, 128, [IGN]).heights == 3.0)
    assert servers.hosts == [IGN_HOST] * 2


def test_a_strip_received_before_a_failure_is_kept(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers.ign = flat(3.0)
    fetch_heights(AREA, 128, [IGN])
    asked: list[str] = []

    def second_fails(url: str) -> bytes:
        asked.append(url)
        if len(asked) == 2:
            raise TimeoutError
        return servers.get(url)

    monkeypatch.setattr(topography_sources, "download", downloading(second_fails))
    diagonal = moved(AREA, 2_500.0, 2_500.0)
    with pytest.raises(TopographyFailedError):
        fetch_heights(diagonal, 128, [IGN])
    assert len(asked) == 2
    assert np.all(fetch_heights(diagonal, 128, [IGN]).heights == 3.0)
    # Only the one that failed
    assert asked[2:] == asked[1:2]


@pytest.mark.parametrize(
    "damage",
    [
        lambda _body: b"",
        lambda _body: b"not heights",
        lambda body: body[: len(body) // 2],
        lambda body: body[:-1],
        lambda body: body[:40] + bytes([body[40] ^ 255]) + body[41:],
    ],
    ids=["empty", "text", "half", "one byte less", "one byte changed"],
)
def test_a_broken_file_is_asked_again(
    servers: FakeServers,
    hills: Ground,
    empty_basemap_cache: Path,
    damage: Callable[[bytes], bytes],
) -> None:
    first = fetch_either(AREA, 128)
    files = [path for path in empty_basemap_cache.rglob("*") if path.is_file()]
    assert files
    for file in files:
        file.write_bytes(damage(file.read_bytes()))
    again = fetch_either(AREA, 128)
    assert servers.hosts == [IGN_HOST] * 2
    assert np.array_equal(again.heights, first.heights)
    # Written again
    fetch_either(AREA, 128)
    assert len(servers.hosts) == 2
    check_heights(again, hills)


def test_heights_that_cannot_be_kept_are_still_used(
    servers: FakeServers, hills: Ground, empty_basemap_cache: Path
) -> None:
    empty_basemap_cache.write_text("a file instead of the folder")
    check_heights(fetch_either(AREA, 128), hills)
    check_heights(fetch_either(AREA, 128), hills)
    assert servers.hosts == [IGN_HOST] * 2


def test_two_requests_at_once(
    servers: FakeServers, hills: Ground, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Side by side in the same squares, answered at the same time
    areas = [moved(AREA, across, 0.0) for across in (0.0, 1_000.0, 2_000.0, 3_000.0)]
    together = threading.Barrier(len(areas), timeout=10)

    def get(url: str) -> bytes:
        body = servers.get(url)
        together.wait()
        return body

    monkeypatch.setattr(topography_sources, "download", downloading(get))
    with ThreadPoolExecutor(len(areas)) as pool:
        grids = list(pool.map(lambda area: fetch_either(area, 128), areas))
    for grid in grids:
        check_heights(grid, hills)
    # No cell was lost: nothing more is asked
    asked = len(servers.hosts)
    for area in areas:
        check_heights(fetch_either(area, 128), hills)
    assert len(servers.hosts) == asked


def repeating(xs: Heights, ys: Heights) -> Heights:
    """A regular slope whose rows are taken, from the start of each request, in a coarser grid."""
    size = (ys[0] - ys[-1]) / (ys.size - 1)
    rows = (np.arange(ys.size) * 0.73).astype(int) / 0.73
    heights: Heights = 1_000.0 + (ys[0] - rows * size - AREA[1])[:, None] / 20 + xs / 1e6
    return heights


@pytest.mark.parametrize("up", [2_500.0, -2_500.0, 100.0, -100.0])
def test_the_joins_of_strips_leave_no_step(servers: FakeServers, up: float) -> None:
    servers.ign = repeating
    fetch_heights(AREA, 128, [IGN])
    after = fetch_heights(moved(AREA, 0.0, up), 128, [IGN])
    assert len(servers.hosts) == 2
    steps = -np.diff(after.heights, axis=0)
    # As within a single request
    assert float(np.abs(steps / steps.mean() - 1).max()) < 0.35


def test_the_margin_around_a_strip_is_not_kept(
    servers: FakeServers, hills: Ground, monkeypatch: pytest.MonkeyPatch
) -> None:
    only(monkeypatch, dataclasses.replace(ign_provider(), border_ratio=1 / 8))
    before = fetch_heights(CHAMONIX, 128, [IGN])
    after = fetch_heights(moved(CHAMONIX, 2_500.0, 0.0), 128, [IGN])
    assert len(servers.hosts) == 2
    assert not math.isnan(before.heights.sum() + after.heights.sum())
    check_heights(after, hills)


DOWNLOADED = dt.date(2026, 12, 30)


def on(monkeypatch: pytest.MonkeyPatch, days: int) -> None:
    """Some days after the first download."""
    day = DOWNLOADED + dt.timedelta(days=days)
    monkeypatch.setattr(topography_store, "today", lambda: day, raising=False)


def dated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes the IGN the only provider, with the day in its credit."""
    only(
        monkeypatch,
        dataclasses.replace(ign_provider(), attribution="IGN {downloaded:%Y-%m-%d}"),
    )


def test_the_credit_has_the_day_of_the_download(
    servers: FakeServers, hills: Ground, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated(monkeypatch)
    on(monkeypatch, 0)
    assert fetch_heights(AREA, 128, [IGN]).attribution == "IGN 2026-12-30"
    on(monkeypatch, 3)
    kept = fetch_heights(AREA, 128, [IGN])
    assert kept.attribution == "IGN 2026-12-30"
    check_heights(kept, hills)
    assert len(servers.hosts) == 1
    # The oldest one of its heights
    assert fetch_heights(moved(AREA, 2_500.0, 0.0), 128, [IGN]).attribution == "IGN 2026-12-30"
    assert fetch_heights(moved(AREA, 90_000.0, 0.0), 128, [IGN]).attribution == "IGN 2027-01-02"


@pytest.mark.usefixtures("hills")
def test_identical_requests_have_the_same_credit(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated(monkeypatch)
    on(monkeypatch, 0)
    fetch_heights(AREA, 128, [IGN])
    on(monkeypatch, 3)
    # Beside the first area, none of its cells being known: some of its squares are
    beside = moved(AREA, 1.1 * (AREA[2] - AREA[0]), 0.0)
    first, second = (fetch_heights(beside, 128, [IGN]).attribution for _ in range(2))
    assert len(servers.hosts) == 2
    assert first == second == "IGN 2026-12-30"


@pytest.mark.parametrize(("days", "requests"), [(180, 1), (181, 2), (-1, 2)])
@pytest.mark.usefixtures("hills")
def test_old_heights_are_asked_again(
    servers: FakeServers, monkeypatch: pytest.MonkeyPatch, days: int, requests: int
) -> None:
    dated(monkeypatch)
    on(monkeypatch, 0)
    fetch_heights(AREA, 128, [IGN])
    on(monkeypatch, days)
    fetch_heights(AREA, 128, [IGN])
    grid = fetch_heights(AREA, 128, [IGN])
    assert len(servers.hosts) == requests
    day = DOWNLOADED + dt.timedelta(days=days if requests == 2 else 0)
    assert grid.attribution == f"IGN {day}"


def test_two_rectangles_are_asked_only_when_they_spare_much(
    servers: FakeServers, hills: Ground
) -> None:
    fetch_either(AREA, 128)
    servers.queries.clear()
    # A tenth of the cells is known, in a corner
    after = fetch_either(moved(AREA, 6_800.0, 6_800.0), 128)
    assert cells_asked(servers) == [after.heights.shape]
    check_heights(after, hills)
