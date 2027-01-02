from __future__ import annotations

# Standard library imports
import math
import re
from typing import TYPE_CHECKING

# Third party imports
import opengeode_geosciences as og_geosciences

# Local application imports
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS
from opengeodeweb_back.basemap.topography_cog import Copies
from opengeodeweb_back.basemap.topography_formats import (
    ARCGRID_PIXEL_BYTES,
    BIL_DTYPE,
    decode_arcgrid,
    decode_bil,
    decode_tiff,
)
from opengeodeweb_back.basemap.topography_requests import (
    image_server,
    stac_items,
    wcs,
    wcs_1_1,
    wcs_copies,
    wcs_scaled,
    wms,
)
from opengeodeweb_back.basemap.topography_services import (
    CellsProvider,
    GridProvider,
    ListedFilesProvider,
    NamedFilesProvider,
    TileLayer,
    TileProvider,
    tile_pixel,
)

if TYPE_CHECKING:
    from opengeodeweb_back.basemap.topography_services import Provider

UTM_32 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "25832", "ETRS89 / UTM zone 32N")
GDA94 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4283", "GDA94")
ETRS89_LAEA = og_geosciences.GeographicCoordinateSystemInfo(
    "EPSG", "3035", "ETRS89-extended / LAEA Europe"
)
LV95 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2056", "CH1903+ / LV95")
BRITISH_GRID = og_geosciences.GeographicCoordinateSystemInfo(
    "EPSG", "27700", "OSGB36 / British National Grid"
)
LUREF = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "2169", "LUREF / Luxembourg TM")
NZTM = og_geosciences.GeographicCoordinateSystemInfo(
    "EPSG", "2193", "NZGD2000 / New Zealand Transverse Mercator 2000"
)
NAD83 = og_geosciences.GeographicCoordinateSystemInfo("EPSG", "4269", "NAD83")

# These servers fill a rectangle of the national grid, turned by up to 6 degrees in Web Mercator,
# and answer the Web Mercator rectangle around it: wider than asked by up to a tenth of its side
# (measured: up to 9 % at the heel of Italy, 4 % in Kent)
TURNED_GRID_BORDER = 1 / 8

HEIGHT_REFERENCE_UNKNOWN = "Not stated by the provider"
# The sides of the pixels of the coarser copies, in metres
_HESSIAN_COPIES = (2, 4, 8, 16, 32)
_GERMAN_HEIGHTS = "German main height network (DHHN2016)"


# The 55 files of each delivery, as columns of each row, from the list of the provider:
# https://data.bev.gv.at/geonetwork/srv/atom/describe/service?uuid=208cff7a-c8aa-42fe-bf4f-2b8156e37528
_AUSTRIAN_FILES = frozenset(
    (column, row)
    for row, columns in {
        51: range(93, 94),
        52: range(86, 96),
        53: range(85, 97),
        54: range(85, 97),
        55: range(90, 98),
        56: range(90, 97),
        57: range(92, 97),
    }.items()
    for column in columns
)


def _austrian_file(column: int, row: int) -> str:
    """Named by its south-west corner."""
    return (
        "https://data.bev.gv.at/download/ALS/DTM/20240915/"
        f"ALS_DTM_CRS3035RES50000mN{row * 50_000}E{column * 50_000}.tif"
    )


def _swiss_file(item: str) -> str:
    """The heights of an item every 2 m: the ones every 0.5 m are 16 times larger."""
    return f"https://data.geo.admin.ch/ch.swisstopo.swissalti3d/{item}/{item}_2_2056_5728.tif"


# The rows of the 1:50 000 sheets of New Zealand, from the south: AS to CK without I and O
_NEW_ZEALAND_ROWS = tuple(
    reversed(
        [
            *(f"A{letter}" for letter in "STUVWXYZ"),
            *(f"B{letter}" for letter in "ABCDEFGHJKLMNPQRSTUVWXYZ"),
            *(f"C{letter}" for letter in "ABCDEFGHJK"),
        ]
    )
)


# Any sheet: the ones without land are missing
_NEW_ZEALAND_FILES = frozenset(
    (column, row) for column in range(100) for row in range(len(_NEW_ZEALAND_ROWS))
)


def _new_zealand_file(column: int, row: int) -> str:
    """Named by its 1:50 000 sheet."""
    return (
        "https://nz-elevation.s3.ap-southeast-2.amazonaws.com/new-zealand/new-zealand/dem_1m/2193/"
        f"{_NEW_ZEALAND_ROWS[row]}{column:02}.tiff"
    )


def _american_file(column: int, row: int) -> str:
    """Named by its north-west corner, in degrees."""
    name = f"n{row + 1:02}{'w' if column < 0 else 'e'}{abs(column):03}"
    return (
        "https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/13/TIFF/current/"
        f"{name}/USGS_13_{name}.tif"
    )


# The preferred first: the order only matters where the areas overlap. A provider is asked for the
# rectangle around the parts of the request in its areas: several follow the shape of a country
NATIONAL_PROVIDERS: tuple[Provider, ...] = (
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
        # Every 5 m in some areas: its documentation (DC_RGEALTI 2.0, 2.1.2) gives both
        finest_spacing=1.0,
        url=wms(
            "https://data.geopf.fr/wms-r",
            "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES",
            "image/x-bil;bits=32",
        ),
        decode=decode_bil,
        pixel_bytes=BIL_DTYPE.itemsize,
        # Measured: it repeats rows, but not columns. The mean of two rows leaves them as steps on
        # the slopes
        pixels_per_cell=(4, 2),
        # It refuses more than 5010. A request of 2048 x 2048 already took over 10 s to start
        # answering once. The ones of 1024 x 2048, the most asked here, started within 5 s
        largest_pixels=2_048,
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
        # The pixels of the service, of 1 m where the surveys allow it
        finest_spacing=1.0,
        # Not its WCS, which was down on the day of the tests
        url=image_server("https://hoydedata.no/arcgis/rest/services/NHM_DTM_25833/ImageServer"),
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
        # The model MDT05: the service answers it on a grid of 0.00004505 degrees, made from it
        finest_spacing=5.0,
        # Its TIFF is rounded to the metre
        url=wcs("https://servicios.idee.es/wcs-inspire/mdt", "Elevacion4258_5", "ArcGrid"),
        decode=decode_arcgrid,
        pixel_bytes=ARCGRID_PIXEL_BYTES,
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
        finest_spacing=0.5,
        url=wcs("https://service.pdok.nl/rws/ahn/wcs/v1_0", "dtm_05m"),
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
        finest_spacing=1.0,
        url=wcs(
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
        # Not for its licence: on 2027-01-02 it refused (HTTP 400) every request for this layer in
        # WCS 1.0.0, in its own coordinates too, after errors 502 the day before. Its other layers
        # answered, and this one in WCS 2.0.1
        status="to_check",
        exportable=True,
        areas=((2.54, 50.68, 5.92, 51.51),),
        attribution="Bron: Digitaal Vlaanderen",
        height_reference="Belgian national levelling (TAW)",
        finest_spacing=1.0,
        url=wcs("https://geo.api.vlaanderen.be/DHMV/wcs", "DHMVII_DTM_1m", "GeoTIFF"),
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
        finest_spacing=2.0,
        url=image_server("https://ags.cuzk.cz/arcgis2/rest/services/dmr5g/ImageServer"),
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
            "Elevation data {downloaded:%Y-%m-%d}: Republic of Estonia Land and Spatial "
            "Development Board, https://geoportaal.maaruum.ee/opendata-licence"
        ),
        height_reference="Estonian height system (EH2000)",
        finest_spacing=1.0,
        url=wcs("https://teenus.maaamet.ee/ows/wcs-dtm", "dtm-1"),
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
        # Not for its licence: on 2027-01-01 it closed some connections without an answer, then left
        # all the requests of 12 and 19.5 km without any for 10 s. To offer it again once ten
        # surfaces out of ten are complete, and once an empty block, which is not sure (see
        # doubtful_when_empty), counts as a failure of the provider: failed_sources must name it, or
        # the missing heights would be taken for a place without ground
        status="to_check",
        exportable=True,
        areas=((14.12, 49.00, 24.15, 54.84),),
        attribution="GUGiK - Numeryczny Model Terenu, www.geoportal.gov.pl",
        height_reference="PL-KRON86-NH",
        finest_spacing=1.0,
        url=wcs(
            "https://mapy.geoportal.gov.pl/wss/service/PZGIK/NMT/GRID1/WCS/"
            "DigitalTerrainModelFormatTIFF",
            "DTM_PL-KRON86-NH_TIFF",
        ),
        decode=decode_tiff,
        missing=(0.0,),
        # It answers zeros in the middle of requests of 10 km
        largest_block=5_000.0,
        doubtful_when_empty=True,
        # It takes 3 to 9 s for each, four at once: more would not fit in the time of a surface
        max_blocks=16,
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
        finest_spacing=1.0,
        url=wcs("https://www.wcs.nrw.de/geobasis/wcs_nw_dgm", "nw_dgm"),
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
            "© GeoBasis-DE/LGB ({downloaded:%Y}), dl-de/by-2-0; "
            "© Geoportal Berlin, dl-de/by-2-0 (Daten geändert)"
        ),
        height_reference=_GERMAN_HEIGHTS,
        finest_spacing=1.0,
        url=wcs("https://inspire.brandenburg.de/services/el_dgm1_wcs", "el_elevationgridcoverage"),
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
        attribution="© GeoBasis-DE/M-V {downloaded:%Y}, CC BY 4.0 (modified)",
        height_reference=_GERMAN_HEIGHTS,
        finest_spacing=1.0,
        url=wcs("https://www.geodaten-mv.de/dienste/dgm_wcs", "mv_dgm"),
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
        finest_spacing=10.0,
        url=wcs(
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
        finest_spacing=1.0,
        url=wcs_1_1("https://datacube.services.geo.ca/ows/elevation", "dtm"),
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
        finest_spacing=1.0,
        url=wcs_copies("https://inspire-hessen.de/raster/dgm1/ows", "he_dgm1", _HESSIAN_COPIES),
        copies=_HESSIAN_COPIES,
        crs=UTM_32,
        # A copy between half a cell and a cell
        pixels_per_side=1,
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
        attribution=(
            "Datenquelle: LGL, www.lgl-bw.de, dl-de/by-2-0 ({downloaded:%Y}, Daten geändert)"
        ),
        height_reference=_GERMAN_HEIGHTS,
        finest_spacing=1.0,
        url=wcs_scaled(
            "https://owsproxy.lgl-bw.de/owsproxy/wcs/WCS_INSP_BW_Hoehe_Coverage_DGM1",
            "EL.ElevationGridCoverage",
        ),
        crs=UTM_32,
        # It does not answer 2000 pixels a side in a minute
        pixels_per_side=1,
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
        finest_spacing=5.0,
        url=wcs(
            "https://services.ga.gov.au/gis/services/DEM_LiDAR_5m_2025/MapServer/WCSServer",
            "1",
            "GeoTIFF",
            GDA94.authority_code(),
        ),
        crs=GDA94,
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
        # The pixels of its best layer, about 1 m in Japan. The others have a height every 5 or 10 m
        finest_spacing=tile_pixel(17),
        narrows=True,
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
    NamedFilesProvider(
        source="bev_als_dtm",
        name="BEV ALS DTM",
        provider="Bundesamt für Eich- und Vermessungswesen (BEV)",
        country="AT",
        equivalent_protection=True,
        licence="CC BY 4.0, https://creativecommons.org/licenses/by/4.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=((9.53, 46.37, 17.17, 49.03),),
        attribution=(
            "BEV - ALS DTM, https://doi.org/10.48677/5f1a1cd9-1690-4b48-87ba-81016ce006fd, "
            "CC BY 4.0 (modified)"
        ),
        height_reference="EVRF2000 Austria height (EPSG:9274)",
        finest_spacing=1.0,
        url=_austrian_file,
        files=_AUSTRIAN_FILES,
        crs=ETRS89_LAEA,
        corner=(0.0, 0.0),
        size=(50_000.0, 50_000.0),
        pixel=1.0,
        # The first and the last pixels are centred on the sides
        overlap=0.5,
        copies=Copies.MEANS_OF_WHOLE_PIXELS,
    ),
    ListedFilesProvider(
        source="swissalti3d",
        name="swisstopo swissALTI3D",
        provider="Federal Office of Topography swisstopo",
        country="CH",
        equivalent_protection=True,
        licence=(
            "swisstopo free geodata terms, "
            "https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices"
        ),
        status="verified",
        exportable=True,
        areas=((5.95, 45.81, 10.50, 47.81),),
        attribution="©swisstopo",
        height_reference="Swiss national levelling (LN02)",
        # The files read: there are others every 0.5 m
        finest_spacing=2.0,
        items=stac_items(
            "https://data.geo.admin.ch/api/stac/v1/collections/ch.swisstopo.swissalti3d/items"
        ),
        item=re.compile(r"swissalti3d_\d{4}_(\d{4})-(\d{4})", re.ASCII),
        url=_swiss_file,
        listed_place=(2_600, 1_199),  # Bern
        crs=LV95,
        corner=(0.0, 0.0),
        size=(1_000.0, 1_000.0),
        pixel=2.0,
        copies=Copies.FIRST_PIXELS,
    ),
    NamedFilesProvider(
        source="wales_lidar_dtm",
        name="Wales LiDAR DTM",
        provider="Welsh Government (DataMapWales)",
        country="GB",
        equivalent_protection=True,
        licence=(
            "OGL v3, https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
        ),
        status="verified",
        exportable=True,
        areas=((-5.49, 51.37, -2.65, 53.43),),
        attribution=(
            "Contains public sector information licensed under the Open Government Licence v3.0. "
            "Contains Natural Resources Wales information © Natural Resources Wales and Database "
            "Right. All rights Reserved."
        ),
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        finest_spacing=1.0,
        url=lambda _column, _row: (
            "https://dmwproductionblob.blob.core.windows.net/cogs/lidar/wales_dtm_32bit_cog.tif"
        ),
        files=frozenset({(0, 0)}),
        crs=BRITISH_GRID,
        corner=(164_993.0, 164_000.0),
        size=(191_007.0, 233_000.0),
        pixel=1.0,
        copies=Copies.FIRST_PIXELS,
    ),
    NamedFilesProvider(
        source="act_lidar_2024",
        name="ACT LiDAR 2024 DTM",
        provider="Administration du cadastre et de la topographie (ACT), through data.public.lu",
        country="LU",
        equivalent_protection=True,
        licence="CC0 1.0, https://creativecommons.org/publicdomain/zero/1.0/legalcode.en",
        # Verified in the document of the product, but its page on the portal could not be read
        status="to_check",
        areas=((5.73, 49.44, 6.53, 50.19),),
        attribution=("Administration du cadastre et de la topographie - BD-L-Lidar 2024, CC0 1.0"),
        height_reference=HEIGHT_REFERENCE_UNKNOWN,
        finest_spacing=0.5,
        url=lambda _column, _row: (
            "https://download.data.public.lu/resources/"
            "bd-l-lidar2024-releve-3d-du-territoire-luxembourgeois/20241223-093912/"
            "MNT_Lidar2024.tif"
        ),
        files=frozenset({(0, 0)}),
        crs=LUREF,
        corner=(48_880.5, 56_965.5),
        size=(57_308.5, 81_843.5),
        pixel=0.5,
    ),
    NamedFilesProvider(
        source="linz_dem_1m",
        name="LINZ 1 m DEM",
        provider="Toitū Te Whenua Land Information New Zealand (LINZ)",
        country="NZ",
        # The adequacy decision covers New Zealand, but the files are in Sydney
        equivalent_protection=False,
        licence="CC BY 4.0, https://creativecommons.org/licenses/by/4.0/legalcode.en",
        status="verified",
        exportable=True,
        areas=((166.96, -47.24, 178.86, -34.02),),
        attribution=(
            "Sourced from the LINZ Data Service and licensed by LINZ, for re-use under the "
            "Creative Commons Attribution 4.0 International licence (modified)"
        ),
        height_reference="New Zealand Vertical Datum 2016 (NZVD2016)",
        finest_spacing=1.0,
        url=_new_zealand_file,
        files=_NEW_ZEALAND_FILES,
        witness=_new_zealand_file(31, _NEW_ZEALAND_ROWS.index("BQ")),  # Wellington
        crs=NZTM,
        corner=(988_000.0, 4_722_000.0),
        size=(24_000.0, 36_000.0),
        pixel=1.0,
    ),
    NamedFilesProvider(
        source="usgs_3dep",
        name="USGS 3DEP 1/3 arc-second DEM",
        provider="U.S. Geological Survey (USGS)",
        country="US",
        # The adequacy decision covers the companies of a framework, not a federal agency
        equivalent_protection=False,
        licence=(
            "Public domain (USGS), "
            "https://www.usgs.gov/faqs/what-are-terms-uselicensing-map-services-and-data-national-map"
        ),
        status="verified",
        exportable=True,
        areas=(
            (-124.73, 24.52, -66.97, 49.39),
            (-179.15, 51.21, -130.00, 71.38),  # Alaska
            (172.48, 51.36, 179.78, 53.01),  # Aleutian Islands past 180 degrees
            (-160.56, 18.91, -154.80, 22.23),  # Hawaii
        ),
        attribution=(
            "Map services and data available from U.S. Geological Survey, National Geospatial "
            "Program. (modified: resampled)"
        ),
        height_reference="NAVD 88 in the 48 contiguous states, varies in other areas",
        finest_spacing=math.radians(1 / 10_800) * EARTH_RADIUS,
        narrows=True,
        url=_american_file,
        witness=_american_file(-106, 39),  # Denver
        crs=NAD83,
        corner=(0.0, 0.0),
        size=(1.0, 1.0),
        pixel=1 / 10_800,
        overlap=6.0,
    ),
)
