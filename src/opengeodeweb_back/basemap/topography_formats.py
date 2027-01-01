from __future__ import annotations

# Standard library imports
import io
import struct
import tempfile
from pathlib import Path

# Third party imports
import numpy as np
import numpy.typing as npt
import opengeode as og
from PIL.TiffImagePlugin import ImageFileDirectory_v2

type Heights = npt.NDArray[np.float64]

TIFF_SIGNATURES = (b"II*\0", b"MM\0*")
TIFF_COLUMNS = 256
TIFF_ROWS = 257
TIFF_BANDS = 277
TIFF_STRIP_SIZES = 279
TIFF_TILE_SIZES = 325
# What a damaged directory raises
TIFF_ERRORS = (KeyError, OSError, SyntaxError, TypeError, ValueError, struct.error)
# The name OpenGeode gives to the heights: its other attribute is a color
TIFF_ATTRIBUTE = "band_1"
ARCGRID_NO_DATA = "nodata_value"
# Little-endian float32
BIL_DTYPE = np.dtype("<f4")


class NotHeightsError(Exception):
    """The body is not a height grid of the size asked."""


def decode_bil(body: bytes, rows: int, columns: int) -> Heights:
    # Error pages come back as HTTP 200 with a text body
    if len(body) != rows * columns * BIL_DTYPE.itemsize:
        raise NotHeightsError
    return np.frombuffer(body, BIL_DTYPE).astype(np.float64).reshape(rows, columns)


def _tiff_tags(body: bytes) -> ImageFileDirectory_v2:
    """The tags of the first image, whatever the type of its values."""
    file = io.BytesIO(body)
    tags = ImageFileDirectory_v2(file.read(8))
    file.seek(tags.next)
    tags.load(file)
    return tags


def _check_tiff(body: bytes, rows: int, columns: int) -> bool:
    """Whether the file holds the data of all its tiles: ArcGIS leaves out the empty ones.

    Raises NotHeightsError when it is not one band of the size asked.
    """
    try:
        tags = _tiff_tags(body)
        shape = (tags[TIFF_ROWS], tags[TIFF_COLUMNS], tags.get(TIFF_BANDS, 1))
        sizes = tags.get(TIFF_TILE_SIZES, tags.get(TIFF_STRIP_SIZES, 1))
    except TIFF_ERRORS as error:
        raise NotHeightsError from error
    if shape != (rows, columns, 1):
        raise NotHeightsError
    return bool(np.all(sizes))


def decode_tiff(body: bytes, rows: int, columns: int) -> Heights:
    """The heights of a GeoTIFF, NaN where it is tagged as without data.

    The IO plugins of OpenGeode must be registered: blueprint_routes does it for the application.
    """
    # An error page is recognized here: the reader would log an error
    if not body.startswith(TIFF_SIGNATURES):
        raise NotHeightsError
    if not _check_tiff(body, rows, columns):
        # An empty tile reads as zeros
        return np.full((rows, columns), np.nan)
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
        except og.OpenGeodeError as error:
            raise NotHeightsError from error
    if values.size != rows * columns:
        raise NotHeightsError
    # The first cell is in the south-west corner
    return values.reshape(rows, columns)[::-1]


def decode_arcgrid(body: bytes, rows: int, columns: int) -> Heights:
    """The heights of an ArcGrid text, NaN where it has no data."""
    header: dict[str, str] = {}
    start = 0
    for line in io.BytesIO(body):
        if not line[:1].isalpha():
            break
        name, _, value = line.decode("latin-1").partition(" ")
        header[name.lower()] = value.strip()
        start += len(line)
    try:
        size = (int(header["nrows"]), int(header["ncols"]))
        no_data = float(header.get(ARCGRID_NO_DATA, "nan"))
        heights = np.array(body[start:].split(), dtype=np.float64)
    except (KeyError, ValueError) as error:
        raise NotHeightsError from error
    if size != (rows, columns) or heights.size != rows * columns:
        raise NotHeightsError
    heights[heights == no_data] = np.nan
    return heights.reshape(rows, columns)
