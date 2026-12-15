from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_back.schema_types import CRS, DefaultCRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class CRSList(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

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
class CRSListResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs_list: list[CRSListEntry]
    default_crs: DefaultCRS | None = None


crs_list_route = Route(
    schema=load_schema(Path(__file__)),
    params=CRSList,
    response=CRSListResponse,
)

__all__ = ["CRSList", "CRSListResponse", "crs_list_route"]
