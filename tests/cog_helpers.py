from __future__ import annotations

# Standard library imports
import functools
import json
import math
import re
import struct
import threading
import urllib.parse
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap import topography_providers
from opengeodeweb_back.basemap.topography_cog import Copies
from tests.topography_helpers import OwnGrid, http_error

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import numpy.typing as npt

    from tests.topography_helpers import Ground, Heights

NO_COMPRESSION, LZW, DEFLATE, LERC = 1, 5, 8, 34887
TYPE_CODES = {"s": 2, "H": 3, "I": 4, "d": 12, "Q": 16}
# Written by GDAL around each tile: its size, and its last bytes again
AROUND_A_TILE = 8


def lzw(data: bytes) -> bytes:
    """Valid LZW, as long for any data of a length: the table is cleared before it is used."""
    literals = np.frombuffer(data, np.uint8).astype(np.uint16)
    run = 250
    clears = np.full((math.ceil(len(data) / run), 1), 256, np.uint16)
    padded = np.zeros(clears.size * run, np.uint16)
    padded[: literals.size] = literals
    codes = np.hstack((clears, padded.reshape(-1, run))).ravel()
    codes = np.append(codes[: literals.size + clears.size], np.uint16(257))
    bits = (codes[:, None] >> np.arange(8, -1, -1)) & 1
    return np.packbits(bits.astype(np.uint8).ravel()).tobytes()


def lerc(values: Heights, size: tuple[int, int] | None = None) -> bytes:
    """Floats written as they are in a LERC blob, which may announce another size."""
    rows, columns = size or values.shape
    data = values.astype("<f4").tobytes()
    limits = struct.pack("<3d", 0.0, values.min(), values.max())
    mask_and_flag = struct.pack("<iB", 0, 1)
    length = 6 + 4 * 7 + len(limits) + len(mask_and_flag) + len(data)
    about = struct.pack("<7i", 2, rows, columns, rows * columns, 8, length, 6)
    return b"Lerc2 " + about + limits + mask_and_flag + data


def predicted(values: Heights) -> bytes:
    """The floating point predictor: the bytes of a row by weight, then their differences."""
    rows, columns = values.shape
    width = values.dtype.itemsize
    weights = values.astype(f">f{width}").tobytes()
    planes = np.frombuffer(weights, np.uint8).reshape(rows, columns, width)
    flat = planes.transpose(0, 2, 1).reshape(rows, columns * width)
    return np.diff(flat, axis=1, prepend=np.zeros((rows, 1), np.uint8)).astype(np.uint8).tobytes()


@dataclass
class VirtualCog:
    """A cloud-optimised GeoTIFF of any size, whose tiles are only written when they are read."""

    ground: Ground  # in the CRS of the file
    corner: tuple[float, float]  # the north-west one
    pixel: float
    columns: int
    rows: int
    side: int = 256
    compression: int = LZW
    predictor: int = 1
    bits: int = 32
    big: bool = True
    order: Literal["<", ">"] = "<"
    nodata: str | None = "-9999"
    epsg: int | None = None
    copies: Copies = Copies.MEANS
    # Indexes of the tiles of the whole size left out
    empty: Sequence[int] = ()
    # Replaces the values of tags of every directory: as (type, values)
    changed: dict[int, tuple[str, Sequence[float]]] = field(default_factory=dict)
    # Replaces the address of the directory after each one
    next_directory: Callable[[int, list[int]], int] | None = None
    change_tile: Callable[[bytes], bytes] = lambda tile: tile
    # The levels of the tiles read, 0 for the whole size
    levels_read: set[int] = field(default_factory=set)

    @functools.cached_property
    def sizes(self) -> list[tuple[int, int]]:
        """The columns and the rows of each level."""
        sizes = [(self.columns, self.rows)]
        while max(sizes[-1]) > self.side:
            # The real files: rounded down when the copies have the sides of the file
            rounded = math.floor if self.copies == Copies.MEANS else math.ceil
            sizes.append((rounded(sizes[-1][0] / 2), rounded(sizes[-1][1] / 2)))
        return sizes

    def tiles_across(self, level: int) -> tuple[int, int]:
        columns, rows = self.sizes[level]
        return math.ceil(columns / self.side), math.ceil(rows / self.side)

    def encoded(self, values: Heights) -> bytes:
        typed = values.astype(f"{self.order}f{self.bits // 8}")
        if self.compression == LERC:
            return lerc(typed)
        data = predicted(typed) if self.predictor == 3 else typed.tobytes()
        if self.compression == LZW:
            return lzw(data)
        return zlib.compress(data, 0) if self.compression == DEFLATE else data

    @functools.cached_property
    def tile_size(self) -> int:
        """The same for every tile: the compressions above do not depend on the heights."""
        return len(self.encoded(np.arange(self.side**2, dtype=float).reshape(self.side, -1)))

    def tile(self, level: int, index: int) -> bytes:
        self.levels_read.add(level)
        across, _ = self.tiles_across(level)
        columns, rows = self.sizes[level]
        left, top = index % across * self.side, index // across * self.side
        xs = self.corner[0] + self._centres(level, left, self.columns, columns) * self.pixel
        ys = self.corner[1] - self._centres(level, top, self.rows, rows) * self.pixel
        return self.change_tile(self.encoded(self.ground(xs, ys)))

    def _centres(self, level: int, first: int, whole: int, size: int) -> Heights:
        """Where the heights of the pixels of a tile are, in pixels of the whole size."""
        indexes: Heights = first + np.arange(self.side, dtype=float)
        centres: Heights = (indexes + 0.5) * whole / size
        if self.copies == Copies.MEANS_OF_WHOLE_PIXELS:
            starts = indexes * 2**level
            # The last pixel may be past the side: only its part inside has heights
            centres = (starts + np.maximum(starts, np.minimum(starts + 2**level, whole))) / 2
        elif self.copies == Copies.FIRST_PIXELS:
            centres = indexes * whole / size + 0.5
        return centres

    def _directory(self, level: int, start: int, first_tile: int) -> tuple[bytes, int]:
        """A directory without the address of the next one, and where that address goes."""
        across, down = self.tiles_across(level)
        columns, rows = self.sizes[level]
        stride = self.tile_size + AROUND_A_TILE
        starts = first_tile + np.arange(across * down, dtype=np.int64) * stride
        sizes = np.full(across * down, self.tile_size, np.int64)
        if level == 0 and len(self.empty):
            starts[list(self.empty)] = sizes[list(self.empty)] = 0
        word = "Q" if self.big else "I"
        tags: dict[int, tuple[str, Sequence[float] | npt.NDArray[np.generic] | bytes]] = {
            256: ("I", [columns]),
            257: ("I", [rows]),
            258: ("H", [self.bits]),
            259: ("H", [self.compression]),
            262: ("H", [1]),
            277: ("H", [1]),
            284: ("H", [1]),
            322: ("H", [self.side]),
            323: ("H", [self.side]),
            324: (word, starts),
            325: ("I", sizes),
            339: ("H", [3]),
        }
        if self.compression == LERC:
            tags[50674] = ("I", [2, 0])
        else:
            tags[317] = ("H", [self.predictor])
        if level:
            tags[254] = ("I", [1])
        else:
            tags[33550] = ("d", [self.pixel, self.pixel, 0.0])
            tags[33922] = ("d", [0.0, 0.0, 0.0, *self.corner, 0.0])
            keys = [(1024, 2 if self.epsg == 4269 else 1), (1025, 1)]
            if self.epsg is not None:
                keys.append((2048 if self.epsg == 4269 else 3072, self.epsg))
            numbers = [number for key, value in keys for number in (key, 0, 1, value)]
            tags[34735] = ("H", [1, 1, 0, len(keys), *numbers])
        if self.nodata is not None:
            tags[42113] = ("s", self.nodata.encode() + b"\0")
        tags |= self.changed
        inline = 8 if self.big else 4
        entries, values = b"", b""
        after = start + (8 if self.big else 2) + (20 if self.big else 12) * len(tags) + inline
        for tag, (kind, content) in sorted(tags.items()):
            packed = (
                content
                if isinstance(content, bytes)
                else np.asarray(content).astype(np.dtype(kind).newbyteorder(self.order)).tobytes()
            )
            place = packed.ljust(inline, b"\0")
            if len(packed) > inline:
                place = struct.pack(self.order + word, after + len(values))
                values += packed
            entries += struct.pack(f"{self.order}HH{word}", tag, TYPE_CODES[kind], len(content))
            entries += place
        count = struct.pack(self.order + ("Q" if self.big else "H"), len(tags))
        return count + entries + bytes(inline) + values, start + len(count) + len(entries)

    def _head(self, first_tiles: list[int]) -> bytes:
        word = "Q" if self.big else "I"
        version = (43, 8, 0) if self.big else (42,)
        head = struct.pack(f"{self.order}{len(version)}H", *version)
        start = 2 + len(head) + struct.calcsize(word)
        body = bytearray((b"II" if self.order == "<" else b"MM") + head)
        body += struct.pack(self.order + word, start)
        starts, links = [], []
        for level, first in enumerate(first_tiles):
            starts.append(len(body))
            directory, link = self._directory(level, len(body), first)
            links.append(link)
            body += directory
        following = [*starts[1:], 0]
        for index, link in enumerate(links):
            after = following[index]
            if self.next_directory is not None:
                after = self.next_directory(index, starts)
            struct.pack_into(self.order + word, body, link, after)
        return bytes(body)

    @functools.cached_property
    def layout(self) -> tuple[bytes, list[int], int]:
        """The directories, the first tile of each level, and the size of the file."""
        counts = [math.prod(self.tiles_across(level)) for level in range(len(self.sizes))]
        end = len(self._head([0] * len(counts))) + AROUND_A_TILE
        stride = self.tile_size + AROUND_A_TILE
        firsts = [0] * len(counts)
        # The coarsest first, as GDAL writes them
        for level in reversed(range(len(counts))):
            firsts[level] = end
            end += counts[level] * stride
        return self._head(firsts), firsts, end

    def read(self, start: int, length: int) -> bytes:
        """What a server answers for a range."""
        head, firsts, size = self.layout
        if start >= size:
            raise http_error(416)
        end = min(start + length, size)
        body = bytearray(end - start)
        known = head[start:end]
        body[: len(known)] = known
        stride = self.tile_size + AROUND_A_TILE
        for level, first in enumerate(firsts):
            last = first + math.prod(self.tiles_across(level)) * stride
            if end <= first or start >= last:
                continue
            for index in range(
                max(0, (start - first) // stride), min(last - first, end - first - 1) // stride + 1
            ):
                place = first + index * stride - start
                if first + index * stride >= last or place + self.tile_size <= 0:
                    continue
                # Only the directories are read there
                if place >= 0 and place + self.tile_size > end - start:
                    continue
                tile = self.tile(level, index)[max(0, -place) :]
                place = max(0, place)
                body[place : place + len(tile)] = tile
        return bytes(body[: end - start])


AUSTRIA, SWITZERLAND, WALES = "bev_als_dtm", "swissalti3d", "wales_lidar_dtm"
LUXEMBOURG, NEW_ZEALAND, UNITED_STATES = "act_lidar_2024", "linz_dem_1m", "usgs_3dep"
NZ_ROWS = [first + second for first in "ABC" for second in "ABCDEFGHJKLMNPQRSTUVWXYZ"]

COG_SERVICES = [
    OwnGrid(
        AUSTRIA,
        (12.75, 47.1),
        topography_providers.ETRS89_LAEA,
        "https://data.bev.gv.at/download/ALS/DTM/20240915/",
        [],
    ),
    OwnGrid(
        SWITZERLAND,
        (7.45, 46.95),
        topography_providers.LV95,
        "https://data.geo.admin.ch/ch.swisstopo.swissalti3d/",
        [],
    ),
    OwnGrid(
        WALES,
        (-4.0763, 53.0685),
        topography_providers.BRITISH_GRID,
        "https://dmwproductionblob.blob.core.windows.net/cogs/lidar/wales_dtm_32bit_cog.tif",
        [],
    ),
    OwnGrid(
        LUXEMBOURG,
        (6.1, 49.8),
        topography_providers.LUREF,
        "https://download.data.public.lu/resources/bd-l-lidar2024-releve-3d-du-territoire-"
        "luxembourgeois/20241223-093912/MNT_Lidar2024.tif",
        [],
    ),
    OwnGrid(
        NEW_ZEALAND,
        (174.77, -41.29),
        topography_providers.NZTM,
        "https://nz-elevation.s3.ap-southeast-2.amazonaws.com/new-zealand/new-zealand/dem_1m/2193/",
        [],
    ),
    OwnGrid(
        UNITED_STATES,
        (-105.3, 39.9),
        topography_providers.NAD83,
        "https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/13/TIFF/current/",
        [],
        rise=1_000.0,
    ),
]


def cog_service(source: str) -> OwnGrid:
    return next(service for service in COG_SERVICES if service.source == source)


def _numbers(pattern: str, name: str) -> list[int] | None:
    found = re.fullmatch(pattern, name)
    return None if found is None else [int(number) for number in found.groups()]


def file_of(service: OwnGrid, url: str, ground: Ground) -> VirtualCog | None:
    """The file of an address, laid out as the real one, None when there is no such file."""
    assert url.startswith(service.address)
    name = url.removeprefix(service.address)
    match service.source:
        case "bev_als_dtm":
            place = _numbers(r"ALS_DTM_CRS3035RES50000mN(\d{7})E(\d{7})\.tif", name)
            assert place is not None
            north, east = place
            assert north % 50_000 == east % 50_000 == 0
            # A pixel more than 50 km, the first ones centred on the side
            corner = (east - 0.5, north + 50_000.5)
            return VirtualCog(
                ground, corner, 1.0, 50_001, 50_001, epsg=3035, copies=Copies.MEANS_OF_WHOLE_PIXELS
            )
        case "swissalti3d":
            item = r"swissalti3d_(\d{4})_(\d{4})-(\d{4})"
            place = _numbers(f"{item}/{item}_2_2056_5728\\.tif", name)
            assert place is not None
            assert place[:3] == place[3:]
            _, column, row = place[:3]
            corner = (column * 1_000.0, (row + 1) * 1_000.0)
            return VirtualCog(
                ground,
                corner,
                2.0,
                500,
                500,
                side=128,
                big=False,
                epsg=2056,
                copies=Copies.FIRST_PIXELS,
            )
        case "wales_lidar_dtm":
            assert not name
            corner = (164_993.0, 397_000.0)
            return VirtualCog(
                ground,
                corner,
                1.0,
                191_007,
                233_000,
                compression=DEFLATE,
                epsg=27700,
                copies=Copies.FIRST_PIXELS,
            )
        case "act_lidar_2024":
            assert not name
            corner = (48_880.5, 138_809.0)
            return VirtualCog(ground, corner, 0.5, 114_617, 163_687, side=128, bits=64)
        case "linz_dem_1m":
            sheet = re.fullmatch(r"([A-C][A-Z])(\d\d)\.tiff", name)
            assert sheet is not None
            row = NZ_ROWS.index(sheet[1]) - NZ_ROWS.index("AS")
            corner = (988_000.0 + 24_000 * int(sheet[2]), 6_234_000.0 - 36_000 * row)
            return VirtualCog(
                ground, corner, 1.0, 24_000, 36_000, side=512, compression=LERC, epsg=2193
            )
        case _:
            place = _numbers(r"n(\d\d)w(\d{3})/USGS_13_n(\d\d)w(\d{3})\.tif", name)
            assert place is not None
            assert place[:2] == place[2:]
            # Six pixels more on each side
            corner = (-place[1] - 6 / 10_800, place[0] + 6 / 10_800)
            return VirtualCog(
                ground,
                corner,
                1 / 10_800,
                10_812,
                10_812,
                side=512,
                predictor=3,
                big=False,
                nodata="-999999",
                epsg=4269,
            )


@dataclass
class FileServer:
    """The files of a service, answering ranges of them only."""

    service: OwnGrid
    ground: Ground
    # Changes the file of an address, or takes it away
    change: Callable[[str, VirtualCog], VirtualCog | None] = lambda _url, file: file
    # The years of the Swiss list, for a column and a row of files
    years: Callable[[int, int], Sequence[int]] = lambda _column, _row: (2019, 2025)
    asked: list[tuple[str, int, int]] = field(default_factory=list)
    lists: list[str] = field(default_factory=list)
    files: dict[str, VirtualCog | None] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get_range(self, url: str, start: int, length: int) -> bytes:
        with self._lock:
            self.asked.append((url, start, length))
            if url not in self.files:
                file = file_of(self.service, url, self.ground)
                self.files[url] = None if file is None else self.change(url, file)
            answering = self.files[url]
        if answering is None:
            raise http_error(404)
        return answering.read(start, length)

    def get(self, url: str) -> bytes:
        """The Swiss list, the oldest first and by pages."""
        self.lists.append(url)
        parts = urllib.parse.urlsplit(url)
        address = "https://data.geo.admin.ch/api/stac/v1/collections/ch.swisstopo.swissalti3d/items"
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == address
        query = dict(urllib.parse.parse_qsl(parts.query))
        west, south, east, north = map(float, query["bbox"].split(","))
        assert 5.9 < west < east < 10.6
        assert 45.7 < south < north < 47.9
        # Some files more than asked, as around the tilted bounds
        centre_x, centre_y = 2_600_000, 1_200_000
        columns = range(
            int((centre_x + (west - 7.4386) * 76_000) // 1_000) - 2,
            int((centre_x + (east - 7.4386) * 76_500) // 1_000) + 3,
        )
        rows = range(
            int((centre_y + (south - 46.951) * 111_200) // 1_000) - 2,
            int((centre_y + (north - 46.951) * 111_200) // 1_000) + 3,
        )
        names = sorted(
            f"swissalti3d_{year}_{column}-{row}"
            for column in columns
            for row in rows
            for year in self.years(column, row)
        )
        first, size = int(query.get("cursor", "0")), int(query["limit"])
        answer: dict[str, object] = {
            "features": [{"id": name} for name in names[first : first + size]],
            "links": [{"rel": "self", "href": address}],
        }
        if first + size < len(names):
            following = urllib.parse.urlencode(query | {"cursor": str(first + size)})
            answer["links"] = [{"rel": "next", "href": f"{address}?{following}"}]
        return json.dumps(answer).encode()

    @property
    def largest_range(self) -> int:
        return max(length for _, _, length in self.asked)
