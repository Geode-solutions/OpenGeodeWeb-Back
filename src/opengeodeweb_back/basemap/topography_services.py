from __future__ import annotations

# Standard library imports
import itertools
import math
import threading
import time
import urllib.error
import urllib.parse
from abc import ABC, abstractmethod
from concurrent.futures import CancelledError
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, override

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_tiles import (
    DOWNLOAD_ERRORS,
    HALF_WORLD,
    TileRange,
    download_pool,
)
from opengeodeweb_back.basemap.topography_cog import Cog, Copies, Part
from opengeodeweb_back.basemap.topography_formats import (
    GSI_TILE_PIXELS,
    PIXEL_BYTES,
    NotHeightsError,
    decode_gsi_png,
    decode_placed_tiff,
    decode_stac_items,
    most_bytes,
)
from opengeodeweb_back.basemap.topography_grid import (
    MIN_SIDE,
    MIN_STRIP,
    OUTER_CELLS,
    ROUNDING,
    UNKNOWN,
    Block,
    around,
    bilinear,
    covered_part,
    sampled,
    without_missing,
)
from opengeodeweb_back.basemap.topography_requests import coarsest_copy
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, WGS84, convert_xy, convert_xy_corners

if TYPE_CHECKING:
    import re
    from collections.abc import Callable, Iterator

    import numpy.typing as npt
    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.basemap.topography_cog import Window
    from opengeodeweb_back.basemap.topography_formats import Bounds, Heights
    from opengeodeweb_back.basemap.topography_grid import Cells
    from opengeodeweb_back.basemap.topography_requests import Request

# As in the registry of the geological maps: "to_check" until the licence was read, or while the
# service does not answer well enough
type Status = Literal["verified", "to_check"]
# The heights of a body, as a number of rows and columns, the north row first, and their bounds
# when it gives them
type Decoder = Callable[[bytes, int, int], tuple[Heights, Bounds | None]]

# Rows and columns of pixels asked per cell, then averaged, unless the provider needs others: many
# servers take the nearest height of their own grid, which is rough with a single pixel. The mean of
# two rows does not hide the ones a server repeats: these draw steps on the slopes
PIXELS_PER_CELL = (2, 2)
# Valid pixels a cell needs, as a part of them
MIN_VALID_PIXELS = 0.5
# Cells on a side: cut in smaller blocks, a surface may get some of a single cell, and the answer of
# a single pixel of Poland cannot be read
MIN_BLOCK_SIDE = 3
# Requests one surface takes at most from a provider asked by blocks, the ones sent again included:
# larger areas skip it. It gets a few at once
MAX_BLOCKS = 24
BLOCK_WORKERS = 4
# Of them, the ones sent again as the server closed the connection without an answer
MAX_RECONNECTIONS = 4
# Times largest_block, and largest_extent: what the outermost cells of a surface may add to them.
# A block of their own would cost a request, and the whole area would be refused for them
BLOCK_TOLERANCE = 1.2
# Of it, what the blocks may have without them: an area as large as some whole blocks is a little
# wider on the side of the equator
BLOCK_ROUNDING = 1.02
EXTENT_TOLERANCE = 1.05
# Around the cells sampled in another grid: the server may leave out the pixels on the sides
GRID_MARGIN_PIXELS = 2
# Parts of a pixel an answer may be away from the bounds asked: measured under 0.0001 for the
# services answering them
MAX_SHIFT = 0.1
# Times the pixels asked. Hesse answers finer ones, the others the very ones asked
MAX_COARSENING = 1.5
# As a part of the pixels of our table, how different the ones of a file may be: the copy to read is
# chosen with the table. The real ones are the same but for rounding
SAME_PIXEL = 0.001
# Of one layer. A few at once: more than for blocks, as they are small files or parts of files
MAX_TILES = 64
TILE_WORKERS = 8
# Files one surface may need: larger areas skip the provider
MAX_FILES = 64
# What may be asked of them: the real ones need far less
MAX_PARTS = 400
MAX_PARTS_BYTES = 100_000_000
# Of a list of files. The real ones have a few surveys of each: up to three for now
MAX_PAGES = 5
# Of one page: its hundred items take some kilobytes each
MAX_PAGE_BYTES = 1 << 22
# The server is asked too much
REFUSALS = (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE)


@dataclass(frozen=True)
class Connection:
    """The servers, as they may be asked for one surface."""

    get: Callable[[str, int], bytes]  # the body of an address, up to a number of bytes
    get_range: Callable[[str, int, int], bytes]  # from a place, up to a number of bytes
    deadline: float  # of time.monotonic

    def all[Asked, Body](
        self, get: Callable[[Asked], Body], asked: list[Asked], workers: int
    ) -> list[Body]:
        """What is got for each address, or for each other thing asked, in order."""
        # A pool of its own: when it hangs, it takes no thread from the next providers
        with download_pool(min(len(asked), workers)) as pool:
            return list(pool.map(get, asked, timeout=self.deadline - time.monotonic()))


# Of the cells of a block: the ones to ask, or the ones a provider may have
type Mask = npt.NDArray[np.bool_]


def _all_cells(block: Block) -> Mask:
    return np.ones((block.rows, block.columns), dtype=np.bool_)


@dataclass(frozen=True)
class Answer:
    """Heights a provider can give for the cells it covers, not asked yet.

    They come by parts, which may be wider than the cells to ask. The ones received before a failure
    are given first.
    """

    name: str  # who fails when it does
    origin: str  # all that changes the heights of a cell: the address, the layer, the pixels
    # Of some of the cells covered, at least for the ones to ask
    ask: Callable[[Block, Mask], Iterator[tuple[Block, Heights]]]
    # The cells of a block that our tables do not leave out
    reached: Callable[[Block], Mask] = _all_cells
    # How many requests some cells take, and how many they all may
    requests: Callable[[Block, Mask], int] = lambda _block, _wanted: 1
    most_requests: int = 2


def _at_once(
    heights: Callable[[Block], Heights],
) -> Callable[[Block, Mask], Iterator[tuple[Block, Heights]]]:
    def ask(block: Block, _wanted: Mask) -> Iterator[tuple[Block, Heights]]:
        yield block, heights(block)

    return ask


@dataclass(frozen=True, kw_only=True)
class Provider(ABC):
    """A service of raw ground heights covering a country, or a part of it.

    Who receives the area when it is asked, and what the licence of the heights allows. Its
    subclasses say how it is asked.
    """

    source: str
    name: str
    provider: str  # who receives the request, shown to the user before
    country: str  # of the provider, ISO 3166-1 alpha-2
    # In the EU or the EEA, or under an adequacy decision covering this provider
    equivalent_protection: bool
    licence: str  # its name, then its address
    status: Status
    # Whether the heights may be saved in a project, shared, exported and shown in screenshots,
    # commercial use included, with the credit: not allowed until the licence was checked
    exportable: bool = False

    # Where it has heights, as (west, south, east, north) degrees
    areas: tuple[Bounds, ...]
    # {downloaded} is replaced by the day of the download, the oldest one. Where the licence asks
    # for it, it says that the heights are modified: they are resampled
    attribution: str
    height_reference: str
    # Metres on the ground between its heights, the closest ones where it varies: no others are
    # asked
    finest_spacing: float
    # Whether they are on a grid in degrees or in Web Mercator, closer to each other near the poles:
    # finest_spacing is then the one at the equator
    narrows: bool = False
    # Heights meaning that there is none, besides the ones no ground can have
    missing: tuple[float, ...] = ()
    # Metres on the ground, None without a limit: larger areas skip the provider. Up to a
    # twentieth more is asked, for the outermost cells
    largest_extent: float | None = None

    @property
    def is_offered(self) -> bool:
        """Whether it may be listed and contacted: the heights always end up in the project."""
        return self.status == "verified" and self.exportable

    @property
    @abstractmethod
    def address(self) -> str:
        """An address of its heights, at any place, with what is asked there."""

    @property
    def host(self) -> str:
        """The server asked for the heights, which may not belong to the provider."""
        return urllib.parse.urlsplit(self.address).netloc

    def _origin(self, *details: object) -> str:
        return "\n".join(map(str, (self.address, self.missing, *details)))

    @abstractmethod
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        """The heights to choose from, never to mix, the preferred first."""

    def finest_spacing_at(self, stretch: float) -> float:
        """Metres on the ground between its heights, where Web Mercator is stretched that much."""
        return self.finest_spacing / stretch if self.narrows else self.finest_spacing

    def covered(self, cells: Cells) -> Block:
        """The cells it is asked for."""
        return covered_part(self.areas, cells)

    def can_answer(self, cells: Cells) -> bool:
        """Whether it is offered, and covers enough cells but not too many for it."""
        covered = self.covered(cells)
        if not self.is_offered or min(covered.rows, covered.columns) < MIN_SIDE:
            return False
        if self.largest_extent is None:
            return True
        side = max(covered.rows, covered.columns)
        return (
            (side - OUTER_CELLS) * cells.spacing <= self.largest_extent
            and side * cells.spacing <= EXTENT_TOLERANCE * self.largest_extent
        )


def _even_parts(length: int, count: int) -> list[tuple[int, int]]:
    """The start and the end of each part, without a small one left at the end."""
    return list(itertools.pairwise(length * index // count for index in range(count + 1)))


def _at_bounds(pixels: Heights, placed: Bounds, asked: Bounds, border_ratio: float) -> Heights:
    """The pixels of the bounds asked, from the ones of the bounds of an answer.

    Raises NotHeightsError when these are others, or wider on a side by more than border_ratio of
    the longest side asked.
    """
    rows, columns = pixels.shape
    width, height = (asked[2] - asked[0]) / columns, (asked[3] - asked[1]) / rows
    # How much wider on each side, in pixels
    wider = (
        (asked[0] - placed[0]) / width,
        (asked[1] - placed[1]) / height,
        (placed[2] - asked[2]) / width,
        (placed[3] - asked[3]) / height,
    )
    if max(map(abs, wider)) <= MAX_SHIFT:
        return pixels
    # In pixels too, whose width and height may differ
    border = border_ratio * max(asked[2] - asked[0], asked[3] - asked[1])
    beside, above = border / width, border / height
    allowed = (beside, above, beside, above)
    if min(wider) < -MAX_SHIFT or any(
        side > most for side, most in zip(wider, allowed, strict=True)
    ):
        raise NotHeightsError
    xs = asked[0] + (np.arange(columns) + 0.5) * width
    ys = asked[3] - (np.arange(rows) + 0.5) * height
    return sampled(pixels, placed, *np.meshgrid(xs, ys))


class _BlockServer:
    """A server asked for the blocks of one surface, and no more once one failed.

    A connection closed without an answer is opened again, a few times in all: seen in Poland, where
    it came at once for some blocks while the others were answered. Not once the surface is over.
    """

    def __init__(self, reconnections: int, deadline: float) -> None:
        self._reconnections = reconnections
        self._deadline = deadline  # of time.monotonic
        self._has_failed = False
        self._lock = threading.Lock()

    def stop(self) -> None:
        """From now on, nothing more is asked."""
        self._has_failed = True

    def ask(self, get: Callable[[], bytes]) -> bytes:
        if self._has_failed:
            raise CancelledError
        try:
            try:
                return get()
            except ConnectionError:
                with self._lock:
                    self._reconnections -= 1
                    if self._reconnections < 0 or time.monotonic() >= self._deadline:
                        raise
                if self._has_failed:
                    raise CancelledError from None
                return get()
        except DOWNLOAD_ERRORS:
            self.stop()
            raise


@dataclass(frozen=True, kw_only=True)
class CellsProvider(Provider):
    """A service answering the Web Mercator cells asked."""

    url: Request
    decode: Decoder
    # The most its format takes for a pixel
    pixel_bytes: int = PIXEL_BYTES
    # Rows, then columns
    pixels_per_cell: tuple[int, int] = PIXELS_PER_CELL
    # Metres on the ground, None to ask the whole area at once. Up to a fifth more is asked, rather
    # than the outermost cells alone
    largest_block: float | None = None
    # Requests for one surface: fewer for a server too slow to answer them all in time
    max_blocks: int = MAX_BLOCKS
    # Whether it may answer a block without any height where there are some: it is not kept
    doubtful_when_empty: bool = False
    # Pixels per side of one request, the ones added by border_ratio included, None without a limit
    largest_pixels: int | None = None
    # Metres on the ground: larger cells get a single pixel, for a server too slow to average more.
    # Not below the spacing of its data, as rows would be repeated. None to always average
    single_pixel_above: float | None = None
    # Asked around the area then cut, as a part of its side: for servers answering up to this much
    # wider than asked on each side, with empty corners. The others answer the very bounds asked
    border_ratio: float = 0.0

    @property
    @override
    def address(self) -> str:
        return self.url((0.0, 0.0, 1.0, 1.0), 1, 1)

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        blocks = self._blocks(cells, self.covered(cells))
        # A move may take two strips where the whole area is a single request
        most = max(2, len(blocks))
        reconnections = min(MAX_RECONNECTIONS, MAX_BLOCKS - most)
        server = _BlockServer(reconnections, connection.deadline)
        parts_to_ask = partial(_parts_to_ask, blocks)
        yield Answer(
            self.name,
            self._origin(self._pixels_per_cell(cells)),
            lambda asked, wanted: self._heights(
                cells, connection, server, parts_to_ask(asked, wanted)
            ),
            requests=lambda asked, wanted: len(parts_to_ask(asked, wanted)),
            most_requests=most,
        )

    @override
    def can_answer(self, cells: Cells) -> bool:
        if not super().can_answer(cells):
            return False
        covered = self.covered(cells)
        if self.largest_block and self._cells_of_a_block(cells, covered) < MIN_BLOCK_SIDE:
            return False
        blocks = self._blocks(cells, covered)
        return len(blocks) <= self.max_blocks

    def _pixels_per_cell(self, cells: Cells) -> tuple[int, int]:
        above = self.single_pixel_above
        return (1, 1) if above is not None and cells.spacing > above else self.pixels_per_cell

    def _margin(self, side: int) -> int:
        """The cells to ask on each side of blocks of a side."""
        return math.ceil(side * self.border_ratio)

    def _largest_side(self, cells: Cells, covered: Block) -> int:
        """The cells to ask at once in each direction, at most largest_pixels with the margin."""
        side = max(covered.rows, covered.columns)
        if self.largest_pixels is not None:
            largest = self.largest_pixels // max(self._pixels_per_cell(cells))
            side = min(side, largest)
            while side + 2 * self._margin(side) > largest:
                side -= 1
        return side

    def _cells_of_a_block(self, cells: Cells, covered: Block) -> int:
        """The most cells on a side, for largest_block."""
        if self.largest_block is None:
            return max(covered.rows, covered.columns)
        return int(BLOCK_TOLERANCE * self.largest_block / cells.widest(covered))

    def _blocks(self, cells: Cells, covered: Block) -> list[Block]:
        """The cells to ask at once, at most largest_block and largest_pixels wide and high."""
        most = min(self._largest_side(cells, covered), self._cells_of_a_block(cells, covered))
        largest = self.largest_block
        wanted = math.inf if largest is None else BLOCK_ROUNDING * largest / cells.widest(covered)

        def parts(length: int) -> list[tuple[int, int]]:
            # The outermost cells only widen the blocks, when they can
            count = max(1, math.ceil((length - OUTER_CELLS) / wanted), math.ceil(length / most))
            return _even_parts(length, count)

        return [
            Block(covered.top + top, covered.left + left, bottom - top, right - left)
            for top, bottom in parts(covered.rows)
            for left, right in parts(covered.columns)
        ]

    def _block_heights(
        self, asked: Block, bounds: Bounds, per_cell: tuple[int, int], body: bytes
    ) -> Heights:
        """The heights of the cells asked, each the mean of its pixels."""
        rows, columns = asked.rows, asked.columns
        down, across = per_cell
        decoded, placed = self.decode(body, rows * down, columns * across)
        pixels = without_missing(decoded, self.missing)
        if placed is not None:
            pixels = _at_bounds(pixels, placed, bounds, self.border_ratio)
        pixels = pixels.reshape(rows, down, columns, across)
        valid = np.count_nonzero(~np.isnan(pixels), axis=(1, 3))
        heights: Heights = np.nansum(pixels, axis=(1, 3)) / np.maximum(valid, 1)
        heights[valid < MIN_VALID_PIXELS * down * across] = np.nan
        return heights

    def _heights(
        self,
        cells: Cells,
        connection: Connection,
        server: _BlockServer,
        parts: list[Block],
    ) -> Iterator[tuple[Block, Heights]]:
        """The heights of each part.

        Raises the first failure after the last part received.
        """
        down, across = per_cell = self._pixels_per_cell(cells)
        margin = self._margin(max(max(part.rows, part.columns) for part in parts))
        # Around the area, but not outside the boxes either
        limits = covered_part(self.areas, cells, margin)
        wider = [part.widened(margin).within(limits) for part in parts]

        def body_of(wide: Block) -> bytes:
            rows, columns = wide.rows * down, wide.columns * across
            return connection.get(
                self.url(cells.bounds_of(wide), columns, rows),
                most_bytes(rows, columns, self.pixel_bytes),
            )

        failure: Exception | None = None
        with download_pool(min(len(parts), BLOCK_WORKERS)) as pool:
            answers = [pool.submit(server.ask, partial(body_of, wide)) for wide in wider]
            for part, wide, answer in zip(parts, wider, answers, strict=True):
                try:
                    left = max(0.0, connection.deadline - time.monotonic())
                    pixels = self._block_heights(
                        wide, cells.bounds_of(wide), per_cell, answer.result(left)
                    )
                except CancelledError:
                    continue
                except (*DOWNLOAD_ERRORS, NotHeightsError) as error:
                    failure = failure or error
                    # No more requests, but the ones already sent may be answered
                    server.stop()
                    for following in answers:
                        following.cancel()
                    continue
                heights = pixels[part.inside(wide)]
                if self.doubtful_when_empty and np.isnan(heights).all():
                    heights = np.full_like(heights, UNKNOWN)
                yield part, heights
        if failure is not None:
            raise failure


def _parts_to_ask(blocks: list[Block], asked: Block, wanted: Mask) -> list[Block]:
    """Of each block, the rectangle around the cells wanted, which are given for the ones asked."""
    parts = []
    for block in blocks:
        common = block.within(asked)
        if common.is_empty:
            continue
        found = around(wanted[common.inside(asked)])
        if found is not None:
            part = found.moved(common.top, common.left)
            parts.append(part.at_least(MIN_STRIP, block))
    return parts


def _centres(
    cells: Cells, covered: Block, crs: og_geosciences.GeographicCoordinateSystemInfo
) -> Heights:
    """The centres of the cells in another CRS, row by row: one (x, y) each."""
    xs, ys = (axis.ravel() for axis in np.meshgrid(*cells.centres_of(covered)))
    return convert_xy(np.column_stack((xs, ys)), WEB_MERCATOR, crs)


def _cell_sides(
    cells: Cells, covered: Block, crs: og_geosciences.GeographicCoordinateSystemInfo
) -> tuple[float, float]:
    """The side of a cell in another CRS where it is turned, in the units of x and of y."""
    south_west, south_east, north_west, _ = convert_xy_corners(
        cells.bounds_of(covered), WEB_MERCATOR, crs
    )
    across, up = (
        math.hypot(
            (south_east[axis] - south_west[axis]) / covered.columns,
            (north_west[axis] - south_west[axis]) / covered.rows,
        )
        for axis in range(2)
    )
    return across, up


def _check_grid(heights: Heights, placed: Bounds, asked: Bounds, sizes: list[float]) -> None:
    """Raises NotHeightsError when an answer does not hold the bounds and the pixels asked."""
    rows, columns = heights.shape
    for axis, count in enumerate((columns, rows)):
        pixel = (placed[axis + 2] - placed[axis]) / count
        # Hesse moves the sides to the ones of its pixels: up to one is missing on each side
        before, after = placed[axis] - asked[axis], asked[axis + 2] - placed[axis + 2]
        if pixel > MAX_COARSENING * sizes[axis] or max(before, after) > (1 + ROUNDING) * pixel:
            raise NotHeightsError


@dataclass(frozen=True, kw_only=True)
class GridProvider(Provider):
    """A service answering a GeoTIFF in a CRS of its own, not always of the size asked.

    The cells take the heights found at their centres.
    """

    url: Request  # the bounds in its CRS
    crs: og_geosciences.GeographicCoordinateSystemInfo
    # Asked along a side of a cell, at most
    pixels_per_side: int = 2
    # The side of its sheets, from the origin of its CRS and in its units, for a server leaving
    # empty the pixels across two of them: no pixel is. None when it does not
    sheet_side: float | None = None
    # The bounds of its heights in its CRS, for a server refusing any area going past them
    extent: Bounds | None = None
    # For a server having coarser copies of its heights: the sides of their pixels
    copies: tuple[int, ...] = ()

    @property
    @override
    def address(self) -> str:
        return self.url((0.0, 0.0, 1.0, 1.0), 1, 1)

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        covered = self.covered(cells)
        # The same ones for all the parts asked
        sizes = self._pixel_sizes(cells, covered)
        origin = self._origin(
            self.pixels_per_side,
            self.sheet_side,
            # The cells on its sides have no height, as their pixels are not all asked
            self.extent,
            coarsest_copy(self.copies, sizes[0]),
        )
        heights = partial(self._heights, cells, connection, sizes)
        yield Answer(self.name, origin, _at_once(heights), partial(self._reached, cells))

    def _reached(self, cells: Cells, block: Block) -> Mask:
        """The cells in its extent."""
        if self.extent is None:
            return _all_cells(block)
        centres = _centres(cells, block, self.crs)
        inside = (centres >= self.extent[:2]) & (centres <= self.extent[2:])
        mask: Mask = inside.all(axis=1).reshape(block.rows, block.columns)
        return mask

    def _pixel_sizes(self, cells: Cells, covered: Block) -> list[float]:
        """The width and the height of the pixels to ask, in the CRS of the provider."""
        # Smaller pixels would repeat its heights
        pixels_per_side = min(self.pixels_per_side, cells.spacing / self.finest_spacing)
        sizes = []
        for side in _cell_sides(cells, covered, self.crs):
            size = side / pixels_per_side
            if self.sheet_side is not None:
                size = self.sheet_side / math.ceil(self.sheet_side / size)
            sizes.append(size)
        return sizes

    def _largest_answer(self, asked: Bounds, columns: int, rows: int) -> tuple[int, int]:
        """The rows and the columns an answer may have.

        One more than asked on each side, as the server may move them to its own grid, and the
        smaller pixels of its copies when it has some.
        """
        if self.copies:
            pixel = coarsest_copy(self.copies, (asked[2] - asked[0]) / columns)
            side = pixel or self.finest_spacing
            columns = math.ceil((asked[2] - asked[0]) / side)
            rows = math.ceil((asked[3] - asked[1]) / side)
        return rows + 2, columns + 2

    def _heights(
        self, cells: Cells, connection: Connection, pixel: list[float], covered: Block
    ) -> Heights:
        """The heights of the cells covered, found at their centres in the grid of the provider."""
        centres = _centres(cells, covered, self.crs)
        sizes = np.array(pixel)
        # Whole pixels from the origin of the CRS, as the sheets of the provider
        first = np.floor(centres.min(axis=0) / sizes) - GRID_MARGIN_PIXELS
        last = np.ceil(centres.max(axis=0) / sizes) + GRID_MARGIN_PIXELS
        if self.extent is not None:
            first = np.maximum(first, np.ceil(np.array(self.extent[:2]) / sizes))
            last = np.minimum(last, np.floor(np.array(self.extent[2:]) / sizes))
            if np.any(last <= first):
                return np.full((covered.rows, covered.columns), np.nan)
        (x_min, y_min), (x_max, y_max) = (first * sizes).tolist(), (last * sizes).tolist()
        columns, rows = (last - first).astype(int).tolist()
        asked = (x_min, y_min, x_max, y_max)
        largest = self._largest_answer(asked, columns, rows)
        get = partial(connection.get, self.url(asked, columns, rows))
        (body,) = connection.all(get, [most_bytes(*largest)], 1)
        # The server may have moved the bounds to its own grid
        decoded, placed = decode_placed_tiff(body, *largest)
        _check_grid(decoded, placed, asked, pixel)
        pixels = without_missing(decoded, self.missing)
        heights = sampled(pixels, placed, centres[:, 0], centres[:, 1])
        return heights.reshape(covered.rows, covered.columns)


@dataclass(frozen=True)
class TileLayer:
    """Heights of one origin, as tiles of the Web Mercator grid of the maps."""

    name: str
    largest_zoom: int


def tile_pixel(zoom: int) -> float:
    """The side of the pixels of a zoom, in metres of Web Mercator."""
    return 2 * HALF_WORLD / (GSI_TILE_PIXELS << zoom)


def _tiles_of(cells: Cells, covered: Block, zoom: int) -> TileRange:
    """The tiles with the pixels around the centres of the cells."""
    xs, ys = cells.centres_of(covered)
    pixel, last = tile_pixel(zoom), (1 << zoom) - 1

    def tile(pixels: float) -> int:
        return min(last, max(0, math.floor(pixels) // GSI_TILE_PIXELS))

    return TileRange(
        zoom,
        x_min=tile((xs[0] + HALF_WORLD) / pixel - 0.5),
        x_max=tile((xs[-1] + HALF_WORLD) / pixel + 0.5),
        y_min=tile((HALF_WORLD - ys[0]) / pixel - 0.5),
        y_max=tile((HALF_WORLD - ys[-1]) / pixel + 0.5),
    )


class _Server:
    """A server asked many times for one surface, and no more once it refuses or is too late."""

    def __init__(self, deadline: float) -> None:
        self._deadline = deadline
        self.refusal: urllib.error.HTTPError | None = None

    def ask(self, get: Callable[[], bytes]) -> bytes | None:
        """What it answers, None when it does not have it.

        A failed connection is tried again once: one of many would lose the whole surface.
        """
        try:
            return self._ask_once(get)
        except urllib.error.HTTPError:
            raise
        except DOWNLOAD_ERRORS:
            return self._ask_once(get)

    def _ask_once(self, get: Callable[[], bytes]) -> bytes | None:
        if self.refusal is not None:
            raise self.refusal
        if time.monotonic() >= self._deadline:
            raise TimeoutError
        try:
            return get()
        except urllib.error.HTTPError as error:
            if error.code in REFUSALS:
                self.refusal = error
            if error.code != HTTPStatus.NOT_FOUND:
                raise
            error.close()
            return None


@dataclass(frozen=True, kw_only=True)
class TileProvider(Provider):
    """A service of map tiles whose colors are heights, with several layers, the best first."""

    url: Callable[[str, int, int, int], str]  # of a layer, a zoom, a column and a row
    layers: tuple[TileLayer, ...]

    @property
    @override
    def address(self) -> str:
        return self.url(self.layers[0].name, 0, 0, 0)

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        covered = self.covered(cells)
        server = _Server(connection.deadline)
        for asked in self._layer_zooms(cells, covered):
            # Seen after each layer, before the next one
            if server.refusal is not None:
                return
            layer, zoom = asked
            origin = self._origin(self.url(layer, zoom, 0, 0))
            ask = partial(self._layer_heights, server, asked, cells, connection)
            yield Answer(f"{self.name} ({layer})", origin, _at_once(ask))

    def _layer_zooms(self, cells: Cells, covered: Block) -> list[tuple[str, int]]:
        """The layers to ask, in order, each with its zoom."""
        # The coarsest zoom not coarser than the cells
        wanted = max(0, math.ceil(math.log2(tile_pixel(0) / cells.size) - ROUNDING))
        # Only the layers whose finest heights are useful: the last one has enough detail otherwise
        useful = [layer for layer in self.layers if layer.largest_zoom <= wanted]
        asked = []
        for layer in useful or self.layers[-1:]:
            zooms = range(min(wanted, layer.largest_zoom), -1, -1)
            ranges = (_tiles_of(cells, covered, zoom) for zoom in zooms)
            # Up to twice as coarse as wanted, when the area is over too many tiles
            tiles = next(tiles for tiles in ranges if len(tiles.tiles()) <= MAX_TILES)
            asked.append((layer.name, tiles.z))
        return asked

    def _layer_heights(
        self,
        server: _Server,
        asked: tuple[str, int],
        cells: Cells,
        connection: Connection,
        covered: Block,
    ) -> Heights:
        """The heights of a layer at the centres of the cells covered."""
        layer, zoom = asked
        tiles = _tiles_of(cells, covered, zoom)
        side = GSI_TILE_PIXELS
        # NaN in the missing tiles
        mosaic = np.full(
            ((tiles.y_max - tiles.y_min + 1) * side, (tiles.x_max - tiles.x_min + 1) * side), np.nan
        )
        places = tiles.tiles()

        def tile(url: str) -> Heights | None:
            body = server.ask(partial(connection.get, url, most_bytes(side, side)))
            return None if body is None else decode_gsi_png(body)

        urls = [self.url(layer, tiles.z, x, y) for x, y in places]
        for (x, y), heights in zip(places, connection.all(tile, urls, TILE_WORKERS), strict=True):
            if heights is not None:
                top, left = (y - tiles.y_min) * side, (x - tiles.x_min) * side
                mosaic[top : top + side, left : left + side] = without_missing(
                    heights, self.missing
                )
        xs, ys = cells.centres_of(covered)
        # In pixels from the north-west corner of the mosaic, whole numbers at their centres
        columns = (xs + HALF_WORLD) / tile_pixel(tiles.z) - 0.5 - tiles.x_min * side
        rows = (HALF_WORLD - ys) / tile_pixel(tiles.z) - 0.5 - tiles.y_min * side
        return bilinear(mosaic, *np.meshgrid(rows, columns, indexing="ij"))


class _MissingFileError(Exception):
    """The server does not have a file, as there is no height there."""


@dataclass(frozen=True)
class _OpenFile:
    """A file, the cells to find in it, and its tiles to download."""

    url: str
    cells: npt.NDArray[np.intp]
    window: Window


# A column from the west and a row from the south
type _Place = tuple[int, int]


@dataclass(frozen=True, kw_only=True)
class FilesProvider(Provider, ABC):
    """A service publishing cloud-optimised GeoTIFFs, side by side in a CRS of their own.

    Only the parts needed are read. The cells take the heights found at their centres.
    """

    crs: og_geosciences.GeographicCoordinateSystemInfo
    # The south-west corner of the file of the first column and row, and the width and the height
    # of every file, in units of the CRS
    corner: tuple[float, float]
    size: tuple[float, float]
    # The side of the pixels in units of the CRS, and how many go past that size on each side
    pixel: float
    overlap: float = 0.0
    copies: Copies = Copies.MEANS
    # A file known to exist, for a service whose files are missing where there is no height. When
    # all the ones asked are missing, it tells whether the addresses have changed. None when only
    # files known to exist are asked: one missing is then a failure
    witness: str | None = None

    @abstractmethod
    def _addresses(
        self, places: list[_Place], server: _Server, connection: Connection
    ) -> dict[_Place, str]:
        """The files there are at some places."""

    @override
    def can_answer(self, cells: Cells) -> bool:
        return super().can_answer(cells) and len(self._files_of(cells)) <= MAX_FILES

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        # The same ones for all the parts asked
        sides = _cell_sides(cells, self.covered(cells), self.crs)
        # The copy read in a file: each one is half as large as the one before
        halvings = max(0, math.floor(math.log2(min(sides) / self.pixel) + ROUNDING))
        origin = self._origin(self.corner, self.size, self.copies, halvings)
        heights = partial(self._heights, cells, connection, halvings)
        yield Answer(self.name, origin, _at_once(heights), partial(self._reached, cells))

    def _may_exist(self, _place: _Place) -> bool:
        """Whether our table of its files does not leave out a place."""
        return True

    def _files_of(self, cells: Cells) -> list[_Place]:
        """The places of the files to ask for a surface, all of them when the list is not known."""
        places = self._places(cells, self.covered(cells))
        return [place for place in places if self._may_exist(place)]

    def _reached(self, cells: Cells, block: Block) -> Mask:
        """The cells in the files that may exist."""
        places = self._place_of(_centres(cells, block, self.crs))
        reached = np.zeros(len(places), dtype=np.bool_)
        for place in self._places(cells, block):
            if self._may_exist(place):
                reached |= (places == place).all(axis=1)
        return reached.reshape(block.rows, block.columns)

    def _places(self, cells: Cells, whole: Block) -> list[_Place]:
        """The places of the files around a block of cells."""
        # The cells on the sides are the outermost ones in the other CRS too
        sides = (
            Block(whole.top, whole.left, 1, whole.columns),
            Block(whole.top + whole.rows - 1, whole.left, 1, whole.columns),
            Block(whole.top, whole.left, whole.rows, 1),
            Block(whole.top, whole.left + whole.columns - 1, whole.rows, 1),
        )
        places = self._place_of(np.vstack([_centres(cells, side, self.crs) for side in sides]))
        (first_column, first_row), (last_column, last_row) = (
            places.min(axis=0).tolist(),
            places.max(axis=0).tolist(),
        )
        return [
            (column, row)
            for column in range(first_column, last_column + 1)
            for row in range(first_row, last_row + 1)
        ]

    def _place_of(self, positions: Heights) -> npt.NDArray[np.int64]:
        return np.floor((positions - self.corner) / self.size).astype(np.int64)

    def _bounds_of(self, place: _Place) -> Bounds:
        (x, y), (width, height), (column, row) = self.corner, self.size, place
        left, bottom = x + column * width, y + row * height
        return left, bottom, left + width, bottom + height

    def _check(self, cog: Cog, place: _Place) -> None:
        """Raises NotHeightsError when a file is not the one its address says."""
        left, bottom, right, top = self._bounds_of(place)
        past = self.overlap * self.pixel
        expected = (left - past, bottom - past, right + past, top + past)
        shifts = [abs(found - side) for found, side in zip(cog.bounds, expected, strict=True)]
        if (
            max(shifts) > MAX_SHIFT * self.pixel
            or any(abs(side - self.pixel) > SAME_PIXEL * self.pixel for side in cog.pixel)
            or cog.crs_code not in (None, self.crs.code)
        ):
            raise NotHeightsError

    def _heights(
        self, cells: Cells, connection: Connection, halvings: int, covered: Block
    ) -> Heights:
        """The heights of the cells covered, found at their centres in the files."""
        centres = _centres(cells, covered, self.crs)
        places = self._place_of(centres)
        server = _Server(connection.deadline)

        def read(url: str, start: int, length: int) -> bytes:
            body = server.ask(partial(connection.get_range, url, start, length))
            if body is not None:
                return body
            # Only at its start: a file does not go away while it is read
            raise _MissingFileError if self.witness and not start else NotHeightsError

        def opened(asked: tuple[_Place, str]) -> _OpenFile | None:
            place, url = asked
            held = np.flatnonzero((places == place).all(axis=1))
            if not held.size:
                return None
            try:
                cog = Cog(partial(read, url), self.copies)
            except _MissingFileError:
                missing.append(place)
                return None
            self._check(cog, place)
            (left, bottom), (right, top) = centres[held].min(axis=0), centres[held].max(axis=0)
            return _OpenFile(url, held, cog.window((left, bottom, right, top), halvings))

        heights = np.full(len(centres), np.nan)
        addresses = self._addresses(self._places(cells, covered), server, connection)
        missing: list[_Place] = []
        if addresses:
            asked = connection.all(opened, list(addresses.items()), TILE_WORKERS)
            files = [file for file in asked if file]
            if missing and not files:
                self._check_witness(server, connection)
            self._fill(heights, centres, files, read, connection)
        return heights.reshape(covered.rows, covered.columns)

    def _check_witness(self, server: _Server, connection: Connection) -> None:
        """Raises NotHeightsError when even a file known to exist is missing."""
        if self.witness is not None:
            first_byte = partial(connection.get_range, self.witness, 0, 1)
            if connection.all(server.ask, [first_byte], 1) == [None]:
                raise NotHeightsError

    def _fill(
        self,
        heights: Heights,
        centres: Heights,
        files: list[_OpenFile],
        read: Callable[[str, int, int], bytes],
        connection: Connection,
    ) -> None:
        """Writes the heights found in some files."""
        parts = [(file.url, part) for file in files for part in file.window.parts]
        size = sum(part.length for _, part in parts)
        if len(parts) > MAX_PARTS or size > MAX_PARTS_BYTES:
            raise NotHeightsError

        def body_of(asked: tuple[str, Part]) -> bytes:
            url, part = asked
            return read(url, part.start, part.length)

        bodies = iter(connection.all(body_of, parts, TILE_WORKERS) if parts else [])
        for file in files:
            held = list(itertools.islice(bodies, len(file.window.parts)))
            pixels, (left, bottom, right, top) = file.window.heights(held)
            rows, columns = pixels.shape
            width, height = (right - left) / columns, (top - bottom) / rows
            # The cells less than half a pixel from a side of the file have no pixel beyond it:
            # one more is added all around, on the slope of the two last ones
            wider = np.pad(
                without_missing(pixels, self.missing), 1, mode="reflect", reflect_type="odd"
            )
            bounds = (left - width, bottom - height, right + width, top + height)
            xs, ys = centres[file.cells].T
            heights[file.cells] = sampled(wider, bounds, xs, ys)


@dataclass(frozen=True, kw_only=True)
class NamedFilesProvider(FilesProvider):
    """A service whose files are named by their place."""

    url: Callable[[int, int], str]  # of a column and a row
    # The places of the files that may exist, all of them when there is no witness. None to ask
    # any place
    files: frozenset[tuple[int, int]] | None = None

    @property
    @override
    def address(self) -> str:
        return self.url(0, 0)

    @override
    def _addresses(
        self, places: list[_Place], server: _Server, connection: Connection
    ) -> dict[_Place, str]:
        return {place: self.url(*place) for place in places if self._may_exist(place)}

    @override
    def _may_exist(self, place: _Place) -> bool:
        return self.files is None or place in self.files


@dataclass(frozen=True, kw_only=True)
class ListedFilesProvider(FilesProvider):
    """A service whose files are named by the year of their survey too, found in a STAC list."""

    items: Callable[[Bounds], str]  # the list of some bounds in degrees
    # The names of its items, with the column then the row: the last one in order is the newest
    item: re.Pattern[str]
    url: Callable[[str], str]  # of an item, on the host of the list
    # A file known to exist: an empty list may come from a service that lost its items
    listed_place: _Place

    @property
    @override
    def address(self) -> str:
        return self.url("")

    @override
    def _addresses(
        self, places: list[_Place], server: _Server, connection: Connection
    ) -> dict[_Place, str]:
        names: dict[_Place, str] = {}
        listed = list(self._names(places, server, connection))
        for name in listed:
            found = self.item.fullmatch(name)
            if found is not None:
                place = int(found[1]), int(found[2])
                names[place] = max(name, names.get(place, name))
        if not listed and not list(self._names([self.listed_place], server, connection)):
            raise NotHeightsError
        # The files have other names now
        if listed and not names:
            raise NotHeightsError
        return {place: self.url(names[place]) for place in places if place in names}

    def _names(
        self, places: list[_Place], server: _Server, connection: Connection
    ) -> Iterator[str]:
        """The names of the items around some places."""
        left, bottom, _, _ = self._bounds_of(min(places))
        _, _, right, top = self._bounds_of(max(places))
        corners = convert_xy_corners((left, bottom, right, top), self.crs, WGS84)
        longitudes, latitudes = zip(*corners, strict=True)
        bounds = (min(longitudes), min(latitudes), max(longitudes), max(latitudes))
        url = self.items(bounds)
        address = url.partition("?")[0]
        for _ in range(MAX_PAGES):
            # By the pool, as the list may hang too
            (body,) = connection.all(server.ask, [partial(connection.get, url, MAX_PAGE_BYTES)], 1)
            if body is None:
                raise NotHeightsError
            names, following = decode_stac_items(body)
            yield from names
            if following is None:
                return
            # Only the pages of the same list
            if following.partition("?")[0] != address:
                raise NotHeightsError
            url = following
        raise NotHeightsError
