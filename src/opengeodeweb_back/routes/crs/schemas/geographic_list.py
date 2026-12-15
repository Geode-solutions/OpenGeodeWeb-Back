from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_microservice.database.data_types import GeodeObjectType
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class GeographicList(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    geode_object_type: GeodeObjectType
    ids: list[DataId] | None = None


@dataclass
class CRSList(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    name: str
    fits: bool | None = None


@dataclass
class GeographicListResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs_list: list[CRSList]


geographic_list_route = Route(
    schema=load_schema(Path(__file__)),
    params=GeographicList,
    response=GeographicListResponse,
)

__all__ = ["GeographicList", "GeographicListResponse", "geographic_list_route"]
