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
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, WGS84, convert_xy_corners

if TYPE_CHECKING:
    from concurrent.futures import ThreadPoolExecutor
    from http.client import HTTPMessage
    from typing import IO

logger = logging.getLogger(__name__)

type Bounds = tuple[float, float, float, float]
type Heights = npt.NDArray[np.float64]

# Deeper than any ocean: the servers write such values where they have no height
LOWEST_HEIGHT = -12_000.0
MIN_SIDE = 2

# What the national providers answer: little-endian float32, the north row first
WMS_DTYPE = np.dtype("<f4")
# Pixels asked per cell in each direction, then averaged: the servers take the nearest height of
# their own grid, and the rows they repeat would draw steps on the slopes
WMS_PIXELS_PER_CELL = 2
# Part of the download deadline the national providers share: the rest is kept for AWS
NATIONAL_DEADLINE_RATIO = 0.5


@dataclass(frozen=True)
class NationalProvider:
    """A WMS serving the heights of one country."""

    source: str
    name: str
    url_template: str
    # Where it has heights, as (west, south, east, north) degrees
    areas: tuple[Bounds, ...]
    attribution: str
    height_reference: str


# The preferred first
NATIONAL_PROVIDERS: tuple[NationalProvider, ...] = (
    NationalProvider(
        source="ign_rge_alti",
        name="IGN RGE ALTI",
        url_template=(
            "https://data.geopf.fr/wms-r?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap"
            "&LAYERS=ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES&STYLES=normal&CRS=EPSG:3857"
            "&BBOX={bbox}&WIDTH={columns}&HEIGHT={rows}&FORMAT=image/x-bil%3Bbits%3D32"
        ),
        areas=(
            (-5.5, 41.2, 9.7, 51.2),  # mainland and Corsica
            (-63.2, 15.8, -61.0, 18.2),  # Guadeloupe and the northern islands
            (-61.3, 14.3, -60.7, 15.0),  # Martinique
            (-54.7, 2.0, -51.6, 5.9),  # Guyane
            (55.1, -21.5, 55.9, -20.8),  # Réunion
            (44.9, -13.1, 45.4, -12.6),  # Mayotte
            (-56.6, 46.7, -56.0, 47.2),  # Saint-Pierre-et-Miquelon
        ),
        attribution="© IGN - RGE ALTI (2024), Licence Ouverte 2.0",
        height_reference=(
            "French national levelling (NGF-IGN69 in mainland France, local system elsewhere)"
        ),
    ),
)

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


def _without_missing(heights: npt.NDArray[np.floating | np.integer]) -> Heights:
    values = heights.astype(np.float64)
    values[~np.isfinite(values) | (values < LOWEST_HEIGHT)] = np.nan
    return values


def _providers_of(bounds_3857: Bounds) -> list[NationalProvider]:
    """The national providers with an area holding the whole bounds."""
    corners = convert_xy_corners(bounds_3857, WEB_MERCATOR, WGS84)
    return [
        provider
        for provider in NATIONAL_PROVIDERS
        if any(
            all(west <= lon <= east and south <= lat <= north for lon, lat in corners)
            for west, south, east, north in provider.areas
        )
    ]


def _national_heights(
    provider: NationalProvider, cells: _Cells, pool: ThreadPoolExecutor, deadline: float
) -> Heights | None:
    """The heights of a provider, None when it fails or lacks any: sources are never mixed."""
    columns, rows = cells.columns * WMS_PIXELS_PER_CELL, cells.rows * WMS_PIXELS_PER_CELL
    url = provider.url_template.format(
        bbox=",".join(str(value) for value in cells.bounds_3857), columns=columns, rows=rows
    )
    try:
        content, _ = pool.submit(download, url).result(deadline - time.monotonic())
    except urllib.error.HTTPError as error:
        error.close()
        logger.warning("%s failed (HTTP %d): the next is used", provider.name, error.code)
        return None
    except DOWNLOAD_ERRORS as error:  # TimeoutError included, past the deadline too
        logger.warning("%s failed (%s): the next is used", provider.name, type(error).__name__)
        return None
    # Error pages come back as HTTP 200 with a text body
    if len(content) != rows * columns * WMS_DTYPE.itemsize:
        logger.warning("%s failed (not a height grid): the next is used", provider.name)
        return None
    pixels = _without_missing(np.frombuffer(content, WMS_DTYPE))
    # A cell with a missing pixel is missing
    heights: Heights = pixels.reshape(
        cells.rows, WMS_PIXELS_PER_CELL, cells.columns, WMS_PIXELS_PER_CELL
    ).mean(axis=(1, 3))
    return None if np.isnan(heights).any() else heights


def _aws_pixel_size(z: int) -> float:
    return 2 * HALF_WORLD / (AWS_TILE_PIXELS << z)


def _aws_zoom(cell_size: float) -> int:
    return next((z for z in range(AWS_MAX_ZOOM) if _aws_pixel_size(z) <= cell_size), AWS_MAX_ZOOM)


def _aws_tile(z: int, x: int, y: int) -> tuple[Heights, str] | None:
    """The heights of a tile and the files it was made from, None when it does not exist."""
    try:
        content, files = download(AWS_URL.format(z=z, x=x, y=y))
        with Image.open(io.BytesIO(content), formats=["TIFF"]) as image:
            heights = _without_missing(np.asarray(image))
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


def fetch_heights(bounds_3857: Bounds, max_side: int) -> HeightGrid:
    """The ground heights of an area, max_side cells on its longest side.

    The area needs a width and a height.
    From the first national provider having every height, else from the AWS Terrain Tiles.
    Raises TopographyFailedError without an answer, NoTopographyError without any height.
    """
    cells = _cells(bounds_3857, max_side)
    providers = _providers_of(cells.bounds_3857)
    start = time.monotonic()
    # A thread per provider on top: a hanging one takes none from AWS
    with download_pool(len(providers) + AWS_WORKERS) as pool:
        national_deadline = start + FETCH_DEADLINE_SECONDS * NATIONAL_DEADLINE_RATIO
        for provider in providers:
            national_heights = _national_heights(provider, cells, pool, national_deadline)
            if national_heights is not None:
                return HeightGrid(
                    bounds_3857=cells.bounds_3857,
                    heights=national_heights,
                    source=provider.source,
                    name=provider.name,
                    attribution=provider.attribution,
                    height_reference=provider.height_reference,
                    spacing=cells.spacing,
                )
        heights, attribution = _aws_heights(cells, pool, start + FETCH_DEADLINE_SECONDS)
    if np.isnan(heights).all():
        msg = "No height in this area"
        raise NoTopographyError(msg)
    return HeightGrid(
        bounds_3857=cells.bounds_3857,
        heights=heights,
        source="aws_terrain_tiles",
        name="AWS Terrain Tiles",
        attribution=attribution,
        height_reference="Mean sea level, reference depending on the source dataset",
        spacing=cells.spacing,
    )
