from __future__ import annotations

# Standard library imports
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

# Third party imports
import flask
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.schemas import ErrorResponse

# Local application imports
from opengeodeweb_back import geode_functions, utils_functions
from opengeodeweb_back.basemap import (
    basemap_mesh,
    basemap_providers,
    basemap_tiles,
    topography_about,
    topography_grid,
    topography_mesh,
    topography_sources,
)
from opengeodeweb_back.crs.crs_functions import (
    geocentric_coordinate_systems,
    geographic_coordinate_systems,
)
from opengeodeweb_back.routes.basemap import schemas
from opengeodeweb_back.typed_route import parse_params, raw_route, typed_route

if TYPE_CHECKING:
    import opengeode_geosciences as og_geosciences

    from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
        GeodeTriangulatedSurface3D,
    )
    from opengeodeweb_back.schema_types import CRS

routes = flask.Blueprint("basemap", __name__, url_prefix="/basemap")
logger = logging.getLogger(__name__)

MARGIN_RATIO = 0.5
MIN_SIZE = 1_000.0  # metres, in Web Mercator
DEFAULT_MAX_SIDE = 512
# Metres, in Web Mercator: shorter sides are lost in the rounding of the coordinates
MIN_SIDE = 1e-3

Images = dict[str, dict[tuple[int, int], bytes | None]]


def padded(bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    # Web Mercator bounds: units are metres whatever the project CRS
    x_min, y_min, x_max, y_max = bounds
    half_width = max(x_max - x_min, MIN_SIZE) * (0.5 + MARGIN_RATIO)
    half_height = max(y_max - y_min, MIN_SIZE) * (0.5 + MARGIN_RATIO)
    center_x = (x_min + x_max) / 2
    center_y = (y_min + y_max) / 2
    return (
        center_x - half_width,
        center_y - half_height,
        center_x + half_width,
        center_y + half_height,
    )


def _not_found(description: str) -> flask.Response:
    # Not an exception: the error handler would log an error, while nothing failed
    error = ErrorResponse(code=404, name="Not Found", description=description)
    return flask.make_response(error.to_dict(), 404)


def _abort_without_tile(maps: list[str], zoom: int, failed: set[str]) -> NoReturn:
    if not failed:
        # Every source answered: asking again would give the same answer
        flask.abort(_not_found(f"No map here: no source covers this area ({', '.join(maps)})"))
    logger.warning("No basemap tile downloaded (maps %s, zoom %d)", maps, zoom)
    flask.abort(502, "Basemap unavailable: no tile could be downloaded")


def _crs(params: CRS) -> og_geosciences.GeographicCoordinateSystemInfo:
    key = f"{params.authority}:{params.code}"
    # The basemap is a 3D mesh: only list the CRS a 3D object accepts
    crs = geographic_coordinate_systems(True).get(key)  # noqa: FBT003
    if crs is None:
        flask.abort(400, f"Unknown CRS {key}")
    return crs


def _tile_range(
    params: schemas.Build,
    crs: og_geosciences.GeographicCoordinateSystemInfo,
    sources: list[str],
) -> basemap_tiles.TileRange:
    raw = (params.bounds.x_min, params.bounds.y_min, params.bounds.x_max, params.bounds.y_max)
    projected = basemap_mesh.bounds_to_3857(raw, crs)
    # The margin is on unless asked off: a detail covers the visible area only
    with_margin = params.margin is None or params.margin
    # One tile grid for every source: the viewer stacks their mosaics pixel on pixel
    return basemap_tiles.tile_range(
        padded(projected) if with_margin else projected,
        basemap_providers.max_zoom(sources),
        params.max_pixels or basemap_tiles.DEFAULT_MAX_PIXELS,
    )


def _save_tiles(data_id: str, tiles: basemap_tiles.TileRange, images: Images) -> None:
    data_folder = Path(geode_functions.data_file_path(data_id))
    try:
        for source, source_images in images.items():
            basemap_tiles.save_tiles(
                tiles, source_images, data_folder / basemap_tiles.TILES_FOLDER / source
            )
    except OSError:
        # The request rolls the data row back: its folder must not stay behind
        utils_functions.remove_data_folder(data_id, data_folder, ignore_errors=True)
        raise


def _mesh_bounds(mesh: GeodeTriangulatedSurface3D) -> dict[str, float]:
    box = mesh.triangulated_surface.bounding_box()
    return {
        "x_min": box.min().value(0),
        "y_min": box.min().value(1),
        "x_max": box.max().value(0),
        "y_max": box.max().value(1),
    }


@typed_route(routes, schemas.build_route)
def build(params: schemas.Build) -> schemas.BuildResponse:
    crs = _crs(params.crs)
    maps = basemap_providers.sorted_maps(map_.value for map_ in params.maps)
    fetched = [layer for name in maps for layer in basemap_providers.MAPS[name]]
    try:
        tiles = _tile_range(params, crs, [source for layer in fetched for source in layer.sources])
        failed: set[str] = set()
        images = basemap_tiles.fetch_layers(fetched, tiles, failed)
        # Outside France the IGN sources have no tile: the others still make the map
        layers = basemap_providers.map_layers(maps, images)
        drawn = [source for names in layers.values() for source in names]
        if not drawn:
            _abort_without_tile(maps, tiles.z, failed)
        mesh = basemap_mesh.build_mesh(tiles, crs, params.z)
    except basemap_mesh.OutsideProjectionError as error:
        flask.abort(400, str(error))
    response: dict[str, Any] = utils_functions.generate_files_from_object(mesh)
    _save_tiles(response["id"], tiles, {source: images[source] for source in drawn})
    response["columns"] = tiles.x_max - tiles.x_min + 1
    response["rows"] = tiles.y_max - tiles.y_min + 1
    response["maps"] = [{"map": name, "sources": names} for name, names in layers.items()]
    response["failed_maps"] = basemap_providers.failed_maps(maps, layers, failed)
    response["attribution"] = basemap_providers.attribution(drawn)
    response["zoom"] = tiles.z
    response["bounds"] = _mesh_bounds(mesh)
    return schemas.BuildResponse.from_dict(response)


def _topography_area(
    params: schemas.Topography | schemas.TopographyProviders,
    crs: og_geosciences.GeographicCoordinateSystemInfo,
) -> tuple[float, float, float, float]:
    if crs.authority_code() in geocentric_coordinate_systems():
        flask.abort(400, f"The CRS {crs.authority_code()} is geocentric: its Z is not a height")
    bounds = params.bounds
    projected = basemap_mesh.bounds_to_3857(
        (bounds.x_min, bounds.y_min, bounds.x_max, bounds.y_max), crs
    )
    x_min, y_min, x_max, y_max = projected
    # No surface can be made without a width and a height. In the CRS too: a line along one of its
    # axes may get a small width once projected
    without_size = (
        bounds.x_min == bounds.x_max
        or bounds.y_min == bounds.y_max
        or min(x_max - x_min, y_max - y_min) < MIN_SIDE
    )
    with_margin = params.margin is None or params.margin
    return padded(projected) if with_margin or without_size else projected


def _topography_surface(
    grid: topography_sources.HeightGrid, crs: og_geosciences.GeographicCoordinateSystemInfo
) -> GeodeTriangulatedSurface3D:
    try:
        return topography_mesh.build_topography(grid, crs)
    except topography_sources.NoTopographyError as error:
        if not grid.failed_sources:
            raise
        # The providers that failed may have enough heights
        msg = f"{error}, and no answer from {', '.join(grid.failed_sources)}"
        raise topography_sources.TopographyFailedError(msg) from error


def _save_topography(data_id: str, about: dict[str, Any]) -> None:
    try:
        topography_about.save_online(data_id, about)
    except OSError:
        # The error is answered, so the request still commits: the data must not stay behind
        get_session().delete(geode_functions.get_data_info(data_id))
        utils_functions.remove_data_folder(data_id, ignore_errors=True)
        raise


@typed_route(routes, schemas.topography_providers_route)
def topography_providers(
    params: schemas.TopographyProviders,
) -> schemas.TopographyProvidersResponse:
    crs = _crs(params.crs)
    try:
        area = _topography_area(params, crs)
    except basemap_mesh.OutsideProjectionError as error:
        flask.abort(400, str(error))
    stretch = topography_grid.stretch_of(area)
    listed = [
        {
            "id": provider.source,
            "name": provider.name,
            "provider": provider.provider,
            "country": provider.country,
            "host": provider.host,
            "licence": provider.licence,
            "exportable": provider.exportable,
            "equivalent_protection": provider.equivalent_protection,
            "finest_spacing": provider.finest_spacing_at(stretch),
        }
        for provider in topography_sources.possible_providers(area, params.max_side)
    ]
    return schemas.TopographyProvidersResponse.from_dict({"providers": listed})


@typed_route(routes, schemas.topography_route)
def topography(params: schemas.Topography) -> schemas.TopographyResponse:
    crs = _crs(params.crs)
    try:
        area = _topography_area(params, crs)
        asked_bounds = basemap_mesh.bounds_from_3857(area, crs)
        grid = topography_sources.fetch_heights(
            area, params.max_side or DEFAULT_MAX_SIDE, params.sources
        )
        surface = _topography_surface(grid, crs)
    except (basemap_mesh.OutsideProjectionError, topography_mesh.HeightsChangedError) as error:
        flask.abort(400, str(error))
    except topography_sources.NoTopographyError as error:
        flask.abort(_not_found(str(error)))
    except topography_sources.TopographyFailedError as error:
        flask.abort(502, f"Topography unavailable: {error}")
    about = {
        "source": grid.source,
        "attribution": grid.attribution,
        "licence": grid.licence,
        "missing": grid.missing,
        "height_reference": grid.height_reference,
        "spacing": grid.spacing,
        "finest_spacing": grid.finest_spacing,
    }
    response = utils_functions.generate_files_from_object(surface)
    _save_topography(response["id"], about)
    # Of this answer only: not kept with the surface
    answer = {
        "failed_sources": list(grid.failed_sources),
        "asked_bounds": dict(zip(("x_min", "y_min", "x_max", "y_max"), asked_bounds, strict=True)),
    }
    return schemas.TopographyResponse.from_dict(response | about | answer)


@typed_route(routes, schemas.topography_add_route)
def topography_add(params: schemas.TopographyAdd) -> schemas.TopographyAddResponse:
    # Answers 404 when there is no such data
    geode_functions.get_data_info(params.id)
    if not topography_about.is_online(params.id):
        flask.abort(400, f"Data {params.id} is not an online topography")
    topography_about.add_to_project(params.id)
    return schemas.TopographyAddResponse(id=params.id)


@typed_route(routes, schemas.delete_route)
def delete(params: schemas.Delete) -> schemas.DeleteResponse:
    data = geode_functions.get_data_info(params.id)
    # No other data can be deleted here
    deletable = topography_about.is_topography if params.added else topography_about.is_online
    if not (basemap_tiles.is_basemap(params.id) or deletable(params.id)):
        flask.abort(400, f"Data {params.id} is not online data")
    get_session().delete(data)
    utils_functions.remove_data_folder(params.id)
    return schemas.DeleteResponse(id=params.id)


@typed_route(routes, schemas.globe_route)
def globe(_params: schemas.Globe) -> schemas.GlobeResponse:
    source = basemap_providers.SOURCES[basemap_providers.GLOBE_SOURCE]
    return schemas.GlobeResponse(attribution=source.attribution, max_zoom=source.max_zoom)


@raw_route(routes, schemas.tile_route)
def tile() -> flask.Response:
    params = parse_params(schemas.tile_route)
    z, x, y = params.z, params.x, params.y
    if max(x, y) >= 1 << z:
        flask.abort(400, f"Tile {z}/{x}/{y} is outside the grid")
    tiles = basemap_tiles.TileRange(z, x, x, y, y)
    image = basemap_tiles.fetch_tiles(basemap_providers.GLOBE_SOURCE, tiles)[(x, y)]
    if image is None:
        # An outage would otherwise log one error per tile of the globe
        return _not_found(f"No tile {z}/{x}/{y}")
    is_png = image.startswith(basemap_tiles.PNG_SIGNATURE)
    return flask.Response(image, mimetype="image/png" if is_png else "image/jpeg")
