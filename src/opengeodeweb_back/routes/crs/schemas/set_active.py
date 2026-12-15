from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_back.schema_types import CRS, DefaultCRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class SetActive(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs_name: str
    dimension: int
    id: DataId


@dataclass
class SetActiveResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    default_crs: DefaultCRS
    binary_light_viewable: str | None = None
    crs: CRS | None = None


set_active_route = Route(
    schema=load_schema(Path(__file__)),
    params=SetActive,
    response=SetActiveResponse,
)

__all__ = ["SetActive", "SetActiveResponse", "set_active_route"]
