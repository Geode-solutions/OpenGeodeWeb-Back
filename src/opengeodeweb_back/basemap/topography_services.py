from __future__ import annotations

# Standard library imports
import itertools
import math
import time
import urllib.error
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal, override

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_tiles import HALF_WORLD, TileRange, download_pool
from opengeodeweb_back.basemap.topography_formats import (
    GSI_TILE_PIXELS,
    NotHeightsError,
    decode_gsi_png,
    decode_placed_tiff,
)
from opengeodeweb_back.basemap.topography_grid import (
    MIN_SIDE,
    ROUNDING,
    Block,
    bilinear,
    covered_part,
    sampled,
    without_missing,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy, convert_xy_corners

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.basemap.topography_formats import Bounds, Heights
    from opengeodeweb_back.basemap.topography_grid import Cells
    from opengeodeweb_back.basemap.topography_requests import Request

# As in the registry of the geological maps: "to_check" until the licence was read
type Status = Literal["verified", "to_check"]
# The heights of a body, as a number of rows and columns, the north row first, and their bounds
# when it gives them
type Decoder = Callable[[bytes, int, int], tuple[Heights, Bounds | None]]

# Pixels asked per cell in each direction, then averaged: the servers take the nearest height of
# their own grid, and the rows they repeat would draw steps on the slopes
PIXELS_PER_CELL = 2
# Valid pixels a cell needs, as a part of them
MIN_VALID_PIXELS = 0.5
# A provider asked by blocks: larger areas skip it, and it gets a few requests at once
MAX_BLOCKS = 16
BLOCK_WORKERS = 4
# Around the cells sampled in another grid: the server may leave out the pixels on the sides
GRID_MARGIN_PIXELS = 2
# Parts of a pixel an answer may be away from the bounds asked: measured under 0.0001 for the
# services answering them
MAX_SHIFT = 0.1
# Times the pixels asked. Hesse answers finer ones, the others the very ones asked
MAX_COARSENING = 1.5
# Of one layer. A few at once: more than for blocks, as they are small files
MAX_TILES = 64
TILE_WORKERS = 8
# The server is asked too much
REFUSALS = (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE)


@dataclass(frozen=True)
class Connection:
    """The servers, as they may be asked for one surface."""

    get: Callable[[str], bytes]  # the body of an address
    deadline: float  # of time.monotonic

    def all[Body](self, get: Callable[[str], Body], urls: list[str], workers: int) -> list[Body]:
        """The body of each address, in order."""
        # A pool of its own: when it hangs, it takes no thread from the next providers
        with download_pool(min(len(urls), workers)) as pool:
            return list(pool.map(get, urls, timeout=self.deadline - time.monotonic()))


@dataclass(frozen=True)
class Answer:
    """Heights a provider can give for the cells covered, not asked yet."""

    name: str  # who fails when it does
    ask: Callable[[], Heights]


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
    # {today} is replaced by the date of the request. Where the licence asks for it, it says that
    # the heights are modified: they are resampled
    attribution: str
    height_reference: str
    # Heights meaning that there is none, besides the ones no ground can have
    missing: tuple[float, ...] = ()
    # Metres on the ground, None without a limit: larger areas skip the provider
    largest_extent: float | None = None

    @property
    def is_offered(self) -> bool:
        """Whether it may be listed and contacted: the heights always end up in the project."""
        return self.status == "verified" and self.exportable

    @property
    @abstractmethod
    def host(self) -> str:
        """The server asked for the heights, which may not belong to the provider."""

    @abstractmethod
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        """The heights to choose from, never to mix, the preferred first."""

    def covered(self, cells: Cells) -> Block:
        """The cells it is asked for."""
        return covered_part(self.areas, cells)

    def can_answer(self, cells: Cells) -> bool:
        """Whether it is offered, and covers enough cells but not too many for it."""
        covered = self.covered(cells)
        extent = max(covered.rows, covered.columns) * cells.spacing
        return (
            self.is_offered
            and min(covered.rows, covered.columns) >= MIN_SIDE
            and (self.largest_extent is None or extent <= self.largest_extent)
        )


def _even_parts(length: int, largest: int) -> list[tuple[int, int]]:
    """The start and the end of the fewest parts, without a small one left at the end."""
    count = math.ceil(length / largest)
    return list(itertools.pairwise(length * index // count for index in range(count + 1)))


def _at_bounds(pixels: Heights, placed: Bounds, asked: Bounds, border_ratio: float) -> Heights:
    """The pixels of the bounds asked, from the ones of the bounds of an answer.

    Raises NotHeightsError when these are others, or wider by more than border_ratio.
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
    if min(wider) < -MAX_SHIFT or max(wider) > border_ratio * max(rows, columns):
        raise NotHeightsError
    xs = asked[0] + (np.arange(columns) + 0.5) * width
    ys = asked[3] - (np.arange(rows) + 0.5) * height
    return sampled(pixels, placed, *np.meshgrid(xs, ys))


@dataclass(frozen=True, kw_only=True)
class CellsProvider(Provider):
    """A service answering the Web Mercator cells asked."""

    url: Request
    decode: Decoder
    # Metres on the ground, None to ask the whole area at once
    largest_block: float | None = None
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
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url((0.0, 0.0, 1.0, 1.0), 1, 1)).netloc

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        yield Answer(self.name, partial(self._heights, cells, self.covered(cells), connection))

    @override
    def can_answer(self, cells: Cells) -> bool:
        return (
            super().can_answer(cells)
            and len(self._blocks(cells, self.covered(cells))) <= MAX_BLOCKS
        )

    def _pixels_per_cell(self, cells: Cells) -> int:
        above = self.single_pixel_above
        return 1 if above is not None and cells.spacing > above else PIXELS_PER_CELL

    def _margin(self, side: int) -> int:
        """The cells to ask on each side of blocks of a side."""
        return math.ceil(side * self.border_ratio)

    def _blocks(self, cells: Cells, covered: Block) -> list[Block]:
        """The cells to ask at once, at most largest_block and largest_pixels wide and high."""
        side = max(covered.rows, covered.columns)
        if self.largest_block is not None:
            side = min(side, max(1, math.floor(self.largest_block / cells.spacing)))
        if self.largest_pixels is not None:
            largest = self.largest_pixels // self._pixels_per_cell(cells)
            side = min(side, largest)
            while side + 2 * self._margin(side) > largest:
                side -= 1
        return [
            Block(covered.top + top, covered.left + left, bottom - top, right - left)
            for top, bottom in _even_parts(covered.rows, side)
            for left, right in _even_parts(covered.columns, side)
        ]

    def _block_heights(self, asked: Block, bounds: Bounds, per_cell: int, body: bytes) -> Heights:
        """The heights of the cells asked, each the mean of its pixels."""
        rows, columns = asked.rows, asked.columns
        decoded, placed = self.decode(body, rows * per_cell, columns * per_cell)
        pixels = without_missing(decoded, self.missing)
        if placed is not None:
            pixels = _at_bounds(pixels, placed, bounds, self.border_ratio)
        pixels = pixels.reshape(rows, per_cell, columns, per_cell)
        valid = np.count_nonzero(~np.isnan(pixels), axis=(1, 3))
        heights: Heights = np.nansum(pixels, axis=(1, 3)) / np.maximum(valid, 1)
        heights[valid < MIN_VALID_PIXELS * per_cell**2] = np.nan
        return heights

    def _heights(self, cells: Cells, covered: Block, connection: Connection) -> Heights:
        """The heights of the cells covered, asked by blocks."""
        blocks = self._blocks(cells, covered)
        per_cell = self._pixels_per_cell(cells)
        margin = self._margin(max(max(block.rows, block.columns) for block in blocks))
        # Around the area, but not outside the boxes either
        limits = covered_part(self.areas, cells, margin)
        asked = [block.widened(margin).within(limits) for block in blocks]
        urls = [
            self.url(cells.bounds_of(wide), wide.columns * per_cell, wide.rows * per_cell)
            for wide in asked
        ]
        heights = np.full((covered.rows, covered.columns), np.nan)
        answers = connection.all(connection.get, urls, BLOCK_WORKERS)
        for block, wide, body in zip(blocks, asked, answers, strict=True):
            pixels = self._block_heights(wide, cells.bounds_of(wide), per_cell, body)
            heights[block.inside(covered)] = pixels[block.inside(wide)]
        return heights


def _check_grid(heights: Heights, placed: Bounds, asked: Bounds, sizes: list[float]) -> None:
    """Raises NotHeightsError when an answer does not hold the bounds and the pixels asked."""
    rows, columns = heights.shape
    for axis, count in enumerate((columns, rows)):
        pixel = (placed[axis + 2] - placed[axis]) / count
        # Hesse only answers its pixels wholly inside: up to one is missing on each side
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
    # Metres on the ground between its heights: smaller pixels would repeat them
    data_spacing: float
    # Asked in each direction
    pixels_per_cell: int = 2
    # The side of its sheets, from the origin of its CRS and in its units, for a server leaving
    # empty the pixels across two of them: no pixel is. None when it does not
    sheet_side: float | None = None
    # The bounds of its heights in its CRS, for a server refusing any area going past them
    extent: Bounds | None = None

    @property
    @override
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url((0.0, 0.0, 1.0, 1.0), 1, 1)).netloc

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        yield Answer(self.name, partial(self._heights, cells, self.covered(cells), connection))

    def _pixel_sizes(self, cells: Cells, covered: Block) -> list[float]:
        """The width and the height of the pixels to ask, in the CRS of the provider."""
        south_west, south_east, north_west, _ = convert_xy_corners(
            cells.bounds_of(covered), WEB_MERCATOR, self.crs
        )
        pixels_per_cell = min(self.pixels_per_cell, cells.spacing / self.data_spacing)
        sizes = []
        for axis in range(2):
            # The side of a cell, turned in that CRS
            side = math.hypot(
                (south_east[axis] - south_west[axis]) / covered.columns,
                (north_west[axis] - south_west[axis]) / covered.rows,
            )
            size = side / pixels_per_cell
            if self.sheet_side is not None:
                size = self.sheet_side / math.ceil(self.sheet_side / size)
            sizes.append(size)
        return sizes

    def _heights(self, cells: Cells, covered: Block, connection: Connection) -> Heights:
        """The heights of the cells covered, found at their centres in the grid of the provider."""
        xs, ys = (axis.ravel() for axis in np.meshgrid(*cells.centres_of(covered)))
        centres = convert_xy(np.column_stack((xs, ys)), WEB_MERCATOR, self.crs)
        pixel = self._pixel_sizes(cells, covered)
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
        (body,) = connection.all(connection.get, [self.url(asked, columns, rows)], 1)
        # The server may have moved the bounds to its own grid
        decoded, placed = decode_placed_tiff(body)
        _check_grid(decoded, placed, asked, pixel)
        pixels = without_missing(decoded, self.missing)
        heights = sampled(pixels, placed, centres[:, 0], centres[:, 1])
        return heights.reshape(covered.rows, covered.columns)


@dataclass(frozen=True)
class TileLayer:
    """Heights of one origin, as tiles of the Web Mercator grid of the maps."""

    name: str
    largest_zoom: int


def _tile_pixel(zoom: int) -> float:
    return 2 * HALF_WORLD / (GSI_TILE_PIXELS << zoom)


def _tiles_of(cells: Cells, covered: Block, zoom: int) -> TileRange:
    """The tiles with the pixels around the centres of the cells."""
    xs, ys = cells.centres_of(covered)
    pixel, last = _tile_pixel(zoom), (1 << zoom) - 1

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
    """A server asked for the tiles of one surface, and for no more once it refuses."""

    def __init__(self, get: Callable[[str], bytes]) -> None:
        self._get = get
        self.refusal: urllib.error.HTTPError | None = None

    def heights(self, url: str) -> Heights | None:
        """The heights of a tile, None when the server does not have it."""
        if self.refusal is not None:
            raise self.refusal
        try:
            return decode_gsi_png(self._get(url))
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
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url(self.layers[0].name, 0, 0, 0)).netloc

    @override
    def answers(self, cells: Cells, connection: Connection) -> Iterator[Answer]:
        covered = self.covered(cells)
        server = _Server(connection.get)
        for asked in self._layer_tiles(cells, covered):
            # Seen after each layer, before the next one
            if server.refusal is not None:
                return
            ask = partial(self._layer_heights, server, asked, cells.centres_of(covered), connection)
            yield Answer(f"{self.name} ({asked[0]})", ask)

    def _layer_tiles(self, cells: Cells, covered: Block) -> list[tuple[str, TileRange]]:
        """The layers to ask, in order, each with its tiles."""
        # The coarsest zoom not coarser than the cells
        wanted = max(0, math.ceil(math.log2(_tile_pixel(0) / cells.size) - ROUNDING))
        # Only the layers whose finest heights are useful: the last one has enough detail otherwise
        useful = [layer for layer in self.layers if layer.largest_zoom <= wanted]
        asked = []
        for layer in useful or self.layers[-1:]:
            zooms = range(min(wanted, layer.largest_zoom), -1, -1)
            ranges = (_tiles_of(cells, covered, zoom) for zoom in zooms)
            # Up to twice as coarse as wanted, when the area is over too many tiles
            tiles = next(tiles for tiles in ranges if len(tiles.tiles()) <= MAX_TILES)
            asked.append((layer.name, tiles))
        return asked

    def _layer_heights(
        self,
        server: _Server,
        asked: tuple[str, TileRange],
        centres: tuple[Heights, Heights],
        connection: Connection,
    ) -> Heights:
        """The heights of a layer at some columns and rows of cells."""
        layer, tiles = asked
        side = GSI_TILE_PIXELS
        # NaN in the missing tiles
        mosaic = np.full(
            ((tiles.y_max - tiles.y_min + 1) * side, (tiles.x_max - tiles.x_min + 1) * side), np.nan
        )
        places = tiles.tiles()
        urls = [self.url(layer, tiles.z, x, y) for x, y in places]
        for (x, y), heights in zip(
            places, connection.all(server.heights, urls, TILE_WORKERS), strict=True
        ):
            if heights is not None:
                top, left = (y - tiles.y_min) * side, (x - tiles.x_min) * side
                mosaic[top : top + side, left : left + side] = heights
        xs, ys = centres
        # In pixels from the north-west corner of the mosaic, whole numbers at their centres
        columns = (xs + HALF_WORLD) / _tile_pixel(tiles.z) - 0.5 - tiles.x_min * side
        rows = (HALF_WORLD - ys) / _tile_pixel(tiles.z) - 0.5 - tiles.y_min * side
        return bilinear(mosaic, *np.meshgrid(rows, columns, indexing="ij"))
