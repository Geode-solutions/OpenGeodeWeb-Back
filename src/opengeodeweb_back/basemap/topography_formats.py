from __future__ import annotations

# Standard library imports
import io
import itertools
import json
import math
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Third party imports
import numpy as np
import numpy.typing as npt
import opengeode as og
from PIL import Image

type Heights = npt.NDArray[np.float64]
# Around the pixels, in the CRS of the file: x_min, y_min, x_max, y_max
type Bounds = tuple[float, float, float, float]

TIFF_SIGNATURES = (b"II*\0", b"MM\0*")
TIFF_COLUMNS = 256
TIFF_ROWS = 257
TIFF_BANDS = 277
TIFF_STRIP_ROWS = 278
TIFF_STRIP_SIZES = 279
TIFF_TILE_COLUMNS = 322
TIFF_TILE_ROWS = 323
TIFF_TILE_SIZES = 325
# What a damaged directory raises
TIFF_ERRORS = (KeyError, ValueError, struct.error)
# The size of a value of each type, as the reader of OpenGeode knows them
TIFF_TYPE_BYTES = {
    **dict.fromkeys((1, 2, 6, 7), 1),
    **dict.fromkeys((3, 8), 2),
    **dict.fromkeys((4, 9, 11, 13), 4),
    **dict.fromkeys((5, 10, 12, 16, 17, 18), 8),
}
# Values up to this size are in the directory itself
TIFF_INLINE_BYTES = 4
# The types of a size, as struct writes them
TIFF_INTEGERS = {3: "H", 4: "I"}
# A whole tile is read at once, whatever the size of the image
MAX_TILE_SIDE = 4_096
# Of a directory: the sizes of a million tiles
MAX_TAGS_BYTES = 1 << 22
# The name OpenGeode gives to the heights: its other attribute is a color
TIFF_ATTRIBUTE = "band_1"
ARCGRID_NO_DATA = "nodata_value"
# The real ones have seven
ARCGRID_HEADER_LINES = 32
# Little-endian float32
BIL_DTYPE = np.dtype("<f4")
GSI_TILE_PIXELS = 256
# The GSI writes centimetres as a number of 24 bits in the colors, this one where it has none
GSI_MISSING = 1 << 23
GSI_RANGE = 1 << 24
GSI_RESOLUTION = 0.01
# Of an answer, for each of its pixels: a compression may make a float64 larger, never that much
PIXEL_BYTES = 16
# Twenty digits, the most written, with a sign, a point and a space
ARCGRID_PIXEL_BYTES = 24
# And for all the rest: whole tiles around a few pixels, and what describes the file
EXTRA_BYTES = 1 << 24


class NotHeightsError(Exception):
    """The body is not a height grid of the size asked."""


def most_bytes(rows: int, columns: int, pixel_bytes: int = PIXEL_BYTES) -> int:
    """More than any answer with these pixels takes."""
    return rows * columns * pixel_bytes + EXTRA_BYTES


def decode_bil(body: bytes, rows: int, columns: int) -> tuple[Heights, None]:
    # Error pages come back as HTTP 200 with a text body
    if len(body) != rows * columns * BIL_DTYPE.itemsize:
        raise NotHeightsError
    return np.frombuffer(body, BIL_DTYPE).astype(np.float64).reshape(rows, columns), None


@dataclass(frozen=True)
class _Tags:
    """The tags of the first image of a TIFF: the type, the number and the place of their values.

    They must be the ones the reader of OpenGeode sees: nothing that two readers may understand
    differently is accepted.
    """

    body: bytes
    order: str
    fields: dict[int, tuple[int, int, int]]

    def has(self, tag: int) -> bool:
        return tag in self.fields

    def number(self, tag: int, default: int | None = None) -> int:
        """The single value of a tag."""
        if default is not None and not self.has(tag):
            return default
        kind, count, place = self.fields[tag]
        if count != 1:
            raise ValueError
        (number,) = struct.unpack_from(f"{self.order}{TIFF_INTEGERS[kind]}", self.body, place)
        return int(number)

    def numbers(self, tag: int) -> npt.NDArray[np.integer]:
        """All the values of a tag, without a copy."""
        kind, count, place = self.fields[tag]
        return np.frombuffer(self.body, f"{self.order}{TIFF_INTEGERS[kind]}", count, place)


def _tiff_tags(body: bytes) -> _Tags:
    """Raises one of TIFF_ERRORS for a directory that is damaged, or larger than the real ones."""
    order = "<" if body.startswith(b"II") else ">"
    (start,) = struct.unpack_from(f"{order}I", body, 4)
    (entries,) = struct.unpack_from(f"{order}H", body, start)
    fields: dict[int, tuple[int, int, int]] = {}
    left = MAX_TAGS_BYTES
    for place in range(start + 2, start + 2 + 12 * entries, 12):
        tag, kind, count, value = struct.unpack_from(f"{order}HHII", body, place)
        size = TIFF_TYPE_BYTES[kind] * count
        left -= size
        # A reader keeps the first one of two, another one the last
        if tag in fields or left < 0:
            raise ValueError
        fields[tag] = (kind, count, place + 8 if size <= TIFF_INLINE_BYTES else value)
    return _Tags(body, order, fields)


@dataclass(frozen=True)
class _TiffLayout:
    """The size of a TIFF, and the tiles or strips without data: ArcGIS leaves them out."""

    rows: int
    columns: int
    tile_rows: int
    tile_columns: int
    empty: list[int]

    def without_empty(self, heights: Heights) -> Heights:
        """The heights, NaN in the empty tiles: they read as zeros."""
        values = heights.copy()
        across = math.ceil(self.columns / self.tile_columns)
        for tile in self.empty:
            top, left = tile // across * self.tile_rows, tile % across * self.tile_columns
            values[top : top + self.tile_rows, left : left + self.tile_columns] = np.nan
        return values


def _tiff_layout(body: bytes, rows: int, columns: int) -> _TiffLayout:
    """Raises NotHeightsError when the body is not a TIFF of one band, or is larger than that.

    The reader allocates the size that the file declares, even without any height.
    """
    # An error page is recognized here: the reader would log an error
    if not body.startswith(TIFF_SIGNATURES):
        raise NotHeightsError
    try:
        tags = _tiff_tags(body)
        sizes = next(filter(tags.has, (TIFF_TILE_SIZES, TIFF_STRIP_SIZES)), None)
        tag_rows, tag_columns = tags.number(TIFF_ROWS), tags.number(TIFF_COLUMNS)
        layout = _TiffLayout(
            rows=tag_rows,
            columns=tag_columns,
            tile_rows=tags.number(TIFF_TILE_ROWS, tags.number(TIFF_STRIP_ROWS, tag_rows)),
            tile_columns=tags.number(TIFF_TILE_COLUMNS, tag_columns),
            empty=[] if sizes is None else np.flatnonzero(tags.numbers(sizes) == 0).tolist(),
        )
        bands = tags.number(TIFF_BANDS, 1)
        # Strips end with the image, even when they announce more rows
        largest_tile = max(tags.number(TIFF_TILE_ROWS, 1), tags.number(TIFF_TILE_COLUMNS, 1))
    except TIFF_ERRORS as error:
        raise NotHeightsError from error
    if bands != 1 or min(layout.rows, layout.columns, layout.tile_rows, layout.tile_columns) < 1:
        raise NotHeightsError
    if layout.rows > rows or layout.columns > columns or largest_tile > MAX_TILE_SIDE:
        raise NotHeightsError
    return layout


def _read_tiff(body: bytes, layout: _TiffLayout) -> tuple[Heights, Bounds]:
    # OpenGeode reads files only. A folder of its own: requests may run at once, and the reader
    # may write files next to this one
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "heights.tif"
        file.write_bytes(body)
        try:
            grid = og.load_light_regular_grid2D(str(file))[0]
            attributes = grid.cell_attribute_manager()
            bands = attributes.attribute_ids_matching_name(TIFF_ATTRIBUTE)
            if not bands:
                raise NotHeightsError
            values = attributes.find_attribute_variable_double(bands[0]).values_array()
            corners = (
                grid.grid_point([0, 0]),
                grid.grid_point([grid.nb_cells_in_direction(0), grid.nb_cells_in_direction(1)]),
            )
        except og.OpenGeodeError as error:
            raise NotHeightsError from error
    if values.size != layout.rows * layout.columns:
        raise NotHeightsError
    # The first cell is in the south-west corner
    heights = values.reshape(layout.rows, layout.columns)[::-1]
    x_min, y_min, x_max, y_max = (point.value(axis) for point in corners for axis in range(2))
    return layout.without_empty(heights), (x_min, y_min, x_max, y_max)


def decode_tiff(body: bytes, rows: int, columns: int) -> tuple[Heights, Bounds]:
    """The heights of a GeoTIFF, NaN where it is tagged as without data, and where they are.

    The IO plugins of OpenGeode must be registered: blueprint_routes does it for the application.
    """
    layout = _tiff_layout(body, rows, columns)
    if (layout.rows, layout.columns) != (rows, columns):
        raise NotHeightsError
    return _read_tiff(body, layout)


def decode_placed_tiff(body: bytes, rows: int, columns: int) -> tuple[Heights, Bounds]:
    """As decode_tiff, for a GeoTIFF having these rows and columns at most."""
    return _read_tiff(body, _tiff_layout(body, rows, columns))


def decode_gsi_png(body: bytes) -> Heights:
    """The heights of an elevation tile of the GSI, NaN where it has none."""
    try:
        with Image.open(io.BytesIO(body), formats=["PNG"]) as image:
            if image.size != (GSI_TILE_PIXELS, GSI_TILE_PIXELS):
                raise NotHeightsError
            colors = np.asarray(image.convert("RGB"), np.int64)
    # UnidentifiedImageError included
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError) as error:
        raise NotHeightsError from error
    values = colors @ np.array([1 << 16, 1 << 8, 1])
    heights: Heights = np.where(values > GSI_MISSING, values - GSI_RANGE, values) * GSI_RESOLUTION
    heights[values == GSI_MISSING] = np.nan
    return heights


def decode_stac_items(body: bytes) -> tuple[list[str], str | None]:
    """The names of the items of a page of a STAC list, and the address of the next page."""
    try:
        page = json.loads(body)
        names = [str(item["id"]) for item in page["features"]]
        links = page.get("links", [])
        following = [str(link["href"]) for link in links if link.get("rel") == "next"]
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as error:
        raise NotHeightsError from error
    # An address is written in ASCII: any other character cannot be sent
    if not all(map(str.isascii, following)):
        raise NotHeightsError
    return names, following[0] if following else None


def _arcgrid_axis(header: dict[str, str], axis: str, count: int) -> tuple[float, float]:
    """Where the pixels start and end along x or y."""
    pixel = float(header.get(f"d{axis}") or header["cellsize"])
    corner = header.get(f"{axis}llcorner")
    start = float(header[f"{axis}llcenter"]) - pixel / 2 if corner is None else float(corner)
    return start, start + count * pixel


def decode_arcgrid(body: bytes, rows: int, columns: int) -> tuple[Heights, Bounds]:
    """The heights of an ArcGrid text, NaN where it has no data, and where they are."""
    header: dict[str, str] = {}
    start = 0
    for line in itertools.islice(io.BytesIO(body), ARCGRID_HEADER_LINES):
        if not line[:1].isalpha():
            break
        name, _, value = line.decode("latin-1").partition(" ")
        header[name.lower()] = value.strip()
        start += len(line)
    try:
        size = (int(header["nrows"]), int(header["ncols"]))
        no_data = float(header.get(ARCGRID_NO_DATA, "nan"))
        if size != (rows, columns):
            raise NotHeightsError
        # The values past the ones asked stay in a single piece, which is not a number
        heights = np.array(body[start:].split(maxsplit=rows * columns), dtype=np.float64)
        x_min, x_max = _arcgrid_axis(header, "x", columns)
        y_min, y_max = _arcgrid_axis(header, "y", rows)
    except (KeyError, ValueError) as error:
        raise NotHeightsError from error
    bounds = (x_min, y_min, x_max, y_max)
    if heights.size != rows * columns:
        raise NotHeightsError
    if not all(map(math.isfinite, bounds)):
        raise NotHeightsError
    heights[heights == no_data] = np.nan
    return heights.reshape(rows, columns), bounds
