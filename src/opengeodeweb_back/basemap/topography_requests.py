from __future__ import annotations

# Standard library imports
import urllib.parse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opengeodeweb_back.basemap.topography_formats import Bounds

# The address of the heights of some bounds, as a number of columns and rows
type Request = Callable[[Bounds, int, int], str]


def _address(url: str, query: dict[str, str] | Sequence[tuple[str, str]]) -> str:
    return f"{url}?{urllib.parse.urlencode(query, safe=':/,()')}"


def _bbox(bounds: Bounds) -> str:
    return ",".join(str(value) for value in bounds)


def wms(url: str, layer: str, image_format: str) -> Request:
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


def wcs(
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


def wcs_1_1(url: str, coverage: str) -> Request:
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


def wcs_scaled(url: str, coverage: str) -> Request:
    """WCS 2.0.1 of a server taking a number of pixels."""

    def request(bounds: Bounds, columns: int, rows: int) -> str:
        size = ("SCALESIZE", f"x({columns}),y({rows})")
        return _address(url, [*_wcs_2(coverage, bounds), size])

    return request


def coarsest_copy(copies: tuple[int, ...], pixel: float) -> int | None:
    """The side of the pixels of the copy to ask for a size, None for the whole heights."""
    return max((copy for copy in copies if copy <= pixel), default=None)


def wcs_copies(url: str, coverage: str, copies: tuple[int, ...]) -> Request:
    """WCS 2.0.1 of a server refusing a number of pixels, but having coarser copies.

    Gives the coarsest copy whose cells, in metres, are not larger than the pixels asked.
    """

    def request(bounds: Bounds, columns: int, _rows: int) -> str:
        pixel = (bounds[2] - bounds[0]) / columns
        copy = coarsest_copy(copies, pixel)
        name = coverage if copy is None else f"{coverage}_{copy}"
        return _address(url, _wcs_2(name, bounds))

    return request


def stac_items(url: str) -> Callable[[Bounds], str]:
    """The items of a STAC collection in some bounds, in degrees, as many as a page may have."""

    def request(bounds: Bounds) -> str:
        # About a metre
        rounded = ",".join(f"{value:.5f}" for value in bounds)
        return _address(url, {"bbox": rounded, "limit": "100"})

    return request


def image_server(url: str) -> Request:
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
