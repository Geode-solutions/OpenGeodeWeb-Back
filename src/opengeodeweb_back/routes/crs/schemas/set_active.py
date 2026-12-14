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
class CRSListEntry(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    active: bool
    dimension: int
    name: str
    crs_info: CRS | None = None


@dataclass
class SetActiveResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs_list: list[CRSListEntry]
    binary_light_viewable: str | None = None
    crs: CRS | None = None
    default: DefaultCRS | None = None
    default_crs: DefaultCRS | None = None


set_active_route = Route(
    schema=load_schema(Path(__file__)),
    params=SetActive,
    response=SetActiveResponse,
)

__all__ = ["SetActive", "SetActiveResponse", "set_active_route"]
