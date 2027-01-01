from __future__ import annotations

# Standard library imports
import itertools
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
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
    SSL_CONTEXT,
    download_pool,
)
from opengeodeweb_back.basemap.topography_formats import NotHeightsError
from opengeodeweb_back.basemap.topography_providers import NATIONAL_PROVIDERS
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, WGS84, convert_xy_corners

if TYPE_CHECKING:
    from collections.abc import Collection
    from http.client import HTTPMessage
    from typing import IO

    from opengeodeweb_back.basemap.topography_formats import Heights
    from opengeodeweb_back.basemap.topography_providers import Bounds, Provider

logger = logging.getLogger(__name__)

# Lower than the shore of the Dead Sea (-430 m), or higher than any ground: the servers write such
# values where they have no height
LOWEST_GROUND = -500.0
HIGHEST_HEIGHT = 1e30
MIN_SIDE = 2
# The finest grid that can be asked, in cells on the longest side
FINEST_SIDE = 1024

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
    spacing: float  # ground metres between points, at the centre latitude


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

    def bounds_of(self, block: _Block) -> Bounds:
        x_min, _, _, y_max = self.bounds_3857
        left, top = x_min + block.left * self.size, y_max - block.top * self.size
        return (left, top - block.rows * self.size, left + block.columns * self.size, top)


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


def _pixels_per_cell(provider: Provider, cells: _Cells) -> int:
    above = provider.single_pixel_above
    return 1 if above is not None and cells.spacing > above else PIXELS_PER_CELL


def _even_parts(length: int, largest: int) -> list[tuple[int, int]]:
    """The start and the end of the fewest parts, without a small one left at the end."""
    count = math.ceil(length / largest)
    return list(itertools.pairwise(length * index // count for index in range(count + 1)))


def _blocks(provider: Provider, cells: _Cells) -> list[_Block]:
    """The cells to ask at once, at most largest_block and largest_pixels wide and high."""
    side = max(cells.rows, cells.columns)
    if provider.largest_block is not None:
        side = min(side, max(1, math.floor(provider.largest_block / cells.spacing)))
    if provider.largest_pixels is not None:
        side = min(side, provider.largest_pixels // _pixels_per_cell(provider, cells))
    return [
        _Block(top, left, bottom - top, right - left)
        for top, bottom in _even_parts(cells.rows, side)
        for left, right in _even_parts(cells.columns, side)
    ]


def _can_answer(provider: Provider, corners: list[tuple[float, float]], cells: _Cells) -> bool:
    """Whether the provider is offered, and has an area holding the cells, not too large for it."""
    extent = max(cells.rows, cells.columns) * cells.spacing
    return (
        provider.is_offered
        and any(
            all(west <= lon <= east and south <= lat <= north for lon, lat in corners)
            for west, south, east, north in provider.areas
        )
        and (provider.largest_extent is None or extent <= provider.largest_extent)
        and len(_blocks(provider, cells)) <= MAX_BLOCKS
    )


def _providers_of(cells: _Cells) -> list[Provider]:
    corners = convert_xy_corners(cells.bounds_3857, WEB_MERCATOR, WGS84)
    return [provider for provider in NATIONAL_PROVIDERS if _can_answer(provider, corners, cells)]


def possible_providers(bounds_3857: Bounds) -> list[Provider]:
    """The providers fetch_heights may contact for an area, the preferred first."""
    # The finest grid is cut in the fewest blocks by largest_block, and in few by largest_pixels
    return _providers_of(_cells(bounds_3857, FINEST_SIDE))


def host(provider: Provider) -> str:
    """The server asked for the heights, which may not belong to the provider."""
    return urllib.parse.urlsplit(provider.url((0.0, 0.0, 1.0, 1.0), 1, 1)).netloc


def _block_heights(provider: Provider, asked: _Block, per_cell: int, body: bytes) -> Heights:
    """The heights of the cells asked, each the mean of its pixels."""
    rows, columns = asked.rows, asked.columns
    decoded = provider.decode(body, rows * per_cell, columns * per_cell)
    pixels = _without_missing(decoded, provider.missing).reshape(rows, per_cell, columns, per_cell)
    valid = np.count_nonzero(~np.isnan(pixels), axis=(1, 3))
    heights: Heights = np.nansum(pixels, axis=(1, 3)) / np.maximum(valid, 1)
    heights[valid < MIN_VALID_PIXELS * per_cell**2] = np.nan
    return heights


def _is_complete(heights: Heights) -> bool:
    """Whether few cells are missing, none on the edge where a border or a coast may be."""
    missing = np.isnan(heights)
    edges = (missing[0], missing[-1], missing[:, 0], missing[:, -1])
    return not any(edge.any() for edge in edges) and bool(missing.mean() <= MAX_MISSING_CELLS)


def _provider_heights(provider: Provider, cells: _Cells, deadline: float) -> Heights:
    """The heights of a provider, NaN where it has none.

    Raises TopographyFailedError when it fails, even for one block.
    """
    blocks = _blocks(provider, cells)
    per_cell = _pixels_per_cell(provider, cells)
    largest = max(max(block.rows, block.columns) for block in blocks)
    border = math.ceil(largest * provider.border_ratio)
    asked = [block.widened(border) for block in blocks]
    urls = [
        provider.url(cells.bounds_of(wide), wide.columns * per_cell, wide.rows * per_cell)
        for wide in asked
    ]
    heights = np.empty((cells.rows, cells.columns))
    try:
        # A pool of its own: when it hangs, it takes no thread from the next providers
        with download_pool(min(len(blocks), BLOCK_WORKERS)) as pool:
            answers = pool.map(download, urls, timeout=deadline - time.monotonic())
            for block, wide, body in zip(blocks, asked, answers, strict=True):
                heights[
                    block.top : block.top + block.rows, block.left : block.left + block.columns
                ] = _block_heights(provider, wide, per_cell, body)[
                    border : border + block.rows, border : border + block.columns
                ]
    except urllib.error.HTTPError as error:
        error.close()
        msg = f"{provider.name} failed (HTTP {error.code})"
        raise TopographyFailedError(msg) from error
    except NotHeightsError as error:
        msg = f"{provider.name} failed (not a height grid)"
        raise TopographyFailedError(msg) from error
    except DOWNLOAD_ERRORS as error:  # TimeoutError included, past the deadline too
        msg = f"{provider.name} failed ({type(error).__name__})"
        raise TopographyFailedError(msg) from error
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
    failure: TopographyFailedError | None = None
    best: tuple[Provider, Heights] | None = None
    most = 0
    for provider in _providers_of(cells):
        if provider.source not in sources:
            continue
        if time.monotonic() >= deadline:
            failure = failure or TopographyFailedError("The services are too slow")
            break
        try:
            heights = _provider_heights(provider, cells, deadline)
        except TopographyFailedError as error:
            logger.warning("%s", error)
            failure = error
            continue
        if _is_complete(heights):
            best = provider, heights
            break
        found = int(np.count_nonzero(~np.isnan(heights)))
        if found > most:
            best, most = (provider, heights), found
    if best is not None:
        provider, heights = best
        return HeightGrid(
            bounds_3857=cells.bounds_3857,
            heights=heights,
            source=provider.source,
            name=provider.name,
            attribution=provider.attribution.format(today=datetime.now(UTC)),
            height_reference=provider.height_reference,
            spacing=cells.spacing,
        )
    if failure is not None:
        raise failure
    msg = "No height in this area from the chosen sources"
    raise NoTopographyError(msg)
