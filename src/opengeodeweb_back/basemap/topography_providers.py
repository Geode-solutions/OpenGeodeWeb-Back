from __future__ import annotations

# Standard library imports
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

# Third party imports
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back.basemap.topography_formats import (
    Heights,
    decode_arcgrid,
    decode_bil,
    decode_tiff,
)

# As in the registry of the geological maps: "to_check" until the licence was read
type Status = Literal["verified", "to_check"]
type Bounds = tuple[float, float, float, float]
# The address of the heights of some bounds, as a number of columns and rows
type Request = Callable[[Bounds, int, int], str]
# The heights of a body, as a number of rows and columns, the north row first, and their bounds
# when it gives them
type Decoder = Callable[[bytes, int, int], tuple[Heights, Bounds | None]]

UTM_32 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "25832", "ETRS89 / UTM zone 32N")
GDA94 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4283", "GDA94")


@dataclass(frozen=True, kw_only=True)
class Provider:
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


@dataclass(frozen=True)
class TileLayer:
    """Heights of one origin, as tiles of the Web Mercator grid of the maps."""

    name: str
    largest_zoom: int


@dataclass(frozen=True, kw_only=True)
class TileProvider(Provider):
    """A service of map tiles whose colors are heights, with several layers, the best first."""

    url: Callable[[str, int, int, int], str]  # of a layer, a zoom, a column and a row
    layers: tuple[TileLayer, ...]


type AnyProvider = CellsProvider | GridProvider | TileProvider


def _address(url: str, query: dict[str, str] | Sequence[tuple[str, str]]) -> str:
    return f"{url}?{urllib.parse.urlencode(query, safe=':/,()')}"


def _bbox(bounds: Bounds) -> str:
    return ",".join(str(value) for value in bounds)


def _wms(url: str, layer: str, image_format: str) -> Request:
    """WMS 1.3.0."""

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        query = {
            "SERVICE": "WMS",
            "VERSION": "1.3.0",
            "REQUEST": "GetMap",
            "LAYERS": layer,
            "STYLES": "normal",
            "CRS": "EPSG:3857",
            "BBOX": _bbox(bounds),
            "WIDTH": str(columns),
            "HEIGHT": str(rows),
            "FORMAT": image_format,
        }
        return _address(url, query)

    return request


def _wcs(
    url: str, coverage: str, coverage_format: str = "image/tiff", crs: str = "EPSG:3857"
) -> Request:
    """WCS 1.0.0."""

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        query = {
            "SERVICE": "WCS",
            "VERSION": "1.0.0",
            "REQUEST": "GetCoverage",
            "COVERAGE": coverage,
            "CRS": crs,
            "BBOX": _bbox(bounds),
            "WIDTH": str(columns),
            "HEIGHT": str(rows),
            "FORMAT": coverage_format,
        }
        return _address(url, query)

    return request


def _wcs_1_1(url: str, coverage: str) -> Request:
    """WCS 1.1.1, whose bounds go through the centres of the outermost pixels."""
    crs = "urn:ogc:def:crs:EPSG::3857"

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        x_min, y_min, x_max, y_max = bounds
        width, height = (x_max - x_min) / columns, (y_max - y_min) / rows
        centres = (
            x_min + width / 2,
            y_min + height / 2,
            x_max - width / 2,
            y_max - height / 2,
        )
        query = {
            "SERVICE": "WCS",
            "VERSION": "1.1.1",
            "REQUEST": "GetCoverage",
            "IDENTIFIER": coverage,
            "BOUNDINGBOX": f"{_bbox(centres)},{crs}",
            "GRIDBASECRS": crs,
            "GRIDOFFSETS": f"{width},{-height}",
            "FORMAT": "image/geotiff",
        }
        return _address(url, query)

    return request


def _wcs_2(coverage: str, bounds: Bounds) -> list[tuple[str, str]]:
    """WCS 2.0.1, in metres: the query for the heights of a coverage, without their size."""
    x_min, y_min, x_max, y_max = bounds
    return [
        ("SERVICE", "WCS"),
        ("VERSION", "2.0.1"),
        ("REQUEST", "GetCoverage"),
        ("COVERAGEID", coverage),
        ("FORMAT", "image/tiff"),
        ("SUBSET", f"E({x_min},{x_max})"),
        ("SUBSET", f"N({y_min},{y_max})"),
    ]


def _wcs_scaled(url: str, coverage: str) -> Request:
    """WCS 2.0.1 of a server taking a number of pixels."""

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        size = ("SCALESIZE", f"x({columns}),y({rows})")
        return _address(url, [*_wcs_2(coverage, bounds), size])

    return request


def _wcs_copies(url: str, coverage: str, copies: tuple[int, ...]) -> Request:
    """WCS 2.0.1 of a server refusing a number of pixels, but having coarser copies.

    Gives the coarsest copy whose cells, in metres, are not larger than the pixels asked.
    """

    def request(bounds: Bounds, columns: int, _rows: int) -> str:
        pixel = (bounds[2] - bounds[0]) / columns
        copy = max((copy for copy in copies if copy <= pixel), default=None)
        name = coverage if copy is None else f"{coverage}_{copy}"
        return _address(url, _wcs_2(name, bounds))

    return request


def _image_server(url: str) -> Request:
    """ArcGIS ImageServer, writing -9999 where there is no height: it writes 0 by default."""

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        query = {
            "bbox": _bbox(bounds),
            "bboxSR": "3857",
            "imageSR": "3857",
            "size": f"{columns},{rows}",
            "format": "tiff",
            "pixelType": "F32",
            "interpolation": "RSP_BilinearInterpolation",
            "noData": "-9999",
            "noDataInterpretation": "esriNoDataMatchAny",
            "f": "image",
        }
        return _address(f"{url}/exportImage", query)

    return request


# These servers fill a rectangle of the national grid, turned by up to 6 degrees in Web Mercator,
# and answer the Web Mercator rectangle around it: wider than asked by up to a tenth of its side
# (measured: up to 9 % at the heel of Italy, 4 % in Kent)
TURNED_GRID_BORDER = 1 / 8

HEIGHT_REFERENCE_UNKNOWN = "Not stated by the provider"
_GERMAN_HEIGHTS = "German main height network (DHHN2016)"

# The preferred first: the order only matters where the areas overlap. A provider is asked for the
# rectangle around the parts of the request in its areas: several follow the shape of a country
NATIONAL_PROVIDERS: tuple[AnyProvider, ...] = (
    CellsProvider(
        source="ign_rge_alti",
        name="IGN RGE ALTI",
        provider="IGN (Géoplateforme)",
        country="FR",
        equivalent_protection=True,
        licence=(
            "Licence Ouverte 2.0, "
            "https://raw.githubusercontent.com/etalab/licence-ouverte/master/LO.md"
        ),
        status="verified",
        exportable=True,
        areas=(
            (-5.5, 41.2, 9.7, 51.2),  # mainland and Corsica
            (-63.2, 15.8, -61.0, 18.2),  # Guadeloupe and the northern islands
            (-61.3, 14.3, -60.7, 15.0),  # Martinique
            (-54.7, 2.0, -51.6, 5.9),  # Guyane
            (55.1, -21.5, 55.9, -20.8),  # Réunion
            (44.9, -13.1, 45.4, -12.6),  # Mayotte
            (-56.6, 46.7, -56.0, 47.2),  # Saint-Pierre-et-Miquelon
        ),
        # Its record leaves the last update empty, and says that updates stopped in 2024
        attribution="IGN - RGE ALTI, 2024, Licence Ouverte 2.0 (modified)",
        height_reference=(
            "French national levelling (NGF-IGN69 in mainland France, local system elsewhere)"
        ),
        url=_wms(
            "https://data.geopf.fr/wms-r",
            "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES",
            "image/x-bil;bits=32",
        ),
        decode=decode_bil,
    ),
    CellsProvider(
        source="kartverket_nhm",
        name="Kartverket NHM",
        provider="Kartverket",
        country="NO",
        equivalent_protection=True,
        licence="CC BY 4.0, https://www.kartverket.no/en/api-and-data/terms-of-use",
        # Its terms do not say whether the licence covers all the data of the model
        status="to_check",
        # Svalbard and Jan Mayen are left out: not tested
        areas=(
            (4.50, 57.96, 12.88, 62.50),
            (4.98, 62.00, 14.16, 65.00),
            (10.52, 64.50, 16.31, 67.50),
            (11.86, 67.00, 29.06, 69.50),
            (15.00, 69.00, 31.17, 71.19),
        ),
        attribution="©Kartverket, https://www.kartverket.no, CC BY 4.0 (modified)",
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        # Not its WCS, which was down on the day of the tests
        url=_image_server("https://hoydedata.no/arcgis/rest/services/NHM_DTM_25833/ImageServer"),
        decode=decode_tiff,
    ),
    CellsProvider(
        source="ign_es_mdt",
        name="IGN España MDT05",
        provider="Instituto Geográfico Nacional (IGN España)",
        country="ES",
        equivalent_protection=True,
        licence=(
            "CC BY 4.0, https://www.ign.es/resources/licencia/Condiciones_licenciaUso_IGN.pdf"
        ),
        status="verified",
        exportable=True,
        areas=(
            (-9.30, 35.87, 4.33, 43.79),  # mainland, Balearics and Ceuta
            (-18.16, 27.63, -13.41, 29.42),  # Canaries
            (-2.98, 35.17, -2.41, 35.32),  # Melilla
        ),
        attribution="Obra derivada de MDT05-cob1 2008-2015 CC-BY 4.0 scne.es",
        height_reference="Orthometric heights, EGM08 geoid",
        # Its TIFF is rounded to the metre
        url=_wcs("https://servicios.idee.es/wcs-inspire/mdt", "Elevacion4258_5", "ArcGrid"),
        decode=decode_arcgrid,
        # Measured: the same zeros over Portugal as over the sea
        missing=(0.0,),
    ),
    CellsProvider(
        source="ahn_dtm",
        name="Rijkswaterstaat AHN",
        provider="Rijkswaterstaat, through PDOK",
        country="NL",
        equivalent_protection=True,
        licence="CC0 1.0, https://creativecommons.org/publicdomain/zero/1.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=((3.35, 50.75, 7.23, 53.56),),
        attribution="Rijkswaterstaat - AHN, CC0 1.0",
        height_reference="Amsterdam Ordnance Datum (NAP)",
        url=_wcs("https://service.pdok.nl/rws/ahn/wcs/v1_0", "dtm_05m"),
        decode=decode_tiff,
    ),
    CellsProvider(
        source="ea_lidar_dtm",
        name="Environment Agency LIDAR DTM",
        provider="Environment Agency",
        country="GB",
        equivalent_protection=True,
        licence=(
            "OGL v3, https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
        ),
        status="verified",
        exportable=True,
        areas=(
            (-5.72, 49.95, 1.77, 55.82),
            (-6.39, 49.87, -6.24, 49.99),  # Isles of Scilly
        ),
        attribution=(
            "© Environment Agency copyright and/or database right 2022. All rights reserved."
        ),
        height_reference="Ordnance Survey Newlyn",
        url=_wcs(
            "https://environment.data.gov.uk/spatialdata/"
            "lidar-composite-digital-terrain-model-dtm-1m/wcs",
            "13787b9a-26a4-4775-8523-806d13af58fc:Lidar_Composite_Elevation_DTM_1m",
        ),
        decode=decode_tiff,
        border_ratio=TURNED_GRID_BORDER,
    ),
    CellsProvider(
        source="dhmv_dtm",
        name="Digitaal Vlaanderen DHMV II",
        provider="Digitaal Vlaanderen",
        country="BE",
        equivalent_protection=True,
        licence=(
            "Free reuse licence 1.0, "
            "https://www.vlaanderen.be/digitaal-vlaanderen/onze-diensten-en-platformen/"
            "open-data/voorwaarden-voor-het-hergebruik-van-overheidsinformatie/"
            "modellicentie-gratis-hergebruik"
        ),
        status="verified",
        exportable=True,
        areas=((2.54, 50.68, 5.92, 51.51),),
        attribution="Bron: Digitaal Vlaanderen",
        height_reference="Belgian national levelling (TAW)",
        url=_wcs("https://geo.api.vlaanderen.be/DHMV/wcs", "DHMVII_DTM_1m", "GeoTIFF"),
        decode=decode_tiff,
    ),
    CellsProvider(
        source="cuzk_dmr5g",
        name="ČÚZK DMR 5G",
        provider="ČÚZK",
        country="CZ",
        equivalent_protection=True,
        licence=(
            "CC BY 4.0 + ČÚZK terms, "
            "https://www.cuzk.gov.cz/Predpisy/"
            "Podminky-poskytovani-prostor-dat-a-sitovych-sluzeb/"
            "Podminky-poskytovani-sitovych-sluzeb-CUZK.aspx"
        ),
        status="verified",
        exportable=True,
        areas=((12.09, 48.55, 18.86, 51.06),),
        # The years of its survey, from the description of the service
        attribution=(
            "ČÚZK, 2009\u20132013; ČÚZK \u2013 on-line, https://www.cuzk.gov.cz/Predpisy/"
            "Podminky-poskytovani-prostor-dat-a-sitovych-sluzeb/"
            "Podminky-poskytovani-sitovych-sluzeb-CUZK.aspx (modified)"
        ),
        height_reference="Baltic Vertical Datum after adjustment (Bpv)",
        url=_image_server("https://ags.cuzk.cz/arcgis2/rest/services/dmr5g/ImageServer"),
        decode=decode_tiff,
    ),
    CellsProvider(
        source="maaamet_dtm",
        name="Estonian Land and Spatial Development Board DTM",
        provider="Estonian Land and Spatial Development Board",
        country="EE",
        equivalent_protection=True,
        licence=("Estonian open data licence, https://geoportaal.maaruum.ee/opendata-licence"),
        status="verified",
        exportable=True,
        areas=((21.77, 57.50, 28.21, 59.69),),
        attribution=(
            "Elevation data {today:%Y-%m-%d}: Republic of Estonia Land and Spatial Development "
            "Board, https://geoportaal.maaruum.ee/opendata-licence"
        ),
        height_reference="Estonian height system (EH2000)",
        url=_wcs("https://teenus.maaamet.ee/ows/wcs-dtm", "dtm-1"),
        decode=decode_tiff,
        # Measured: the same zeros over Latvia as over the sea
        missing=(0.0,),
    ),
    CellsProvider(
        source="gugik_nmt",
        name="GUGiK NMT",
        provider="GUGiK",
        country="PL",
        equivalent_protection=True,
        licence=(
            "No named licence: any purpose, "
            "https://www.geoportal.gov.pl/en/data/digital-elevation-model-dem/"
        ),
        status="verified",
        exportable=True,
        areas=((14.12, 49.00, 24.15, 54.84),),
        attribution="GUGiK - Numeryczny Model Terenu, www.geoportal.gov.pl",
        height_reference="PL-KRON86-NH",
        url=_wcs(
            "https://mapy.geoportal.gov.pl/wss/service/PZGIK/NMT/GRID1/WCS/"
            "DigitalTerrainModelFormatTIFF",
            "DTM_PL-KRON86-NH_TIFF",
        ),
        decode=decode_tiff,
        missing=(0.0,),
        # It answers zeros in the middle of larger requests
        largest_block=5_000.0,
        # The spacing of its data
        single_pixel_above=1.0,
    ),
    CellsProvider(
        source="nrw_dgm",
        name="Geobasis NRW DGM1",
        provider="Bezirksregierung Köln, Geobasis NRW",
        country="DE",
        equivalent_protection=True,
        licence="DL-DE Zero 2.0, https://www.govdata.de/dl-de/zero-2-0",
        status="verified",
        exportable=True,
        areas=((5.86, 50.32, 9.47, 52.54),),
        attribution="Geobasis NRW - DGM1, dl-de/zero-2-0",
        height_reference=_GERMAN_HEIGHTS,
        url=_wcs("https://www.wcs.nrw.de/geobasis/wcs_nw_dgm", "nw_dgm"),
        decode=decode_tiff,
        largest_extent=20_000.0,
        # It refuses more than 2020
        largest_pixels=2_000,
    ),
    CellsProvider(
        source="brandenburg_dgm1",
        name="GeoBasis-DE/LGB DGM1",
        provider="Landesvermessung und Geobasisinformation Brandenburg (LGB)",
        country="DE",
        equivalent_protection=True,
        licence="DL-DE BY 2.0, https://www.govdata.de/dl-de/by-2-0",
        # Its terms are unclear on keeping the answers and on the number of addresses asking
        status="to_check",
        areas=((11.26, 51.36, 14.77, 53.56),),
        attribution=(
            "© GeoBasis-DE/LGB ({today:%Y}), dl-de/by-2-0; "
            "© Geoportal Berlin, dl-de/by-2-0 (Daten geändert)"
        ),
        height_reference=_GERMAN_HEIGHTS,
        url=_wcs("https://inspire.brandenburg.de/services/el_dgm1_wcs", "el_elevationgridcoverage"),
        decode=decode_tiff,
        largest_extent=20_000.0,
    ),
    CellsProvider(
        source="mv_dgm",
        name="GeoBasis-DE/M-V DGM",
        provider="LAiV Mecklenburg-Vorpommern",
        country="DE",
        equivalent_protection=True,
        licence="CC BY 4.0, https://creativecommons.org/licenses/by/4.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=((10.59, 53.11, 14.42, 54.69),),
        attribution="© GeoBasis-DE/M-V {today:%Y}, CC BY 4.0 (modified)",
        height_reference=_GERMAN_HEIGHTS,
        url=_wcs("https://www.geodaten-mv.de/dienste/dgm_wcs", "mv_dgm"),
        decode=decode_tiff,
        missing=(0.0,),
        largest_extent=20_000.0,
    ),
    CellsProvider(
        source="ingv_tinitaly",
        name="INGV TINITALY 1.1",
        provider="Istituto Nazionale di Geofisica e Vulcanologia (INGV)",
        country="IT",
        equivalent_protection=True,
        licence="CC BY 4.0, https://creativecommons.org/licenses/by/4.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=(
            (8.60, 35.49, 17.12, 39.40),
            (8.13, 38.90, 18.52, 42.50),
            (6.86, 42.00, 15.52, 45.00),
            (6.62, 44.50, 13.92, 47.10),
        ),
        attribution=(
            "Tarquini S., I. Isola, M. Favalli, A. Battistini, G. Dotta (2023). TINITALY, a "
            "digital elevation model of Italy with a 10 meters cell size (Version 1.1). Istituto "
            "Nazionale di Geofisica e Vulcanologia (INGV). "
            "https://doi.org/10.13127/tinitaly/1.1, CC BY 4.0 (modified)"
        ),
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        url=_wcs(
            "https://tinitaly.pi.ingv.it/TINItaly_1_1/wcs",
            "TINItaly_1_1:tinitaly_dem",
            "GeoTIFF",
        ),
        decode=decode_tiff,
        border_ratio=TURNED_GRID_BORDER,
    ),
    CellsProvider(
        source="nrcan_hrdem",
        name="NRCan HRDEM",
        provider="Natural Resources Canada (NRCan)",
        country="CA",
        # The adequacy decision covers commercial organisations only
        equivalent_protection=False,
        licence="OGL Canada 2.0, https://open.canada.ca/en/open-government-licence-canada",
        status="verified",
        exportable=True,
        # The north of the territory is not in the service
        areas=((-141.01, 41.67, -52.64, 76.50),),
        attribution=(
            "Contains information licensed under the Open Government Licence \u2013 Canada."
        ),
        height_reference="Canadian Geodetic Vertical Datum of 2013 (CGVD2013)",
        url=_wcs_1_1("https://datacube.services.geo.ca/ows/elevation", "dtm"),
        decode=decode_tiff,
        missing=(-32767.0,),
        # Faster than a single request of 2048, which takes over 10 s
        largest_pixels=1_024,
    ),
    GridProvider(
        source="he_dgm1",
        name="HVBG DGM1",
        provider="Hessische Verwaltung für Bodenmanagement und Geoinformation (HVBG)",
        country="DE",
        equivalent_protection=True,
        licence="DL-DE Zero 2.0, https://www.govdata.de/dl-de/zero-2-0",
        status="verified",
        exportable=True,
        areas=((7.77, 49.39, 10.24, 51.66),),
        attribution="HVBG - DGM1, dl-de/zero-2-0 (modified)",
        height_reference=_GERMAN_HEIGHTS,
        url=_wcs_copies("https://inspire-hessen.de/raster/dgm1/ows", "he_dgm1", (2, 4, 8, 16, 32)),
        crs=UTM_32,
        data_spacing=1.0,
        # A copy between half a cell and a cell
        pixels_per_cell=1,
        extent=(411_000.0, 5_471_000.0, 587_000.0, 5_724_000.0),
        # The size of the coarsest copy grows with the area
        largest_extent=50_000.0,
    ),
    GridProvider(
        source="bw_dgm1",
        name="LGL DGM1",
        provider="Landesamt für Geoinformation und Landentwicklung Baden-Württemberg (LGL)",
        country="DE",
        equivalent_protection=True,
        licence="DL-DE BY 2.0, https://www.govdata.de/dl-de/by-2-0",
        status="verified",
        exportable=True,
        areas=((7.51, 47.53, 10.50, 49.80),),
        attribution=("Datenquelle: LGL, www.lgl-bw.de, dl-de/by-2-0 ({today:%Y}, Daten geändert)"),
        height_reference=_GERMAN_HEIGHTS,
        url=_wcs_scaled(
            "https://owsproxy.lgl-bw.de/owsproxy/wcs/WCS_INSP_BW_Hoehe_Coverage_DGM1",
            "EL.ElevationGridCoverage",
        ),
        crs=UTM_32,
        data_spacing=1.0,
        # It does not answer 2000 pixels a side in a minute
        pixels_per_cell=1,
        # Measured: lines of zeros at N 5 300 000, 5 360 000 and 5 400 000
        sheet_side=20_000.0,
        extent=(387_999.5, 5_263_999.5, 611_000.5, 5_520_000.5),
        # Measured: both over Bavaria, the second one without a tag
        missing=(0.0, 32_768.0),
        largest_extent=20_000.0,
    ),
    GridProvider(
        source="ga_lidar_5m",
        name="Geoscience Australia 5 m LiDAR DEM",
        provider="Geoscience Australia",
        country="AU",
        equivalent_protection=False,
        licence="CC BY 4.0, https://creativecommons.org/licenses/by/4.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=((114.09, -43.47, 153.68, -9.86),),
        attribution=(
            "© Commonwealth of Australia (Geoscience Australia) 2015, CC BY 4.0 (modified)"
        ),
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        url=_wcs(
            "https://services.ga.gov.au/gis/services/DEM_LiDAR_5m_2025/MapServer/WCSServer",
            "1",
            "GeoTIFF",
            GDA94.authority_code(),
        ),
        crs=GDA94,
        data_spacing=5.0,
        # Measured: the same zeros over the land without survey as over the sea
        missing=(0.0,),
    ),
    TileProvider(
        source="gsi_dem",
        name="GSI elevation tiles",
        provider="Geospatial Information Authority of Japan (GSI)",
        country="JP",
        # The adequacy decision covers business operators only
        equivalent_protection=False,
        licence=(
            "PDL 1.0, https://www.digital.go.jp/en/resources/open_data/public_data_license_v1.0"
        ),
        status="verified",
        exportable=True,
        areas=(
            (122.93, 24.04, 142.25, 30.00),
            (128.34, 30.00, 140.32, 34.00),
            (129.16, 34.00, 140.98, 37.00),
            (136.67, 37.00, 142.06, 41.60),
            (139.40, 41.60, 145.80, 45.52),
            (153.96, 24.28, 153.99, 24.30),  # Minamitorishima
        ),
        attribution=(
            "国土地理院 標高タイル\uff08基盤地図情報数値標高モデル\uff09を加工して作成, "
            "https://maps.gsi.go.jp/development/ichiran.html"
        ),
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        url="https://cyberjapandata.gsi.go.jp/xyz/{}/{}/{}/{}.png".format,
        # Only the elevation tiles: asking the ones of the basic survey needs an application
        layers=(
            TileLayer("dem1a_png", 17),
            TileLayer("dem5a_png", 15),
            TileLayer("dem5b_png", 15),
            TileLayer("dem5c_png", 15),
            TileLayer("dem_png", 14),
        ),
    ),
)
