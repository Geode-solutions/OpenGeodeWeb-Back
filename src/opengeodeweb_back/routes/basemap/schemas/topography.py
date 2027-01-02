from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
from opengeodeweb_back.schema_types import CRS, DefaultCRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class TopographyBounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The area to cover, in the units of the CRS."""

    x_max: float
    """Highest X coordinate."""

    x_min: float
    """Lowest X coordinate."""

    y_max: float
    """Highest Y coordinate."""

    y_min: float
    """Lowest Y coordinate."""


@dataclass
class Topography(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Download the ground heights of an area as an online triangulated surface: as the
    basemaps, it is left out of the exported project, until topography_add adds it. Where the
    chosen provider has no height, the surface has a hole. Answers 400 when the CRS is
    unknown or cannot represent the area, 404 when none of the chosen providers has enough
    heights in the area for a surface, and 502 when none has and one of them gave no answer.
    """
    bounds: TopographyBounds
    """The area to cover, in the units of the CRS."""

    crs: CRS
    """The CRS of the bounds, also the one of the surface."""

    sources: list[str]
    """The providers the user agreed to send the area to: no other one is contacted. They are
    tried in this order, until one has nearly all the heights: topography_providers gives the
    preferred first. When none has, the heights of the one with the most are taken.
    """
    margin: bool | None = None
    """Whether to also cover a margin around the area, as the basemap does. An area without a
    width or a height always gets it.
    """
    max_side: int | None = None
    """About the number of heights on the longest side of the area, give or take about a fifth:
    the heights are on a fixed grid, whose nearest spacing is taken. A small area gets fewer
    of them, down to two on each side: none are asked closer to each other than
    finest_spacing, as the provider has no others.
    """


@dataclass
class TopographyAskedBounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The whole area asked, with its margin, in the units of the CRS. It is the same whatever
    heights were found, while the surface may only cover a part of it.
    """
    x_max: float
    """Highest X coordinate."""

    x_min: float
    """Lowest X coordinate."""

    y_max: float
    """Highest Y coordinate."""

    y_min: float
    """Lowest Y coordinate."""


@dataclass
class TopographyResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The created surface, and where its heights come from."""

    asked_bounds: TopographyAskedBounds
    """The whole area asked, with its margin, in the units of the CRS. It is the same whatever
    heights were found, while the surface may only cover a part of it.
    """
    attribution: str
    """Credits of the heights, as plain text. They must stay visible with the surface."""

    failed_sources: list[str]
    """The providers asked that gave no answer, or not in time, even for a part of their
    heights: they may have some that the surface lacks. Those not asked, as the heights were
    already complete, are left out.
    """
    finest_spacing: float
    """Distance on the ground between the closest heights this provider has, in metres, at the
    centre of the area. Once spacing is not above it, this provider has nothing finer for a
    part of the area.
    """
    geode_id: GeodeId
    """Identifier of the surface in its native file."""

    geode_object_type: GeodeObjectType
    """Type of the created object: a triangulated surface."""

    height_reference: str
    """What the heights are measured from."""

    id: DataId
    """Identifier of the created data."""

    is_viewable: bool
    """Whether the viewer can draw the surface."""

    licence: str
    """Name of the licence of the heights, then the address of its text."""

    missing: float
    """Share of the heights asked that the provider does not have, from 0 to 1: the surface has
    holes there.
    """
    name: str
    """Name of the surface, with the source of its heights."""

    native_file: str
    """Name of the native file of the surface."""

    source: str
    """The provider the heights come from, always a single one."""

    spacing: float
    """Distance on the ground between two heights of the surface, in metres, at the centre of
    the area.
    """
    viewer_object_type: ViewerObjectType
    """Kind of object the viewer draws: a mesh."""

    binary_light_viewable: str | None = None
    """Light file to draw at once in the browser, in base64."""

    crs: CRS | None = None
    """The CRS of the surface."""

    default_crs: DefaultCRS | None = None
    """The coordinate system to display the surface in."""

    nb_vertices: int | None = None
    """Number of vertices of the surface."""

    viewable_file: str | None = None
    """Name of the file the viewer draws."""


topography_route = Route(
    schema=load_schema(Path(__file__)),
    params=Topography,
    response=TopographyResponse,
)

__all__ = ["TopographyBounds", "CRS", "Topography", "TopographyResponse", "topography_route"]
