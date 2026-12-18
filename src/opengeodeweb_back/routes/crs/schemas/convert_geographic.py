from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_back.schema_types import CRS, DefaultCRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class ConvertGeographic(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    id: DataId
    name: str
    linked_ids: list[DataId] | None = None


@dataclass
class Linked(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    id: DataId
    binary_light_viewable: str | None = None
    crs: CRS | None = None
    default_crs: DefaultCRS | None = None


@dataclass
class ConvertGeographicResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    binary_light_viewable: str | None = None
    crs: CRS | None = None
    default_crs: DefaultCRS | None = None
    linked: list[Linked] | None = None


convert_geographic_route = Route(
    schema=load_schema(Path(__file__)),
    params=ConvertGeographic,
    response=ConvertGeographicResponse,
)

__all__ = ["ConvertGeographic", "ConvertGeographicResponse", "convert_geographic_route"]
