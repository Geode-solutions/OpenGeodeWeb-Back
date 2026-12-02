from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_back.schema_types import ViewerId
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class ConvertGeographic(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    id: DataId
    name: str
    linked_ids: Optional[List[DataId]] = None


@dataclass
class ConvertGeographicResponseCRS(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    name: str


@dataclass
class LinkedCRS(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    name: str


@dataclass
class LinkedMeshComponent(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    boundaries: List[GeodeId]
    geode_id: GeodeId
    internals: List[GeodeId]
    is_active: bool
    name: str
    type: str
    viewer_id: ViewerId
    binary_light_viewable: Optional[str] = None


@dataclass
class Linked(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    id: DataId
    binary_light_viewable: Optional[str] = None
    crs: Optional[LinkedCRS] = None
    mesh_components: Optional[List[LinkedMeshComponent]] = None


@dataclass
class ConvertGeographicResponseMeshComponent(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    boundaries: List[GeodeId]
    geode_id: GeodeId
    internals: List[GeodeId]
    is_active: bool
    name: str
    type: str
    viewer_id: ViewerId
    binary_light_viewable: Optional[str] = None


@dataclass
class ConvertGeographicResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    binary_light_viewable: Optional[str] = None
    crs: Optional[ConvertGeographicResponseCRS] = None
    linked: Optional[List[Linked]] = None
    mesh_components: Optional[List[ConvertGeographicResponseMeshComponent]] = None


convert_geographic_route = Route(
    schema=load_schema(Path(__file__)),
    params=ConvertGeographic,
    response=ConvertGeographicResponse,
)

__all__ = ["ConvertGeographic", "ConvertGeographicResponse", "convert_geographic_route"]
