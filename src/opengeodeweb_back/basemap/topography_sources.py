from __future__ import annotations

# Standard library imports
import contextlib
import functools
import itertools
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, override

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import (
    DOWNLOAD_ERRORS,
    EARTH_RADIUS,
    FETCH_DEADLINE_SECONDS,
    FETCH_TIMEOUT_SECONDS,
    HALF_WORLD,
    SSL_CONTEXT,
    TileRange,
    download_pool,
)
from opengeodeweb_back.basemap.topography_formats import (
    GSI_TILE_PIXELS,
    NotHeightsError,
    decode_gsi_png,
    decode_placed_tiff,
)
from opengeodeweb_back.basemap.topography_providers import (
    NATIONAL_PROVIDERS,
    CellsProvider,
    GridProvider,
    TileProvider,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy, convert_xy_corners

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator
    from http.client import HTTPMessage
    from typing import IO

    from opengeodeweb_back.basemap.topography_formats import Heights
    from opengeodeweb_back.basemap.topography_providers import AnyProvider, Bounds, Provider

logger = logging.getLogger(__name__)

# Lower than the shore of the Dead Sea (-430 m), or higher than any ground: the servers write such
# values where they have no height
LOWEST_GROUND = -500.0
HIGHEST_HEIGHT = 1e30
# Cells on each side of a grid, and of the part of it a provider covers
MIN_SIDE = 2
# Part of a cell
ROUNDING = 1e-6

# Pixels asked per cell in each direction, then averaged: the servers take the nearest height of
# their own grid, and the rows they repeat would draw steps on the slopes
PIXELS_PER_CELL = 2
# Valid pixels a cell needs, and missing cells a complete answer may have inside the area, both as
# a part of them: small holes come from buildings, ponds and the joins of map sheets
MIN_VALID_PIXELS = 0.5
MAX_MISSING_CELLS = 0.01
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


class TopographyFailedError(Exception):
    """No server answered: the area may have heights."""


class NoTopographyError(Exception):
    """The servers answered, but have no height in the area."""


@dataclass(frozen=True)
class HeightGrid:
    """Heights at the centres of square Web Mercator cells."""

    bounds_3857: Bounds  # x_min, y_min, x_max, y_max
    heights: Heights  # (rows, columns), the north row first, NaN where missing
    source: str
    name: str
    attribution: str
    height_reference: str
    licence: str  # its name, then its address
    spacing: float  # ground metres between points, at the centre latitude

    @property
    def missing(self) -> float:
        """The share of the cells without height, from 0 to 1."""
        return float(np.isnan(self.heights).mean())


@dataclass(frozen=True)
class _Block:
    """Some neighbouring cells, from the first row and column they take."""

    top: int
    left: int
    rows: int
    columns: int

    def widened(self, border: int) -> _Block:
        return _Block(
            self.top - border,
            self.left - border,
            self.rows + 2 * border,
            self.columns + 2 * border,
        )

    def within(self, limits: _Block) -> _Block:
        top, left = max(self.top, limits.top), max(self.left, limits.left)
        bottom = min(self.top + self.rows, limits.top + limits.rows)
        right = min(self.left + self.columns, limits.left + limits.columns)
        return _Block(top, left, bottom - top, right - left)

    def inside(self, outer: _Block) -> tuple[slice, slice]:
        """Its rows and columns in an array of the cells of outer."""
        top, left = self.top - outer.top, self.left - outer.left
        return slice(top, top + self.rows), slice(left, left + self.columns)

    @property
    def is_empty(self) -> bool:
        return min(self.rows, self.columns) <= 0


@dataclass(frozen=True)
class _Cells:
    """The square Web Mercator cells covering an area."""

    bounds_3857: Bounds
    rows: int
    columns: int

    @property
    def size(self) -> float:
        return (self.bounds_3857[2] - self.bounds_3857[0]) / self.columns

    @property
    def spacing(self) -> float:
        # Web Mercator stretches the ground by 1 / cos(latitude) = cosh(y / R)
        centre_y = (self.bounds_3857[1] + self.bounds_3857[3]) / 2
        return self.size / math.cosh(centre_y / EARTH_RADIUS)

    @property
    def whole(self) -> _Block:
        return _Block(0, 0, self.rows, self.columns)

    def bounds_of(self, block: _Block) -> Bounds:
        x_min, _, _, y_max = self.bounds_3857
        left, top = x_min + block.left * self.size, y_max - block.top * self.size
        return (left, top - block.rows * self.size, left + block.columns * self.size, top)

    def centres_of(self, block: _Block) -> tuple[Heights, Heights]:
        """One x per column and one y per row, the north row first."""
        x_min, _, _, y_max = self.bounds_3857
        return (
            x_min + (block.left + np.arange(block.columns) + 0.5) * self.size,
            y_max - (block.top + np.arange(block.rows) + 0.5) * self.size,
        )


def _mercator_x(longitude: float) -> float:
    return EARTH_RADIUS * math.radians(longitude)


def _mercator_y(latitude: float) -> float:
    return EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))


def _cells(bounds_3857: Bounds, max_side: int) -> _Cells:
    x_min, y_min, x_max, y_max = bounds_3857
    width, height = x_max - x_min, y_max - y_min
    longest = max(width, height)
    columns = max(MIN_SIDE, round(width / longest * max_side))
    rows = max(MIN_SIDE, round(height / longest * max_side))
    # The larger of both: the whole cells never cover less than the area
    size = max(width / columns, height / rows)
    x, y = (x_min + x_max) / 2, (y_min + y_max) / 2
    half_width, half_height = columns * size / 2, rows * size / 2
    return _Cells((x - half_width, y - half_height, x + half_width, y + half_height), rows, columns)


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect to another host: the area must only reach the intended servers."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        # The scheme too: a request must not go on without encryption
        if urllib.parse.urlsplit(newurl)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            return None  # raised as an HTTPError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# Like urlopen, with the certificates and the name of the application on every request
_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=SSL_CONTEXT), _SameHostRedirects
)
_OPENER.addheaders = [("User-Agent", USER_AGENT)]


def download(url: str) -> bytes:
    with _OPENER.open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        content: bytes = response.read()
    return content


def _without_missing(heights: Heights, missing: tuple[float, ...]) -> Heights:
    values = heights.copy()
    values[
        ~np.isfinite(values)
        | (values < LOWEST_GROUND)
        | (values > HIGHEST_HEIGHT)
        | np.isin(values, missing)
    ] = np.nan
    return values


def _pixels_per_cell(provider: CellsProvider, cells: _Cells) -> int:
    above = provider.single_pixel_above
    return 1 if above is not None and cells.spacing > above else PIXELS_PER_CELL


def _even_parts(length: int, largest: int) -> list[tuple[int, int]]:
    """The start and the end of the fewest parts, without a small one left at the end."""
    count = math.ceil(length / largest)
    return list(itertools.pairwise(length * index // count for index in range(count + 1)))


def _boxes(provider: Provider, cells: _Cells) -> list[_Block]:
    """The cells wholly in each box of the provider, the ones outside the area included."""
    x_min, _, _, y_max = cells.bounds_3857
    boxes = []
    for west, south, east, north in provider.areas:
        # A cell on the side of the box may be just outside by rounding
        left = math.ceil((_mercator_x(west) - x_min) / cells.size - ROUNDING)
        right = math.floor((_mercator_x(east) - x_min) / cells.size + ROUNDING)
        top = math.ceil((y_max - _mercator_y(north)) / cells.size - ROUNDING)
        bottom = math.floor((y_max - _mercator_y(south)) / cells.size + ROUNDING)
        boxes.append(_Block(top, left, bottom - top, right - left))
    return boxes


def _covered(provider: Provider, cells: _Cells, margin: int = 0) -> _Block:
    """The rectangle around the cells in the boxes the area touches, maybe empty.

    With a margin, also around the cells these boxes have that far from the area.
    """
    wanted = cells.whole.widened(margin)
    parts = [
        box.within(wanted)
        for box in _boxes(provider, cells)
        if not box.within(cells.whole).is_empty
    ]
    if not parts:
        return _Block(0, 0, 0, 0)
    top, left = min(part.top for part in parts), min(part.left for part in parts)
    bottom = max(part.top + part.rows for part in parts)
    right = max(part.left + part.columns for part in parts)
    return _Block(top, left, bottom - top, right - left)


def _margin(provider: CellsProvider, side: int) -> int:
    """The cells to ask on each side of blocks of a side."""
    return math.ceil(side * provider.border_ratio)


def _blocks(provider: CellsProvider, cells: _Cells, covered: _Block) -> list[_Block]:
    """The cells to ask at once, at most largest_block and largest_pixels wide and high."""
    side = max(covered.rows, covered.columns)
    if provider.largest_block is not None:
        side = min(side, max(1, math.floor(provider.largest_block / cells.spacing)))
    if provider.largest_pixels is not None:
        largest = provider.largest_pixels // _pixels_per_cell(provider, cells)
        side = min(side, largest)
        while side + 2 * _margin(provider, side) > largest:
            side -= 1
    return [
        _Block(covered.top + top, covered.left + left, bottom - top, right - left)
        for top, bottom in _even_parts(covered.rows, side)
        for left, right in _even_parts(covered.columns, side)
    ]


def _can_answer(provider: AnyProvider, cells: _Cells) -> bool:
    """Whether the provider is offered, and covers enough cells but not too many for it."""
    covered = _covered(provider, cells)
    extent = max(covered.rows, covered.columns) * cells.spacing
    return (
        provider.is_offered
        and min(covered.rows, covered.columns) >= MIN_SIDE
        and (provider.largest_extent is None or extent <= provider.largest_extent)
        and (
            not isinstance(provider, CellsProvider)
            or len(_blocks(provider, cells, covered)) <= MAX_BLOCKS
        )
    )


def _providers_of(cells: _Cells) -> list[AnyProvider]:
    return [provider for provider in NATIONAL_PROVIDERS if _can_answer(provider, cells)]


def possible_providers(bounds_3857: Bounds, max_side: int) -> list[AnyProvider]:
    """The providers fetch_heights may contact for the same grid, the preferred first."""
    return _providers_of(_cells(bounds_3857, max_side))


def host(provider: AnyProvider) -> str:
    """The server asked for the heights, which may not belong to the provider."""
    if isinstance(provider, TileProvider):
        url = provider.url(provider.layers[0].name, 0, 0, 0)
    else:
        url = provider.url((0.0, 0.0, 1.0, 1.0), 1, 1)
    return urllib.parse.urlsplit(url).netloc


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
    return _sampled(pixels, placed, *np.meshgrid(xs, ys))


def _block_heights(
    provider: CellsProvider, asked: _Block, bounds: Bounds, per_cell: int, body: bytes
) -> Heights:
    """The heights of the cells asked, each the mean of its pixels."""
    rows, columns = asked.rows, asked.columns
    decoded, placed = provider.decode(body, rows * per_cell, columns * per_cell)
    pixels = _without_missing(decoded, provider.missing)
    if placed is not None:
        pixels = _at_bounds(pixels, placed, bounds, provider.border_ratio)
    pixels = pixels.reshape(rows, per_cell, columns, per_cell)
    valid = np.count_nonzero(~np.isnan(pixels), axis=(1, 3))
    heights: Heights = np.nansum(pixels, axis=(1, 3)) / np.maximum(valid, 1)
    heights[valid < MIN_VALID_PIXELS * per_cell**2] = np.nan
    return heights


def _is_complete(heights: Heights) -> bool:
    """Whether few cells are missing, none on the edge where a border or a coast may be."""
    missing = np.isnan(heights)
    edges = (missing[0], missing[-1], missing[:, 0], missing[:, -1])
    return not any(edge.any() for edge in edges) and bool(missing.mean() <= MAX_MISSING_CELLS)


@contextlib.contextmanager
def _failure_of(name: str) -> Iterator[None]:
    """Raises TopographyFailedError, naming who failed, for any failed download."""
    try:
        yield
    except urllib.error.HTTPError as error:
        error.close()
        msg = f"{name} failed (HTTP {error.code})"
        raise TopographyFailedError(msg) from error
    except NotHeightsError as error:
        msg = f"{name} failed (not a height grid)"
        raise TopographyFailedError(msg) from error
    except DOWNLOAD_ERRORS as error:  # TimeoutError included, past the deadline too
        msg = f"{name} failed ({type(error).__name__})"
        raise TopographyFailedError(msg) from error


def _downloads[Body](
    get: Callable[[str], Body], urls: list[str], workers: int, deadline: float
) -> list[Body]:
    """The body of each address, in order."""
    # A pool of its own: when it hangs, it takes no thread from the next providers
    with download_pool(min(len(urls), workers)) as pool:
        return list(pool.map(get, urls, timeout=deadline - time.monotonic()))


def _cells_heights(
    provider: CellsProvider, cells: _Cells, covered: _Block, deadline: float
) -> Heights:
    """The heights of the cells covered, asked by blocks."""
    blocks = _blocks(provider, cells, covered)
    per_cell = _pixels_per_cell(provider, cells)
    margin = _margin(provider, max(max(block.rows, block.columns) for block in blocks))
    # Around the area, but not outside the boxes either
    limits = _covered(provider, cells, margin)
    asked = [block.widened(margin).within(limits) for block in blocks]
    urls = [
        provider.url(cells.bounds_of(wide), wide.columns * per_cell, wide.rows * per_cell)
        for wide in asked
    ]
    heights = np.full((covered.rows, covered.columns), np.nan)
    answers = _downloads(download, urls, BLOCK_WORKERS, deadline)
    for block, wide, body in zip(blocks, asked, answers, strict=True):
        pixels = _block_heights(provider, wide, cells.bounds_of(wide), per_cell, body)
        heights[block.inside(covered)] = pixels[block.inside(wide)]
    return heights


def _bilinear(pixels: Heights, rows: Heights, columns: Heights) -> Heights:
    """Pixels at fractional rows and columns, NaN outside and when any pixel used is."""
    last_row, last_column = pixels.shape[0] - 1, pixels.shape[1] - 1
    inside = (rows >= 0) & (rows <= last_row) & (columns >= 0) & (columns <= last_column)
    rows, columns = np.clip(rows, 0, last_row), np.clip(columns, 0, last_column)
    # On a pixel centre both neighbours are that pixel: the next one is not touched
    top, bottom = np.floor(rows).astype(int), np.ceil(rows).astype(int)
    left, right = np.floor(columns).astype(int), np.ceil(columns).astype(int)
    down, across = rows - top, columns - left
    upper = pixels[top, left] * (1 - across) + pixels[top, right] * across
    lower = pixels[bottom, left] * (1 - across) + pixels[bottom, right] * across
    resampled: Heights = np.where(inside, upper * (1 - down) + lower * down, np.nan)
    return resampled


def _sampled(pixels: Heights, bounds: Bounds, xs: Heights, ys: Heights) -> Heights:
    """Pixels between some bounds, at positions in the same CRS, as _bilinear."""
    left, bottom, right, top = bounds
    rows, columns = pixels.shape
    return _bilinear(
        pixels,
        (top - ys) / (top - bottom) * rows - 0.5,
        (xs - left) / (right - left) * columns - 0.5,
    )


def _check_grid(heights: Heights, placed: Bounds, asked: Bounds, sizes: list[float]) -> None:
    """Raises NotHeightsError when an answer does not hold the bounds and the pixels asked."""
    rows, columns = heights.shape
    for axis, count in enumerate((columns, rows)):
        pixel = (placed[axis + 2] - placed[axis]) / count
        # Hesse only answers its pixels wholly inside: up to one is missing on each side
        before, after = placed[axis] - asked[axis], asked[axis + 2] - placed[axis + 2]
        if pixel > MAX_COARSENING * sizes[axis] or max(before, after) > (1 + ROUNDING) * pixel:
            raise NotHeightsError


def _pixel_sizes(provider: GridProvider, cells: _Cells, covered: _Block) -> list[float]:
    """The width and the height of the pixels to ask, in the CRS of the provider."""
    south_west, south_east, north_west, _ = convert_xy_corners(
        cells.bounds_of(covered), WEB_MERCATOR, provider.crs
    )
    pixels_per_cell = min(provider.pixels_per_cell, cells.spacing / provider.data_spacing)
    sizes = []
    for axis in range(2):
        # The side of a cell, turned in that CRS
        side = math.hypot(
            (south_east[axis] - south_west[axis]) / covered.columns,
            (north_west[axis] - south_west[axis]) / covered.rows,
        )
        size = side / pixels_per_cell
        if provider.sheet_side is not None:
            size = provider.sheet_side / math.ceil(provider.sheet_side / size)
        sizes.append(size)
    return sizes


def _grid_heights(
    provider: GridProvider, cells: _Cells, covered: _Block, deadline: float
) -> Heights:
    """The heights of the cells covered, found at their centres in the grid of the provider."""
    xs, ys = (axis.ravel() for axis in np.meshgrid(*cells.centres_of(covered)))
    centres = convert_xy(np.column_stack((xs, ys)), WEB_MERCATOR, provider.crs)
    pixel = _pixel_sizes(provider, cells, covered)
    sizes = np.array(pixel)
    # Whole pixels from the origin of the CRS, as the sheets of the provider
    first = np.floor(centres.min(axis=0) / sizes) - GRID_MARGIN_PIXELS
    last = np.ceil(centres.max(axis=0) / sizes) + GRID_MARGIN_PIXELS
    if provider.extent is not None:
        first = np.maximum(first, np.ceil(np.array(provider.extent[:2]) / sizes))
        last = np.minimum(last, np.floor(np.array(provider.extent[2:]) / sizes))
        if np.any(last <= first):
            return np.full((covered.rows, covered.columns), np.nan)
    (x_min, y_min), (x_max, y_max) = (first * sizes).tolist(), (last * sizes).tolist()
    columns, rows = (last - first).astype(int).tolist()
    asked = (x_min, y_min, x_max, y_max)
    (body,) = _downloads(download, [provider.url(asked, columns, rows)], 1, deadline)
    # The server may have moved the bounds to its own grid
    decoded, placed = decode_placed_tiff(body)
    _check_grid(decoded, placed, asked, pixel)
    pixels = _without_missing(decoded, provider.missing)
    sampled = _sampled(pixels, placed, centres[:, 0], centres[:, 1])
    return sampled.reshape(covered.rows, covered.columns)


def _tile_pixel(zoom: int) -> float:
    return 2 * HALF_WORLD / (GSI_TILE_PIXELS << zoom)


def _tiles_of(cells: _Cells, covered: _Block, zoom: int) -> TileRange:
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


def _layer_tiles(
    provider: TileProvider, cells: _Cells, covered: _Block
) -> list[tuple[str, TileRange]]:
    """The layers to ask, in order, each with its tiles."""
    # The coarsest zoom not coarser than the cells
    wanted = max(0, math.ceil(math.log2(_tile_pixel(0) / cells.size) - ROUNDING))
    # Only the layers whose finest heights are useful: the last one has enough detail otherwise
    useful = [layer for layer in provider.layers if layer.largest_zoom <= wanted]
    asked = []
    for layer in useful or provider.layers[-1:]:
        zooms = range(min(wanted, layer.largest_zoom), -1, -1)
        ranges = (_tiles_of(cells, covered, zoom) for zoom in zooms)
        # Up to twice as coarse as wanted, when the area is over too many tiles
        tiles = next(tiles for tiles in ranges if len(tiles.tiles()) <= MAX_TILES)
        asked.append((layer.name, tiles))
    return asked


class _TileServer:
    """A server asked for the tiles of one surface, and for no more once it refuses."""

    def __init__(self) -> None:
        self.refusal: urllib.error.HTTPError | None = None

    def heights(self, url: str) -> Heights | None:
        """The heights of a tile, None when the server does not have it."""
        if self.refusal is not None:
            raise self.refusal
        try:
            return decode_gsi_png(download(url))
        except urllib.error.HTTPError as error:
            if error.code in REFUSALS:
                self.refusal = error
            if error.code != HTTPStatus.NOT_FOUND:
                raise
            error.close()
            return None


def _layer_heights(
    provider: TileProvider,
    server: _TileServer,
    asked: tuple[str, TileRange],
    centres: tuple[Heights, Heights],
    deadline: float,
) -> Heights:
    """The heights of a layer at some columns and rows of cells."""
    layer, tiles = asked
    side = GSI_TILE_PIXELS
    # NaN in the missing tiles
    mosaic = np.full(
        ((tiles.y_max - tiles.y_min + 1) * side, (tiles.x_max - tiles.x_min + 1) * side), np.nan
    )
    places = tiles.tiles()
    urls = [provider.url(layer, tiles.z, x, y) for x, y in places]
    with _failure_of(f"{provider.name} ({layer})"):
        for (x, y), heights in zip(
            places, _downloads(server.heights, urls, TILE_WORKERS, deadline), strict=True
        ):
            if heights is not None:
                top, left = (y - tiles.y_min) * side, (x - tiles.x_min) * side
                mosaic[top : top + side, left : left + side] = heights
    xs, ys = centres
    # In pixels from the north-west corner of the mosaic, whole numbers at their centres
    columns = (xs + HALF_WORLD) / _tile_pixel(tiles.z) - 0.5 - tiles.x_min * side
    rows = (HALF_WORLD - ys) / _tile_pixel(tiles.z) - 0.5 - tiles.y_min * side
    return _bilinear(mosaic, *np.meshgrid(rows, columns, indexing="ij"))


def _best_answer[Source](
    answers: Iterable[tuple[Source, Callable[[], Heights]]], deadline: float
) -> tuple[Source, Heights] | None:
    """The first complete answer, else the one with the most heights, never a mix.

    None when all answered without any height. Raises TopographyFailedError when none has any and
    one failed.
    """
    failure: TopographyFailedError | None = None
    best: tuple[Source, Heights] | None = None
    most = 0
    for source, ask in answers:
        if time.monotonic() >= deadline:
            failure = failure or TopographyFailedError("The services are too slow")
            break
        try:
            heights = ask()
        except TopographyFailedError as error:
            logger.warning("%s", error)
            failure = error
            continue
        if _is_complete(heights):
            return source, heights
        found = int(np.count_nonzero(~np.isnan(heights)))
        if found > most:
            best, most = (source, heights), found
    if best is None and failure is not None:
        raise failure
    return best


def _tiles_heights(
    provider: TileProvider, cells: _Cells, covered: _Block, deadline: float
) -> Heights:
    """The heights of the cells covered, from a single layer."""
    centres = cells.centres_of(covered)
    server = _TileServer()
    ask = functools.partial(_layer_heights, provider, server, centres=centres, deadline=deadline)
    best = _best_answer(
        (
            (asked[0], functools.partial(ask, asked))
            for asked in _layer_tiles(provider, cells, covered)
            # Seen after each layer, before the next one
            if server.refusal is None
        ),
        deadline,
    )
    return np.full((covered.rows, covered.columns), np.nan) if best is None else best[1]


def _provider_heights(provider: AnyProvider, cells: _Cells, deadline: float) -> Heights:
    """The heights of a provider, NaN where it has none and outside its boxes.

    Raises TopographyFailedError when it fails, even for one block.
    """
    covered = _covered(provider, cells)
    with _failure_of(provider.name):
        if isinstance(provider, CellsProvider):
            found = _cells_heights(provider, cells, covered, deadline)
        elif isinstance(provider, GridProvider):
            found = _grid_heights(provider, cells, covered, deadline)
        else:
            found = _tiles_heights(provider, cells, covered, deadline)
    heights = np.full((cells.rows, cells.columns), np.nan)
    heights[covered.inside(cells.whole)] = found
    return heights


def fetch_heights(bounds_3857: Bounds, max_side: int, sources: Collection[str]) -> HeightGrid:
    """The ground heights of an area, max_side cells on its longest side.

    The area needs a width and a height. Only the offered providers named in sources are
    contacted.
    From the first provider having them, except in small holes, else from the one having the
    most, NaN where it has none. Sources are never mixed.
    Raises TopographyFailedError when a provider failed and no other has heights, and
    NoTopographyError when none has any.
    """
    cells = _cells(bounds_3857, max_side)
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    best = _best_answer(
        (
            (provider, functools.partial(_provider_heights, provider, cells, deadline))
            for provider in _providers_of(cells)
            if provider.source in sources
        ),
        deadline,
    )
    if best is None:
        msg = "No height in this area from the chosen sources"
        raise NoTopographyError(msg)
    provider, heights = best
    return HeightGrid(
        bounds_3857=cells.bounds_3857,
        heights=heights,
        source=provider.source,
        name=provider.name,
        attribution=provider.attribution.format(today=datetime.now(UTC)),
        height_reference=provider.height_reference,
        licence=provider.licence,
        spacing=cells.spacing,
    )
