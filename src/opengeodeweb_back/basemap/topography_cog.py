"""Cloud-optimised GeoTIFFs: one or many levels of heights, read by parts.

The files come from outside: what they announce is checked before it is asked or allocated, and
anything else than heights raises NotHeightsError.
"""

from __future__ import annotations

# Standard library imports
import math
import struct
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.topography_formats import (
    MAX_TILE_SIDE,
    TIFF_BANDS,
    TIFF_COLUMNS,
    TIFF_ROWS,
    TIFF_TILE_COLUMNS,
    TIFF_TILE_ROWS,
    TIFF_TILE_SIZES,
    NotHeightsError,
    decode_tiff,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opengeodeweb_back.basemap.topography_formats import Bounds, Heights

# The bytes of a file from a place, up to a number of them
type Read = Callable[[int, int], bytes]
# Its number, its type and its values
type _Tag = tuple[int, int, Sequence[float] | bytes]

BYTE_ORDERS = {b"II": "<", b"MM": ">"}
TIFF_VERSION = 42
BIG_TIFF_VERSION = 43

TIFF_BITS = 258
TIFF_COMPRESSION = 259
TIFF_COLORS = 262
TIFF_PREDICTOR = 317
TIFF_TILE_STARTS = 324
TIFF_SAMPLE_FORMAT = 339
TIFF_KIND = 254
TIFF_PIXEL_SIZE = 33550
TIFF_TIE_POINT = 33922
TIFF_GEO_KEYS = 34735
TIFF_NO_DATA = 42113
TIFF_LERC = 50674

# The types of values, as struct writes them
TIFF_TYPES = {
    1: "B",
    2: "s",
    3: "H",
    4: "I",
    11: "f",
    12: "d",
    16: "Q",
}
TIFF_TEXT = 2
TIFF_SHORT = 3
TIFF_LONG = 4
LARGEST_LONG = (1 << 32) - 1
TIFF_DOUBLE = 12

# Of a directory: a smaller copy of the image, and a mask
REDUCED = 1
MASK = 4
BLACK_IS_ZERO = 1
FLOATING_POINT = 3
# None, LZW, both numbers of deflate, and LERC
COMPRESSIONS = (1, 5, 8, 32946, 34887)
PREDICTORS = (1, 2, 3)

GEO_MODEL = 1024
GEO_RASTER = 1025
GEO_GEOGRAPHIC_CRS = 2048
GEO_PROJECTED_CRS = 3072
GEOGRAPHIC_MODEL = 2
# The pixels are areas: the tie point is the corner of the first one, not its centre
PIXEL_IS_AREA = 1
USER_DEFINED = 32767

# The directories and the places of the tiles are read by blocks: one by one, they would take
# hundreds of requests
BLOCK_BYTES = 1 << 16
# Of one file, all far above what the real ones need
MAX_BLOCKS = 64
MAX_DIRECTORIES = 32
MAX_TAGS = 256
MAX_TAG_VALUES = 1_024
MAX_WINDOW_PIXELS = 1 << 24
MAX_WINDOW_TILES = 1_024
MAX_WINDOW_BYTES = 100_000_000
# Tiles following each other are asked at once up to this size, with the few bytes between them
PART_BYTES = 1 << 20
MAX_GAP_BYTES = 1 << 12


@dataclass(frozen=True)
class _Field:
    """The values of a tag: their type, how many, and where."""

    kind: str
    count: int
    place: int


class _Values:
    """The numbers of a file, in its byte order, read by blocks kept until the end."""

    def __init__(self, read: Read) -> None:
        self._read = read
        self._blocks: dict[int, bytes] = {}
        start = self.bytes(0, 4)
        if start[:2] not in BYTE_ORDERS:
            raise NotHeightsError
        self.order = BYTE_ORDERS[start[:2]]
        (version,) = struct.unpack(f"{self.order}H", start[2:])
        if version not in (TIFF_VERSION, BIG_TIFF_VERSION):
            raise NotHeightsError
        self.is_big = version == BIG_TIFF_VERSION

    def bytes(self, start: int, length: int) -> bytes:
        first, last = start // BLOCK_BYTES, (start + length - 1) // BLOCK_BYTES
        if last - first >= MAX_BLOCKS:
            raise NotHeightsError
        for block in range(first, last + 1):
            if block not in self._blocks:
                if len(self._blocks) == MAX_BLOCKS:
                    raise NotHeightsError
                self._blocks[block] = self._read(block * BLOCK_BYTES, BLOCK_BYTES)
        # Only the last block of the file is shorter: after another one, the bytes would move
        if any(len(self._blocks[block]) != BLOCK_BYTES for block in range(first, last)):
            raise NotHeightsError
        found = b"".join(self._blocks[block] for block in range(first, last + 1))
        found = found[start - first * BLOCK_BYTES :][:length]
        if len(found) < length:  # past the end of the file
            raise NotHeightsError
        return found

    def unpack(self, form: str, start: int) -> tuple[int, ...]:
        form = self.order + form
        return struct.unpack(form, self.bytes(start, struct.calcsize(form)))

    def of(self, field: _Field, first: int, count: int) -> tuple[float, ...]:
        """Some values of a field, from the first one."""
        if first + count > field.count:
            raise NotHeightsError
        size = struct.calcsize(f"{self.order}{field.kind}")
        return self.unpack(f"{count}{field.kind}", field.place + first * size)


class _Directory:
    """The tags of one image of a file."""

    def __init__(self, values: _Values, start: int) -> None:
        self._values = values
        word, entry, head = ("Q", 20, 8) if values.is_big else ("I", 12, 2)
        (count,) = values.unpack("Q" if values.is_big else "H", start)
        if not 0 < count <= MAX_TAGS:
            raise NotHeightsError
        self._fields: dict[int, _Field] = {}
        for index in range(count):
            place = start + head + index * entry
            tag, kind, size = values.unpack(f"HH{word}", place)
            # The types of the tags used: the others are left out
            if kind in TIFF_TYPES:
                inline = entry - 4 - struct.calcsize(word)
                place += 4 + struct.calcsize(word)
                if struct.calcsize(f"<{TIFF_TYPES[kind]}") * size > inline:
                    (place,) = values.unpack(word, place)
                self._fields[tag] = _Field(TIFF_TYPES[kind], size, place)
        (self.next,) = values.unpack(word, start + head + count * entry)

    def has(self, tag: int) -> bool:
        return tag in self._fields

    def numbers(self, tag: int) -> tuple[float, ...]:
        """All the values of a tag, which has few of them."""
        field = self._field(tag)
        if field.count > MAX_TAG_VALUES or field.kind == "s":
            raise NotHeightsError
        return self._values.of(field, 0, field.count)

    def integer(self, tag: int, default: int | None = None) -> int:
        if default is not None and not self.has(tag):
            return default
        field = self._field(tag)
        return self.integers(tag, 0, 1, field.count)[0]

    def text(self, tag: int) -> bytes:
        field = self._field(tag)
        if field.kind != "s" or field.count > MAX_TAG_VALUES:
            raise NotHeightsError
        return self._values.bytes(field.place, field.count)

    def integers(self, tag: int, first: int, count: int, total: int) -> tuple[int, ...]:
        """Some values of a tag, which must have a total of them."""
        field = self._field(tag)
        if field.count != total or field.kind not in "BHIQ":
            raise NotHeightsError
        return tuple(map(int, self._values.of(field, first, count)))

    def _field(self, tag: int) -> _Field:
        if tag not in self._fields:
            raise NotHeightsError
        return self._fields[tag]


class _Level:
    """The heights of a file at one size, in tiles."""

    def __init__(self, directory: _Directory) -> None:
        self._directory = directory
        self.columns, self.rows = directory.integer(TIFF_COLUMNS), directory.integer(TIFF_ROWS)
        self.tile_columns = directory.integer(TIFF_TILE_COLUMNS)
        self.tile_rows = directory.integer(TIFF_TILE_ROWS)
        self.bits = directory.integer(TIFF_BITS)
        self.compression = directory.integer(TIFF_COMPRESSION)
        self.predictor = directory.integer(TIFF_PREDICTOR, 1)
        if (
            min(self.columns, self.rows, self.tile_columns, self.tile_rows) < 1
            or max(self.tile_columns, self.tile_rows) > MAX_TILE_SIDE
            or self.bits not in (32, 64)
            or self.compression not in COMPRESSIONS
            or self.predictor not in PREDICTORS
            or directory.integer(TIFF_BANDS, 1) != 1
            or directory.integer(TIFF_SAMPLE_FORMAT, 1) != FLOATING_POINT
        ):
            raise NotHeightsError
        self.across = math.ceil(self.columns / self.tile_columns)
        self.down = math.ceil(self.rows / self.tile_rows)

    @property
    def largest_tile(self) -> int:
        """More bytes than a tile takes: compressing noise makes it larger."""
        return self.tile_columns * self.tile_rows * self.bits // 4 + BLOCK_BYTES

    def tiles(self, tag: int, row: int, first: int, count: int) -> tuple[int, ...]:
        """The places or the sizes of some tiles of a row."""
        total = self.across * self.down
        return self._directory.integers(tag, row * self.across + first, count, total)

    @property
    def decoding(self) -> list[_Tag]:
        """The tags telling how to read its tiles: as (tag, type, values)."""
        tags: list[_Tag] = [
            (TIFF_BITS, TIFF_SHORT, [self.bits]),
            (TIFF_COMPRESSION, TIFF_SHORT, [self.compression]),
            (TIFF_COLORS, TIFF_SHORT, [BLACK_IS_ZERO]),
            (TIFF_BANDS, TIFF_SHORT, [1]),
            (TIFF_PREDICTOR, TIFF_SHORT, [self.predictor]),
            (TIFF_TILE_COLUMNS, TIFF_LONG, [self.tile_columns]),
            (TIFF_TILE_ROWS, TIFF_LONG, [self.tile_rows]),
            (TIFF_SAMPLE_FORMAT, TIFF_SHORT, [FLOATING_POINT]),
        ]
        if self._directory.has(TIFF_NO_DATA):
            tags.append((TIFF_NO_DATA, TIFF_TEXT, self._directory.text(TIFF_NO_DATA)))
        if self._directory.has(TIFF_LERC):
            parameters = self._directory.integers(TIFF_LERC, 0, 2, 2)
            if max(parameters) > LARGEST_LONG:
                raise NotHeightsError
            tags.append((TIFF_LERC, TIFF_LONG, parameters))
        return tags


def _small_tiff(order: str, tags: list[_Tag]) -> bytes:
    """A TIFF of one image without its tiles: they come after."""
    start = 8
    after = start + 2 + 12 * len(tags) + 4
    entries, values = b"", b""
    for tag, kind, content in sorted(tags, key=lambda item: item[0]):
        count = len(content)
        packed = (
            content
            if isinstance(content, bytes)
            else struct.pack(f"{order}{count}{TIFF_TYPES[kind]}", *content)
        )
        place = packed.ljust(4, b"\0")
        if len(place) > struct.calcsize("<I"):
            place = struct.pack(f"{order}I", after + len(values))
            values += packed + bytes(len(packed) % 2)
        entries += struct.pack(f"{order}HHI", tag, kind, count) + place
    signature = b"II" if order == "<" else b"MM"
    head = struct.pack(f"{order}HIH", TIFF_VERSION, start, len(tags))
    return signature + head + entries + bytes(4) + values


@dataclass(frozen=True)
class Part:
    """Some bytes of a file, to ask at once."""

    start: int
    length: int


def _joined(pieces: list[Part]) -> list[Part]:
    """The parts holding pieces of a file, the ones near each other together."""
    parts: list[Part] = []
    for piece in sorted(pieces, key=lambda piece: piece.start):
        if parts:
            last = parts[-1]
            end = max(last.start + last.length, piece.start + piece.length)
            gap = piece.start - last.start - last.length
            if gap <= MAX_GAP_BYTES and end - last.start <= PART_BYTES:
                parts[-1] = Part(last.start, end - last.start)
                continue
        parts.append(piece)
    return parts


@dataclass(frozen=True)
class Window:
    """Some neighbouring tiles of a file, to download and read together."""

    order: str
    decoding: list[_Tag]
    # Of all its pixels, the ones past the sides of the file included
    columns: int
    rows: int
    # Of its pixels inside the file
    inside: tuple[int, int]  # rows, columns
    corner: tuple[float, float]  # the north-west one
    pixel: tuple[float, float]
    tiles: list[Part]  # row by row, without any byte where there is no height
    parts: list[Part]

    def heights(self, bodies: list[bytes]) -> tuple[Heights, Bounds]:
        """The heights from the bytes of its parts, and where they are."""
        if [len(body) for body in bodies] != [part.length for part in self.parts]:
            raise NotHeightsError
        held = dict.fromkeys(self.tiles, b"")
        for part, body in zip(self.parts, bodies, strict=True):
            for tile in self.tiles:
                start = tile.start - part.start
                if tile.length and 0 <= start <= part.length - tile.length:
                    held[tile] = body[start : start + tile.length]
        data = [held[tile] for tile in self.tiles]
        tiff = self._tiff([0] * len(data))
        ends = np.cumsum([len(tiff), *map(len, data)]).tolist()
        # Nowhere when there is no byte: the tile is then left out
        starts = [end if tile else 0 for end, tile in zip(ends[:-1], data, strict=True)]
        pixels, _ = decode_tiff(self._tiff(starts) + b"".join(data), self.rows, self.columns)
        rows, columns = self.inside
        (left, top), (width, height) = self.corner, self.pixel
        bounds = (left, top - rows * height, left + columns * width, top)
        return pixels[:rows, :columns], bounds

    def _tiff(self, starts: list[int]) -> bytes:
        placed: list[_Tag] = [
            (TIFF_COLUMNS, TIFF_LONG, [self.columns]),
            (TIFF_ROWS, TIFF_LONG, [self.rows]),
            (TIFF_TILE_STARTS, TIFF_LONG, starts),
            (TIFF_TILE_SIZES, TIFF_LONG, [tile.length for tile in self.tiles]),
            # OpenGeode refuses a file without them
            (TIFF_PIXEL_SIZE, TIFF_DOUBLE, [*self.pixel, 0.0]),
            (TIFF_TIE_POINT, TIFF_DOUBLE, [0.0, 0.0, 0.0, *self.corner, 0.0]),
        ]
        return _small_tiff(self.order, [*self.decoding, *placed])


class Copies(Enum):
    """Where the heights of the smaller copies of a file are.

    The files do not tell it: it depends on the program which made them, and is measured by
    comparing the copies with the whole size.
    """

    # Means of pixels, the copy having the sides of the file
    MEANS = auto()
    # Means of 2, 4, 8... pixels: the last one may go past the side of the file
    MEANS_OF_WHOLE_PIXELS = auto()
    # The first of the pixels each one replaces, its north-west corner instead of its centre
    FIRST_PIXELS = auto()


class Cog:
    """A cloud-optimised GeoTIFF: its directories are read at once, its tiles when needed."""

    def __init__(self, read: Read, copies: Copies = Copies.MEANS) -> None:
        self._copies = copies
        self._values = _Values(read)
        word, place = ("Q", 8) if self._values.is_big else ("I", 4)
        (start,) = self._values.unpack(word, place)
        starts: set[int] = set()
        levels = []
        while start:
            if start in starts or len(starts) == MAX_DIRECTORIES:
                raise NotHeightsError
            starts.add(start)
            directory = _Directory(self._values, start)
            kind = directory.integer(TIFF_KIND, 0)
            if len(starts) == 1:
                if kind & (REDUCED | MASK):
                    raise NotHeightsError
                self._place(directory)
            # Another image, or a mask, is not the same heights
            if len(starts) == 1 or kind == REDUCED:
                levels.append(_Level(directory))
            start = directory.next
        if not levels:
            raise NotHeightsError
        self._levels = levels

    def _place(self, directory: _Directory) -> None:
        width, height, *_ = (*directory.numbers(TIFF_PIXEL_SIZE), 0.0, 0.0)
        tie = directory.numbers(TIFF_TIE_POINT)
        if len(tie) != len(("column", "row", "level", "x", "y", "z")):
            raise NotHeightsError
        column, row, _, x, y, _ = tie
        left, top = x - column * width, y + row * height
        columns, rows = directory.integer(TIFF_COLUMNS), directory.integer(TIFF_ROWS)
        right, bottom = left + columns * width, top - rows * height
        self.bounds: Bounds = (left, bottom, right, top)
        sides = right - left, top - bottom
        if not all(map(math.isfinite, (left, top, *sides))) or min(width, height, *sides) <= 0:
            raise NotHeightsError
        # As (key, place, count, value) after a first one about them all
        keys = directory.numbers(TIFF_GEO_KEYS)
        about = {
            keys[index]: keys[index + 3]
            for index in range(4, len(keys) - 3, 4)
            if not keys[index + 1]
        }
        if about.get(GEO_RASTER, PIXEL_IS_AREA) != PIXEL_IS_AREA:
            raise NotHeightsError
        geographic = about.get(GEO_MODEL) == GEOGRAPHIC_MODEL
        code = about.get(GEO_GEOGRAPHIC_CRS if geographic else GEO_PROJECTED_CRS)
        # The EPSG code of its CRS, None when it does not give it
        self.crs_code = None if code in (None, USER_DEFINED) else str(code)

    @property
    def pixel(self) -> tuple[float, float]:
        """The width and the height of its smallest pixels, in its CRS."""
        return self._pixel(self._levels[0])

    def _pixel(self, level: _Level) -> tuple[float, float]:
        left, bottom, right, top = self.bounds
        whole = self._levels[0]
        width, height = (right - left) / level.columns, (top - bottom) / level.rows
        if self._copies == Copies.MEANS_OF_WHOLE_PIXELS:
            # The power of two nearest to the ratio of the sizes
            width = (right - left) / whole.columns * 2.0 ** _halvings(whole.columns, level.columns)
            height = (top - bottom) / whole.rows * 2.0 ** _halvings(whole.rows, level.rows)
        return width, height

    def _corner(self, level: _Level) -> tuple[float, float]:
        """The north-west corner of a level whose heights are at the centres of its pixels."""
        left, _, _, top = self.bounds
        if self._copies != Copies.FIRST_PIXELS:
            return left, top
        (width, height), (whole_width, whole_height) = self._pixel(level), self.pixel
        return left - (width - whole_width) / 2, top + (height - whole_height) / 2

    def window(self, area: Bounds, halvings: int) -> Window:
        """The tiles with the heights around the positions of an area inside the file.

        From its coarsest level not halved more times than asked. The sizes are rounded: a level
        halved three times may have pixels 8.003 times as wide.
        """
        whole = self._levels[0]
        fine = [
            level for level in self._levels if _halvings(whole.columns, level.columns) <= halvings
        ]
        level = min(fine, key=lambda level: level.columns)
        width, height = self._pixel(level)
        left, top = self._corner(level)
        # Without a last pixel mostly past the side: its height is the one of its part inside
        level_columns = min(level.columns, max(1, round((self.bounds[2] - left) / width)))
        level_rows = min(level.rows, max(1, round((top - self.bounds[1]) / height)))
        # With a pixel more on each side: heights are found between the centres of the pixels
        first_column, last_column = _tiles(
            (area[0] - left) / width, (area[2] - left) / width, level_columns, level.tile_columns
        )
        first_row, last_row = _tiles(
            (top - area[3]) / height, (top - area[1]) / height, level_rows, level.tile_rows
        )
        across, down = last_column - first_column + 1, last_row - first_row + 1
        columns, rows = across * level.tile_columns, down * level.tile_rows
        if across * down > MAX_WINDOW_TILES or columns * rows > MAX_WINDOW_PIXELS:
            raise NotHeightsError
        starts, sizes = (
            [
                value
                for row in range(first_row, last_row + 1)
                for value in level.tiles(tag, row, first_column, across)
            ]
            for tag in (TIFF_TILE_STARTS, TIFF_TILE_SIZES)
        )
        if max(sizes) > level.largest_tile or sum(sizes) > MAX_WINDOW_BYTES:
            raise NotHeightsError
        tiles = [
            Part(start, size) if start else Part(0, 0)
            for start, size in zip(starts, sizes, strict=True)
        ]
        skipped_columns = first_column * level.tile_columns
        skipped_rows = first_row * level.tile_rows
        return Window(
            order=self._values.order,
            decoding=level.decoding,
            columns=columns,
            rows=rows,
            inside=(
                min(rows, level_rows - skipped_rows),
                min(columns, level_columns - skipped_columns),
            ),
            corner=(left + skipped_columns * width, top - skipped_rows * height),
            pixel=(width, height),
            tiles=tiles,
            parts=_joined([tile for tile in tiles if tile.length]),
        )


def _halvings(whole: int, size: int) -> int:
    """How many times the size of a level is half the whole one."""
    return round(math.log2(whole / size))


def _tiles(first: float, last: float, pixels: int, side: int) -> tuple[int, int]:
    """The first and the last tile with the pixels around some positions, in pixels."""
    start = int(min(max(first - 1, 0), pixels - 1))
    end = int(min(max(last + 1, 0), pixels - 1))
    return start // side, end // side
