from __future__ import annotations

# Standard library imports
import io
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
import numpy.typing as npt
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import (
    DOWNLOAD_ERRORS,
    EARTH_RADIUS,
    FETCH_DEADLINE_SECONDS,
    FETCH_TIMEOUT_SECONDS,
    HALF_WORLD,
    SSL_CONTEXT,
    download_pool,
)
from opengeodeweb_back.basemap.topography_formats import NotHeightsError
from opengeodeweb_back.basemap.topography_providers import (
    AWS_TERRAIN_TILES,
    NATIONAL_PROVIDERS,
    NationalProvider,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, WGS84, convert_xy_corners

if TYPE_CHECKING:
    from collections.abc import Collection
    from concurrent.futures import ThreadPoolExecutor
    from http.client import HTTPMessage
    from typing import IO

    from opengeodeweb_back.basemap.topography_formats import Heights
    from opengeodeweb_back.basemap.topography_providers import Bounds, Provider

logger = logging.getLogger(__name__)

# Deeper than any ocean, lower than the shore of the Dead Sea (-430 m), or higher than any ground:
# the servers write such values where they have no height. Only AWS has the sea beds
LOWEST_SEA_BED = -12_000.0
LOWEST_GROUND = -500.0
HIGHEST_HEIGHT = 1e30
MIN_SIDE = 2
# The finest grid that can be asked, in cells on the longest side
FINEST_SIDE = 1024

# Pixels asked per cell in each direction, then averaged: the servers take the nearest height of
# their own grid, and the rows they repeat would draw steps on the slopes
PIXELS_PER_CELL = 2
# Valid pixels a cell needs, and missing cells a national provider may leave inside the area, both
# as a part of them: small holes come from buildings, ponds and the joins of map sheets
MIN_VALID_PIXELS = 0.5
MAX_MISSING_CELLS = 0.01
# Part of the download deadline the national providers share: the rest is kept for AWS
NATIONAL_DEADLINE_RATIO = 0.5
# A provider asked by blocks: larger areas skip it, and it gets a few requests at once
MAX_BLOCKS = 16
BLOCK_WORKERS = 4


# The copy hosted in Frankfurt: the area must not leave the European Union
AWS_URL = "https://elevation-tiles-prod-eu.s3.eu-central-1.amazonaws.com/geotiff/{z}/{x}/{y}.tif"
AWS_TILE_PIXELS = 512
AWS_MAX_ZOOM = 13
AWS_WORKERS = 8
AWS_SOURCES_HEADER = "x-amz-meta-x-imagery-sources"

# Credits copied from the attribution document of the tiles, \u2013 being its en dashes
AWS_CREDITS_URL = "https://github.com/tilezen/joerd/blob/master/docs/attribution.md"
AWS_GENERIC_CREDIT = f"Terrain Tiles, sources: {AWS_CREDITS_URL}"
_USGS_3DEP = "3DEP data courtesy of the U.S. Geological Survey"
# By folder of the files in AWS_SOURCES_HEADER: only those named in joerd or unambiguous
AWS_CREDITS = {
    "austria": "© offene Daten Österreichs \u2013 Digitales Geländemodell (DGM) Österreich.",
    "etopo1": (
        "DOC/NOAA/NESDIS/NCEI > National Centers for Environmental Information, NESDIS, NOAA, "
        "U.S. Department of Commerce"
    ),
    "eudem": (
        "Produced using Copernicus data and information funded by the European Union - "
        "EU-DEM layers."
    ),
    "geoscience_au": "© Commonwealth of Australia (Geoscience Australia) 2017.",
    "gmted": "GMTED2010 data courtesy of the U.S. Geological Survey",
    "kartverket": "© Kartverket",
    "ned": _USGS_3DEP,
    "ned13": _USGS_3DEP,
    "ned19": _USGS_3DEP,
    "ned_topobathy": _USGS_3DEP,
    "nrcan_cdem": "Contains information licensed under the Open Government Licence \u2013 Canada.",
    "nzlinz": (
        "Copyright 2011 Crown copyright (c) Land Information New Zealand and the New Zealand "
        "Government. All rights reserved"
    ),
    "srtm": "SRTM data courtesy of the U.S. Geological Survey",
    "uk_lidar": "© Environment Agency copyright and/or database right 2015. All rights reserved.",
}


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

    def centres(self) -> tuple[Heights, Heights]:
        """The x of each column and the y of each row, from the north-west corner."""
        x_min, _, _, y_max = self.bounds_3857
        return (
            x_min + (np.arange(self.columns) + 0.5) * self.size,
            y_max - (np.arange(self.rows) + 0.5) * self.size,
        )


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


def download(url: str) -> tuple[bytes, str]:
    """The body, and the files an AWS tile was made from ("" when not given)."""
    with _OPENER.open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        return response.read(), response.headers.get(AWS_SOURCES_HEADER, "")


def _without_missing(
    heights: npt.NDArray[np.floating | np.integer],
    lowest: float,
    missing: tuple[float, ...] = (),
) -> Heights:
    values = heights.astype(np.float64)
    values[
        ~np.isfinite(values)
        | (values < lowest)
        | (values > HIGHEST_HEIGHT)
        | np.isin(values, missing)
    ] = np.nan
    return values


def _blocks(provider: NationalProvider, cells: _Cells) -> list[_Block]:
    """The cells to ask at once, at most largest_block wide and high."""
    side = max(cells.rows, cells.columns)
    if provider.largest_block is not None:
        side = max(1, math.floor(provider.largest_block / cells.spacing))
    return [
        _Block(top, left, min(side, cells.rows - top), min(side, cells.columns - left))
        for top in range(0, cells.rows, side)
        for left in range(0, cells.columns, side)
    ]


def _can_answer(
    provider: NationalProvider, corners: list[tuple[float, float]], cells: _Cells
) -> bool:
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


def _providers_of(cells: _Cells) -> list[NationalProvider]:
    corners = convert_xy_corners(cells.bounds_3857, WEB_MERCATOR, WGS84)
    return [provider for provider in NATIONAL_PROVIDERS if _can_answer(provider, corners, cells)]


def possible_providers(bounds_3857: Bounds) -> list[Provider]:
    """The providers fetch_heights may contact for an area, the preferred first."""
    # The finest grid is cut in the fewest blocks
    providers: list[Provider] = [*_providers_of(_cells(bounds_3857, FINEST_SIDE))]
    if AWS_TERRAIN_TILES.is_offered:
        providers.append(AWS_TERRAIN_TILES)
    return providers


def host(provider: Provider) -> str:
    """The server asked for the heights, which may not belong to the provider."""
    url = AWS_URL
    if isinstance(provider, NationalProvider):
        url = provider.url((0.0, 0.0, 1.0, 1.0), 1, 1)
    return urllib.parse.urlsplit(url).netloc


def _block_heights(provider: NationalProvider, block: _Block, border: int, body: bytes) -> Heights:
    """The heights of a block, asked with border cells around it."""
    rows, columns = block.rows + 2 * border, block.columns + 2 * border
    decoded = provider.decode(body, rows * PIXELS_PER_CELL, columns * PIXELS_PER_CELL)
    pixels = _without_missing(decoded, LOWEST_GROUND, provider.missing).reshape(
        rows, PIXELS_PER_CELL, columns, PIXELS_PER_CELL
    )
    valid = np.count_nonzero(~np.isnan(pixels), axis=(1, 3))
    heights: Heights = np.nansum(pixels, axis=(1, 3)) / np.maximum(valid, 1)
    heights[valid < MIN_VALID_PIXELS * PIXELS_PER_CELL**2] = np.nan
    return heights[border : rows - border, border : columns - border]


def _lacks_heights(heights: Heights) -> bool:
    """Whether cells are missing on the edge, where a border or a coast may be, or too many."""
    missing = np.isnan(heights)
    edges = (missing[0], missing[-1], missing[:, 0], missing[:, -1])
    return any(edge.any() for edge in edges) or bool(missing.mean() > MAX_MISSING_CELLS)


def _national_heights(provider: NationalProvider, cells: _Cells, deadline: float) -> Heights | None:
    """The heights of a provider, NaN in its small holes, None when it lacks more.

    Sources are never mixed.

    Raises TopographyFailedError when it fails.
    """
    blocks = _blocks(provider, cells)
    border = math.ceil(max(blocks[0].rows, blocks[0].columns) * provider.border_ratio)
    asked = [block.widened(border) for block in blocks]
    urls = [
        provider.url(
            cells.bounds_of(wide), wide.columns * PIXELS_PER_CELL, wide.rows * PIXELS_PER_CELL
        )
        for wide in asked
    ]
    heights = np.zeros((cells.rows, cells.columns))
    try:
        # A pool of its own: when it hangs, it takes no thread from the next providers
        with download_pool(min(len(blocks), BLOCK_WORKERS)) as pool:
            answers = pool.map(download, urls, timeout=deadline - time.monotonic())
            for block, (body, _) in zip(blocks, answers, strict=True):
                heights[
                    block.top : block.top + block.rows, block.left : block.left + block.columns
                ] = _block_heights(provider, block, border, body)
                # The blocks to come are not missing yet: the next ones are not waited for
                if _lacks_heights(heights):
                    return None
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


def _aws_pixel_size(z: int) -> float:
    return 2 * HALF_WORLD / (AWS_TILE_PIXELS << z)


def _aws_zoom(cell_size: float) -> int:
    return next((z for z in range(AWS_MAX_ZOOM) if _aws_pixel_size(z) <= cell_size), AWS_MAX_ZOOM)


def _aws_tile(z: int, x: int, y: int) -> tuple[Heights, str] | None:
    """The heights of a tile and the files it was made from, None when it does not exist."""
    try:
        content, files = download(AWS_URL.format(z=z, x=x, y=y))
        with Image.open(io.BytesIO(content), formats=["TIFF"]) as image:
            heights = _without_missing(np.asarray(image), LOWEST_SEA_BED)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == HTTPStatus.NOT_FOUND:
            return None
        msg = f"Terrain Tiles failed (HTTP {error.code})"
        raise TopographyFailedError(msg) from error
    except DOWNLOAD_ERRORS as error:  # UnidentifiedImageError included
        msg = f"Terrain Tiles failed ({type(error).__name__})"
        raise TopographyFailedError(msg) from error
    if heights.shape != (AWS_TILE_PIXELS, AWS_TILE_PIXELS):
        msg = "Terrain Tiles failed (not a tile)"
        raise TopographyFailedError(msg)
    return heights, files


def _aws_attribution(files_of_tiles: list[str]) -> str:
    """One credit per dataset, in order of appearance."""
    folders = (
        file.strip().partition("/")[0] for files in files_of_tiles for file in files.split(",")
    )
    return " | ".join(
        dict.fromkeys(AWS_CREDITS.get(folder, AWS_GENERIC_CREDIT) for folder in folders)
    )


def _bilinear(pixels: Heights, rows: Heights, columns: Heights) -> Heights:
    """Pixels at fractional rows and columns, NaN when any pixel used is."""
    # On a pixel centre both neighbours are that pixel: the next one is not touched
    top, bottom = np.floor(rows).astype(int), np.ceil(rows).astype(int)
    left, right = np.floor(columns).astype(int), np.ceil(columns).astype(int)
    down, across = (rows - top)[:, None], columns - left
    upper = pixels[np.ix_(top, left)] * (1 - across) + pixels[np.ix_(top, right)] * across
    lower = pixels[np.ix_(bottom, left)] * (1 - across) + pixels[np.ix_(bottom, right)] * across
    resampled: Heights = upper * (1 - down) + lower * down
    return resampled


def _aws_heights(cells: _Cells, pool: ThreadPoolExecutor, deadline: float) -> tuple[Heights, str]:
    """The heights resampled from the tiles, and the credits of the datasets behind them."""
    z = _aws_zoom(cells.size)
    xs, ys = cells.centres()
    # In pixels of the whole world from its north-west corner, whole numbers at pixel centres
    columns = (xs + HALF_WORLD) / _aws_pixel_size(z) - 0.5
    rows = (HALF_WORLD - ys) / _aws_pixel_size(z) - 0.5
    x_min = math.floor(columns[0]) // AWS_TILE_PIXELS
    x_max = math.ceil(columns[-1]) // AWS_TILE_PIXELS
    y_min = math.floor(rows[0]) // AWS_TILE_PIXELS
    y_max = math.ceil(rows[-1]) // AWS_TILE_PIXELS
    last = (1 << z) - 1
    tiles = [
        (x, y)
        for y in range(max(0, y_min), min(last, y_max) + 1)
        for x in range(max(0, x_min), min(last, x_max) + 1)
    ]
    # Missing tiles, and the outside of the world, stay NaN
    mosaic = np.full(
        ((y_max - y_min + 1) * AWS_TILE_PIXELS, (x_max - x_min + 1) * AWS_TILE_PIXELS), np.nan
    )
    files_of_tiles: list[str] = []
    answers = pool.map(lambda tile: _aws_tile(z, *tile), tiles, timeout=deadline - time.monotonic())
    try:
        for (x, y), answer in zip(tiles, answers, strict=True):
            if answer is None:
                continue
            heights, files = answer
            top, left = (y - y_min) * AWS_TILE_PIXELS, (x - x_min) * AWS_TILE_PIXELS
            mosaic[top : top + AWS_TILE_PIXELS, left : left + AWS_TILE_PIXELS] = heights
            files_of_tiles.append(files)
    except TimeoutError as error:  # the deadline: a tile raises TopographyFailedError
        msg = "Terrain Tiles failed (too slow)"
        raise TopographyFailedError(msg) from error
    resampled = _bilinear(mosaic, rows - y_min * AWS_TILE_PIXELS, columns - x_min * AWS_TILE_PIXELS)
    return resampled, _aws_attribution(files_of_tiles)


def fetch_heights(bounds_3857: Bounds, max_side: int, sources: Collection[str]) -> HeightGrid:
    """The ground heights of an area, max_side cells on its longest side.

    The area needs a width and a height. Only the offered providers named in sources are
    contacted.
    From the first national provider having them, except in small holes, else from the AWS
    Terrain Tiles.
    Raises TopographyFailedError when a provider failed and no other has heights, and
    NoTopographyError when none has any.
    """
    cells = _cells(bounds_3857, max_side)
    start = time.monotonic()
    national_deadline = start + FETCH_DEADLINE_SECONDS * NATIONAL_DEADLINE_RATIO
    failure: TopographyFailedError | None = None
    for provider in _providers_of(cells):
        if provider.source not in sources:
            continue
        if time.monotonic() >= national_deadline:
            failure = TopographyFailedError("The national services are too slow")
            break
        try:
            national_heights = _national_heights(provider, cells, national_deadline)
        except TopographyFailedError as error:
            logger.warning("%s: the next is used", error)
            failure = error
            continue
        if national_heights is not None:
            return HeightGrid(
                bounds_3857=cells.bounds_3857,
                heights=national_heights,
                source=provider.source,
                name=provider.name,
                attribution=provider.attribution.format(today=datetime.now(UTC)),
                height_reference=provider.height_reference,
                spacing=cells.spacing,
            )
    if AWS_TERRAIN_TILES.is_offered and AWS_TERRAIN_TILES.source in sources:
        with download_pool(AWS_WORKERS) as pool:
            heights, attribution = _aws_heights(cells, pool, start + FETCH_DEADLINE_SECONDS)
        if not np.isnan(heights).all():
            return HeightGrid(
                bounds_3857=cells.bounds_3857,
                heights=heights,
                source=AWS_TERRAIN_TILES.source,
                name=AWS_TERRAIN_TILES.name,
                attribution=attribution,
                height_reference="Mean sea level, reference depending on the source dataset",
                spacing=cells.spacing,
            )
    if failure is not None:
        raise failure
    msg = "No height in this area from the chosen sources"
    raise NoTopographyError(msg)
