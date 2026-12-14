from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_back.schema_types import CRS, CollectionComponent, DefaultCRS, MeshComponent, ViewerId
from opengeodeweb_microservice.database.data_types import GeodeObjectType, ViewerObjectType
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class HorizonStack(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    horizons: list[str]
    name: str
    unit_names: list[str]


@dataclass
class HorizonStackResponse(DataClassJsonMixin):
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


horizon_stack_route = Route(
    schema=load_schema(Path(__file__)),
    params=HorizonStack,
    response=HorizonStackResponse,
)

__all__ = ["HorizonStack", "HorizonStackResponse", "horizon_stack_route"]
