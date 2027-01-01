from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_microservice.schemas import Route, load_schema, print_dataclass

from opengeodeweb_back.schema_types import CRS, DefaultCRS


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

    """Download the ground heights of an area and add them to the project as a triangulated
    surface. Answers 400 when the CRS is unknown or cannot represent the area, 404 when no
    height exists in the area, and 502 when the servers give no answer.
    """
    bounds: TopographyBounds
    """The area to cover, in the units of the CRS."""

    crs: CRS
    """The CRS of the bounds, also the one of the surface."""

    margin: bool | None = None
    """Whether to also cover a margin around the area, as the basemap does. An area without a
    width or a height always gets it.
    """
    max_side: int | None = None
    """Number of heights on the longest side of the area."""


class TopographySource(Enum):
    """The server the heights come from, always a single one."""

    AWS_TERRAIN_TILES = "aws_terrain_tiles"
    IGN_RGE_ALTI = "ign_rge_alti"


@dataclass
class TopographyResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The created surface, and where its heights come from."""

    attribution: str
    """Credits of the heights, as plain text. They must stay visible with the surface."""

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

    name: str
    """Name of the surface, with the source of its heights."""

    native_file: str
    """Name of the native file of the surface."""

    source: TopographySource
    """The server the heights come from, always a single one."""

    spacing: float
    """Distance on the ground between two heights, in metres, at the centre of the area."""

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

__all__ = ["CRS", "Topography", "TopographyBounds", "TopographyResponse", "topography_route"]
