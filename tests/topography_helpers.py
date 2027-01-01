from __future__ import annotations

# Standard library imports
import dataclasses
import math
import shutil
import struct
import urllib.error
import urllib.parse
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from email.message import Message
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import numpy.typing as npt

# Local application imports
from opengeodeweb_back.basemap import (
    topography_providers,
    topography_services,
    topography_sources,
)
from opengeodeweb_back.basemap.basemap_files import cache_folder
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD
from opengeodeweb_back.basemap.topography_sources import (
    fetch_heights,
)
from opengeodeweb_back.crs.crs_functions import WEB_MERCATOR, convert_xy_corners

if TYPE_CHECKING:
    import opengeode_geosciences as og_geosciences

type Bounds = tuple[float, float, float, float]
type Heights = npt.NDArray[np.float64]
# Heights at Web Mercator coordinates: one x per column, one y per row
type Ground = Callable[[Heights, Heights], Heights]
IGN_HOST = "data.geopf.fr"
SECOND_HOST = "second.test"
IGN = "ign_rge_alti"
SECOND = "second"


def around(longitude: float, latitude: float, width: float, height: float) -> Bounds:
    """Web Mercator bounds of a size centred on a place."""
    x = EARTH_RADIUS * math.radians(longitude)
    y = EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))
    return (x - width / 2, y - height / 2, x + width / 2, y + height / 2)


def cell_size(bounds: Bounds, max_side: int) -> float:
    """The size of the cells of an area: a pixel of the map of the world in a tile of 256, divided
    by the nearest power of the square root of two."""
    largest = 2 * HALF_WORLD / 256
    wanted = max(bounds[2] - bounds[0], bounds[3] - bounds[1]) / max_side
    return float(largest / math.sqrt(2) ** round(2 * math.log2(largest / wanted)))


def on_cells(bounds: Bounds, max_side: int) -> Bounds:
    """About the same area, which gets exactly max_side cells on its longest side.

    Its sides are just inside the centres of its outermost cells: the area of these cells is the one
    of cells_of.
    """
    size = cell_size(bounds, max_side)
    lows, highs = np.array(bounds[:2]), np.array(bounds[2:])
    cells = np.round((highs - lows) / (highs - lows).max() * max_side)
    first = np.round((lows + highs) / 2 / size - cells / 2)
    x_min, y_min = ((first + 0.501) * size).tolist()
    x_max, y_max = ((first + cells - 0.501) * size).tolist()
    return (x_min, y_min, x_max, y_max)


def cells_of(area: Bounds, max_side: int) -> Bounds:
    """The sides of the cells of an area of on_cells."""
    border = 0.501 * cell_size(area, max_side)
    return (area[0] - border, area[1] - border, area[2] + border, area[3] + border)


def downloading(get: Callable[[str], bytes]) -> Callable[..., bytes]:
    """A download answered by a function, whose true answers must all be allowed."""

    def download(url: str, most: int, **_: float) -> bytes:
        body = get(url)
        assert len(body) <= most
        return body

    return download


def reading(get_range: Callable[[str, int, int], bytes]) -> Callable[..., bytes]:
    """A download of the parts of files answered by a function."""

    def download_range(url: str, start: int, length: int, **_: float) -> bytes:
        return get_range(url, start, length)

    return download_range


def forget_heights() -> None:
    """Removes the heights kept on the computer: they are asked again."""
    shutil.rmtree(cache_folder(), ignore_errors=True)


def fetch_either(bounds: Bounds, max_side: int) -> topography_sources.HeightGrid:
    return fetch_heights(bounds, max_side, [IGN, SECOND])


# 50 x 100 cells
CHAMONIX = on_cells(around(6.87, 45.92, 10_000.0, 5_000.0), 100)


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.test", code, "", Message(), None)


def flat(height: float) -> Ground:
    return lambda xs, ys: np.full((ys.size, xs.size), height)


def sloping_from(bounds: Bounds) -> Ground:
    """Heights rising eastward and, ten times more, northward from the south-west corner."""
    return lambda xs, ys: (xs - bounds[0]) / 64 + 10 * (ys[:, None] - bounds[1]) / 64


def cell_centres(grid: topography_sources.HeightGrid) -> tuple[Heights, Heights]:
    x_min, y_min, x_max, y_max = grid.bounds_3857
    rows, columns = grid.heights.shape
    xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
    ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
    return xs, ys


def second_provider() -> topography_services.CellsProvider:
    """Asked as the IGN, anywhere in the world."""
    ign = topography_providers.NATIONAL_PROVIDERS[0]
    assert isinstance(ign, topography_services.CellsProvider)
    return dataclasses.replace(
        ign,
        source=SECOND,
        name="Second",
        areas=((-180.0, -90.0, 180.0, 90.0),),
        attribution="Second credit",
        height_reference="Second reference",
        url=lambda *asked: ign.url(*asked).replace(IGN_HOST, SECOND_HOST),
    )


@dataclass
class FakeServers:
    """The IGN and a second provider: each answers a ground, or raises its error."""

    ign: Ground | Exception = field(default_factory=lambda: http_error(503))
    second: Ground | Exception = field(default_factory=lambda: http_error(503))
    hosts: list[str] = field(default_factory=list)
    queries: list[dict[str, str]] = field(default_factory=list)

    def get(self, url: str) -> bytes:
        parts = urllib.parse.urlparse(url)
        assert parts.scheme == "https"
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.hosts.append(parts.netloc)
        self.queries.append(query)
        answer = {IGN_HOST: self.ign, SECOND_HOST: self.second}[parts.netloc]
        if isinstance(answer, Exception):
            raise answer
        x_min, y_min, x_max, y_max = map(float, query["BBOX"].split(","))
        columns, rows = int(query["WIDTH"]), int(query["HEIGHT"])
        xs = x_min + (np.arange(columns) + 0.5) * (x_max - x_min) / columns
        ys = y_max - (np.arange(rows) + 0.5) * (y_max - y_min) / rows
        return answer(xs, ys).astype("<f4").tobytes()


def geotiff(
    heights: Heights,
    order: str = "<",
    empty: Collection[int] = (),
    nodata: str | None = None,
    bands: Sequence[int] = (32,),
) -> bytes:
    """A tiled GeoTIFF of floats of a number of bits, the same heights in each band.

    The empty tiles are left without data, as ArcGIS writes them.
    """
    side = 64
    rows, columns = heights.shape
    shape = (-(-rows // side) * side, -(-columns // side) * side, len(bands))
    padded = np.zeros(shape, f"{order}f{bands[0] // 8}")
    padded[:rows, :columns] = heights[:, :, None]
    tiles = [
        padded[top : top + side, left : left + side].tobytes()
        for top in range(0, shape[0], side)
        for left in range(0, shape[1], side)
    ]
    sizes = [0 if index in empty else len(tile) for index, tile in enumerate(tiles)]
    starts = [8 + sum(sizes[:index]) if size else 0 for index, size in enumerate(sizes)]
    # (tag, type, values): H is a short, I a long, d a double and s a text
    tags: list[tuple[int, str, Sequence[float] | bytes]] = [
        (256, "I", [columns]),
        (257, "I", [rows]),
        (258, "H", bands),
        (259, "H", [1]),  # not compressed
        (262, "H", [1]),
        (277, "H", [len(bands)]),
        (322, "I", [side]),
        (323, "I", [side]),
        (324, "I", starts),
        (325, "I", sizes),
        (339, "H", [3] * len(bands)),  # floating point
        (33550, "d", [10.0, 10.0, 0.0]),
        (33922, "d", [0.0, 0.0, 0.0, 500_000.0, 6_000_000.0, 0.0]),
    ]
    if nodata is not None:
        tags.append((42113, "s", nodata.encode() + b"\0"))
    body = b"".join(tile for tile, size in zip(tiles, sizes, strict=True) if size)
    directory = 8 + len(body)
    after = directory + 2 + 12 * len(tags) + 4
    entries, values = b"", b""
    for tag, kind, content in tags:
        count = len(content)
        packed = (
            content
            if isinstance(content, bytes)
            else struct.pack(f"{order}{count}{kind}", *content)
        )
        if len(packed) > 4:
            place = struct.pack(f"{order}I", after + len(values))
            values += packed
        else:
            place = packed.ljust(4, b"\0")
        tiff_type = {"s": 2, "H": 3, "I": 4, "d": 12}[kind]
        entries += struct.pack(f"{order}HHI", tag, tiff_type, count) + place
    signature = b"II*\0" if order == "<" else b"MM\0*"
    return (
        signature
        + struct.pack(f"{order}I", directory)
        + body
        + struct.pack(f"{order}H", len(tags))
        + entries
        + bytes(4)
        + values
    )


def located(body: bytes, corner: tuple[float, float], pixel: tuple[float, float]) -> bytes:
    """A body of geotiff with its north-west corner and the size of its pixels elsewhere."""
    order = "<" if body.startswith(b"II") else ">"
    for usual, changed in (
        ((10.0, 10.0, 0.0), (*pixel, 0.0)),
        ((0.0, 0.0, 0.0, 500_000.0, 6_000_000.0, 0.0), (0.0, 0.0, 0.0, *corner, 0.0)),
    ):
        packed = struct.pack(f"{order}{len(usual)}d", *usual)
        assert body.count(packed) == 1
        body = body.replace(packed, struct.pack(f"{order}{len(changed)}d", *changed))
    return body


def declaring(body: bytes, numbers: dict[int, int]) -> bytes:
    """A little-endian body of geotiff giving other numbers for some of its tags."""
    changed = bytearray(body)
    (start,) = struct.unpack_from("<I", body, 4)
    (count,) = struct.unpack_from("<H", body, start)
    places = {
        struct.unpack_from("<H", body, place)[0]: place
        for place in range(start + 2, start + 2 + 12 * count, 12)
    }
    for tag, number in numbers.items():
        struct.pack_into("<HII", changed, places[tag] + 2, 4, 1, number)
    return bytes(changed)


def placed(url: str, body: bytes) -> bytes:
    """A body of geotiff placed where the request asks."""
    (left, bottom, right, top), rows, columns = grid_asked(url)
    return located(body, (left, top), ((right - left) / columns, (top - bottom) / rows))


def arcgrid(
    heights: Heights,
    size: str = "cellsize 10.0",
    nodata: str = "",
    corner: str = "xllcorner 1.5\nyllcorner -2.0",
) -> bytes:
    rows, columns = heights.shape
    header = f"ncols {columns}\nnrows {rows}\n{corner}\n{size}\n{nodata}"
    lines = (" ".join(f"{height:.3f}" for height in row) for row in heights)
    return (header + "\n".join(lines) + "\n").encode()


def placed_arcgrid(
    url: str, heights: Heights, nodata: str = "", moved: tuple[float, float] = (0.0, 0.0)
) -> bytes:
    """An ArcGrid placed where the request asks, or some pixels away."""
    (left, bottom, right, top), rows, columns = grid_asked(url)
    width, height = (right - left) / columns, (top - bottom) / rows
    corner = f"xllcorner {left + moved[0] * width!r}\nyllcorner {bottom + moved[1] * height!r}"
    return arcgrid(heights, f"dx {width!r}\ndy {height!r}", nodata, corner)


XML_ERROR = (
    b'<?xml version="1.0"?><ServiceExceptionReport>msWCSGetCoverage()</ServiceExceptionReport>'
)
WCS = {"SERVICE": "WCS", "VERSION": "1.0.0", "REQUEST": "GetCoverage", "CRS": "EPSG:3857"}
IMAGE_SERVER = {
    "bboxSR": "3857",
    "imageSR": "3857",
    "format": "tiff",
    "pixelType": "F32",
    "interpolation": "RSP_BilinearInterpolation",
    "noData": "-9999",
    "noDataInterpretation": "esriNoDataMatchAny",
    "f": "image",
}


@dataclass(frozen=True)
class Service:
    """What a request to a national service must be, and a place it covers."""

    source: str
    place: tuple[float, float]
    address: str
    query: dict[str, str]
    # Cells asked around the 50 x 50 ones of the area
    border: int = 0
    # Asked per cell in each direction
    pixels: int = 2


SERVICES = [
    Service(
        "kartverket_nhm",
        (8.3, 61.6),
        "https://hoydedata.no/arcgis/rest/services/NHM_DTM_25833/ImageServer/exportImage",
        IMAGE_SERVER,
    ),
    Service(
        "ign_es_mdt",
        (-3.95, 40.78),
        "https://servicios.idee.es/wcs-inspire/mdt",
        WCS | {"COVERAGE": "Elevacion4258_5", "FORMAT": "ArcGrid"},
    ),
    Service(
        "ahn_dtm",
        (5.95, 52.07),
        "https://service.pdok.nl/rws/ahn/wcs/v1_0",
        WCS | {"COVERAGE": "dtm_05m", "FORMAT": "image/tiff"},
    ),
    Service(
        "ea_lidar_dtm",
        (-2.0, 53.4),
        "https://environment.data.gov.uk/spatialdata/"
        "lidar-composite-digital-terrain-model-dtm-1m/wcs",
        WCS
        | {
            "COVERAGE": "13787b9a-26a4-4775-8523-806d13af58fc:Lidar_Composite_Elevation_DTM_1m",
            "FORMAT": "image/tiff",
        },
        border=7,
    ),
    Service(
        "dhmv_dtm",
        (3.8, 50.8),
        "https://geo.api.vlaanderen.be/DHMV/wcs",
        WCS | {"COVERAGE": "DHMVII_DTM_1m", "FORMAT": "GeoTIFF"},
    ),
    Service(
        "cuzk_dmr5g",
        (15.74, 50.74),
        "https://ags.cuzk.cz/arcgis2/rest/services/dmr5g/ImageServer/exportImage",
        IMAGE_SERVER,
    ),
    Service(
        "maaamet_dtm",
        (26.9, 57.8),
        "https://teenus.maaamet.ee/ows/wcs-dtm",
        WCS | {"COVERAGE": "dtm-1", "FORMAT": "image/tiff"},
    ),
    Service(
        "gugik_nmt",
        (20.0, 49.3),
        "https://mapy.geoportal.gov.pl/wss/service/PZGIK/NMT/GRID1/WCS/"
        "DigitalTerrainModelFormatTIFF",
        WCS | {"COVERAGE": "DTM_PL-KRON86-NH_TIFF", "FORMAT": "image/tiff"},
        pixels=1,
    ),
    Service(
        "nrw_dgm",
        (8.5, 51.2),
        "https://www.wcs.nrw.de/geobasis/wcs_nw_dgm",
        WCS | {"COVERAGE": "nw_dgm", "FORMAT": "image/tiff"},
    ),
    Service(
        "brandenburg_dgm1",
        (13.9, 52.8),
        "https://inspire.brandenburg.de/services/el_dgm1_wcs",
        WCS | {"COVERAGE": "el_elevationgridcoverage", "FORMAT": "image/tiff"},
    ),
    Service(
        "mv_dgm",
        (13.4, 53.5),
        "https://www.geodaten-mv.de/dienste/dgm_wcs",
        WCS | {"COVERAGE": "mv_dgm", "FORMAT": "image/tiff"},
    ),
    Service(
        "ingv_tinitaly",
        (11.0, 44.1),
        "https://tinitaly.pi.ingv.it/TINItaly_1_1/wcs",
        WCS | {"COVERAGE": "TINItaly_1_1:tinitaly_dem", "FORMAT": "GeoTIFF"},
        border=7,
    ),
    Service(
        "nrcan_hrdem",
        (-73.59, 45.50),
        "https://datacube.services.geo.ca/ows/elevation",
        {
            "SERVICE": "WCS",
            "VERSION": "1.1.1",
            "REQUEST": "GetCoverage",
            "IDENTIFIER": "dtm",
            "FORMAT": "image/geotiff",
            "GRIDBASECRS": "urn:ogc:def:crs:EPSG::3857",
        },
    ),
]


def place_of(source: str, side: float = 4_000.0, cells: int = 50) -> Bounds:
    """An area of a source, its side about in metres on the ground, exactly in cells."""
    (longitude, latitude) = next(item.place for item in SERVICES if item.source == source)
    stretched = side / math.cos(math.radians(latitude))
    return on_cells(around(longitude, latitude, stretched, stretched), cells)


def grid_asked(url: str) -> tuple[Bounds, int, int]:
    """The bounds, the rows and the columns of a request of either protocol."""
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    if "BOUNDINGBOX" in query:
        # Between the centres of the outermost pixels
        *corners, crs = query["BOUNDINGBOX"].split(",")
        assert crs == query["GRIDBASECRS"]
        left, bottom, right, top = map(float, corners)
        across, down = map(float, query["GRIDOFFSETS"].split(","))
        return (
            (left - across / 2, bottom + down / 2, right + across / 2, top - down / 2),
            round((bottom - top) / down) + 1,
            round((right - left) / across) + 1,
        )
    x_min, y_min, x_max, y_max = map(float, (query.get("BBOX") or query["bbox"]).split(","))
    columns, rows = map(int, query["size"].split(",")) if "size" in query else (0, 0)
    return (
        (x_min, y_min, x_max, y_max),
        rows or int(query["HEIGHT"]),
        columns or int(query["WIDTH"]),
    )


type Answering = Callable[[Callable[[str], bytes]], list[str]]


def slope(rows: int, columns: int) -> Heights:
    """Different rows and columns, exact in float32 and in text."""
    return 100.0 + np.arange(rows)[:, None] * 2.0 + np.arange(columns) * 0.5


def heights_with(
    answering: Answering, gap: Callable[[Heights], None], source: str = "ahn_dtm"
) -> Heights:
    """The 50 x 50 heights of a source whose 100 x 100 pixels were changed by gap."""

    def answer(url: str) -> bytes:
        pixels = slope(*grid_asked(url)[1:])
        gap(pixels)
        return placed(url, geotiff(pixels))

    answering(answer)
    forget_heights()
    return fetch_heights(place_of(source), 50, [source]).heights


def missing_cells(heights: Heights) -> list[list[int]]:
    cells: list[list[int]] = np.argwhere(np.isnan(heights)).tolist()
    return cells


def seen(ground: Ground, url: str) -> Heights:
    """The heights of a ground at the pixels of a request."""
    (left, bottom, right, top), rows, columns = grid_asked(url)
    xs = left + (np.arange(columns) + 0.5) * (right - left) / columns
    ys = top - (np.arange(rows) + 0.5) * (top - bottom) / rows
    return ground(xs, ys)


def mercator(box: Bounds) -> Bounds:
    """The Web Mercator bounds of a box in degrees."""
    west, south, east, north = box
    return (*around(west, south, 0.0, 0.0)[:2], *around(east, north, 0.0, 0.0)[:2])


def inside(grid: topography_sources.HeightGrid, box: Bounds) -> npt.NDArray[np.bool_]:
    """Whether each cell is wholly in a box in degrees."""
    x_min, y_min, x_max, y_max = mercator(box)
    xs, ys = cell_centres(grid)
    half = (grid.bounds_3857[2] - grid.bounds_3857[0]) / xs.size / 2
    across = (xs - half >= x_min) & (xs + half <= x_max)
    down = (ys - half >= y_min) & (ys + half <= y_max)
    return np.logical_and.outer(down, across)


def ground_side(latitude: float, side: float) -> float:
    """The Web Mercator size of metres on the ground."""
    return side / math.cos(math.radians(latitude))


@dataclass(frozen=True)
class OwnGrid:
    """A service answering a grid in a CRS of its own."""

    source: str
    place: tuple[float, float]
    crs: og_geosciences.GeographicCoordinateSystemInfo
    address: str
    fixed: list[tuple[str, str]]
    # Heights rising by about 1 m for 100 m on the ground, in units of the CRS
    rise: float = 0.01


WCS_2 = [("SERVICE", "WCS"), ("VERSION", "2.0.1"), ("REQUEST", "GetCoverage")]
HESSE, WURTTEMBERG, AUSTRALIA = "he_dgm1", "bw_dgm1", "ga_lidar_5m"
OWN_GRIDS = [
    OwnGrid(
        HESSE,
        (8.457, 50.2317),
        topography_providers.UTM_32,
        "https://inspire-hessen.de/raster/dgm1/ows",
        [*WCS_2, ("FORMAT", "image/tiff")],
    ),
    OwnGrid(
        WURTTEMBERG,
        (8.0047, 47.874),
        topography_providers.UTM_32,
        "https://owsproxy.lgl-bw.de/owsproxy/wcs/WCS_INSP_BW_Hoehe_Coverage_DGM1",
        [*WCS_2, ("COVERAGEID", "EL.ElevationGridCoverage"), ("FORMAT", "image/tiff")],
    ),
    OwnGrid(
        AUSTRALIA,
        (152.959, -27.485),
        topography_providers.GDA94,
        "https://services.ga.gov.au/gis/services/DEM_LiDAR_5m_2025/MapServer/WCSServer",
        [
            ("SERVICE", "WCS"),
            ("VERSION", "1.0.0"),
            ("REQUEST", "GetCoverage"),
            ("COVERAGE", "1"),
            ("CRS", "EPSG:4283"),
            ("FORMAT", "GeoTIFF"),
        ],
        rise=1_000.0,
    ),
]
JAPAN = "gsi_dem"


def own_area(service: OwnGrid, side: float = 4_000.0, cells: int = 50) -> Bounds:
    """An area of a service, its side about in metres on the ground, exactly in cells."""
    longitude, latitude = service.place
    stretched = ground_side(latitude, side)
    return on_cells(around(longitude, latitude, stretched, stretched), cells)


def converted(service: OwnGrid, x: float, y: float) -> tuple[float, float]:
    """A Web Mercator position in the CRS of the service."""
    return convert_xy_corners((x, y, x, y), WEB_MERCATOR, service.crs)[0]


def plane_of(service: OwnGrid) -> Ground:
    """A linear slope in the CRS of the service: 500 m at its place, steeper northward."""
    x, y = converted(service, *around(*service.place, 0.0, 0.0)[:2])
    rise = service.rise
    return lambda xs, ys: 500.0 + rise * (xs - x) + 3 * rise * (ys[:, None] - y)


def plane_at(service: OwnGrid, grid: topography_sources.HeightGrid, row: int, column: int) -> float:
    xs, ys = cell_centres(grid)
    x, y = converted(service, xs[column], ys[row])
    return float(plane_of(service)(np.array([x]), np.array([y]))[0, 0])
