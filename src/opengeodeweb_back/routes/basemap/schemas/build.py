from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
from opengeodeweb_back.schema_types import CRS, DefaultCRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass
from enum import Enum


@dataclass
class Bounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    x_max: float
    x_min: float
    y_max: float
    y_min: float


class Map(Enum):
    GEOLOGY = "geology"
    PLAN = "plan"
    ROUTES = "routes"
    SATELLITE = "satellite"


@dataclass
class Build(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    bounds: Bounds
    crs: CRS
    maps: list[Map]
    z: float
    margin: bool | None = None
    max_pixels: int | None = None


@dataclass
class MeshBounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    x_max: float
    x_min: float
    y_max: float
    y_min: float


@dataclass
class MapElement(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    map: str
    sources: list[str]


@dataclass
class BuildResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    attribution: str
    bounds: MeshBounds
    columns: int
    failed_maps: list[str]
    """The maps left out while one of their sources failed: they may exist here"""

    geode_id: GeodeId
    geode_object_type: GeodeObjectType
    id: DataId
    is_viewable: bool
    maps: list[MapElement]
    name: str
    native_file: str
    rows: int
    viewer_object_type: ViewerObjectType
    zoom: int
    binary_light_viewable: str | None = None
    crs: CRS | None = None
    default_crs: DefaultCRS | None = None
    nb_vertices: int | None = None
    viewable_file: str | None = None


build_route = Route(
    schema=load_schema(Path(__file__)),
    params=Build,
    response=BuildResponse,
)

__all__ = ["Bounds", "CRS", "Build", "BuildResponse", "build_route"]
