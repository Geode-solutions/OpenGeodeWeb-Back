from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_microservice.database.data_types import GeodeObjectType
from opengeodeweb_back.schema_types import CRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class FittingList(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    geode_object_type: GeodeObjectType
    ids: list[DataId]


@dataclass
class FittingListResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs_list: list[CRS] | None = None


fitting_list_route = Route(
    schema=load_schema(Path(__file__)),
    params=FittingList,
    response=FittingListResponse,
)

__all__ = ["FittingList", "FittingListResponse", "fitting_list_route"]
