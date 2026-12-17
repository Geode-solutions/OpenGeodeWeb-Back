from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_back.schema_types import BlockId, CRS, CollectionComponent, DefaultCRS, MeshComponent, Point3D
from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class EdgedCurve(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    edges: list[list[int]]
    name: str
    points: list[Point3D]
    crs: CRS | None = None


@dataclass
class EdgedCurveResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    geode_id: GeodeId
    geode_object_type: GeodeObjectType
    id: DataId
    is_viewable: bool
    name: str
    native_file: str
    viewer_object_type: ViewerObjectType
    binary_light_viewable: str | None = None
    collection_components: list[CollectionComponent] | None = None
    crs: CRS | None = None
    default_crs: DefaultCRS | None = None
    mesh_components: list[MeshComponent] | None = None
    nb_vertices: int | None = None
    viewable_file: str | None = None


edged_curve_route = Route(
    schema=load_schema(Path(__file__)),
    params=EdgedCurve,
    response=EdgedCurveResponse,
)

__all__ = ["CRS", "Point3D", "EdgedCurve", "EdgedCurveResponse", "edged_curve_route"]
