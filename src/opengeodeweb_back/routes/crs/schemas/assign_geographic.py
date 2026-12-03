from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_back.schema_types import CRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from typing import Optional, List
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class AssignGeographic(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    authority: str
    code: str
    id: DataId
    name: str
    linked_ids: Optional[List[DataId]] = None
    only_plausible: Optional[bool] = None


@dataclass
class Linked(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    id: DataId
    crs: Optional[CRS] = None
    implausible: Optional[bool] = None
    unsupported: Optional[bool] = None


@dataclass
class AssignGeographicResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    crs: Optional[CRS] = None
    implausible: Optional[bool] = None
    linked: Optional[List[Linked]] = None
    unsupported: Optional[bool] = None


assign_geographic_route = Route(
    schema=load_schema(Path(__file__)),
    params=AssignGeographic,
    response=AssignGeographicResponse,
)

__all__ = ["AssignGeographic", "AssignGeographicResponse", "assign_geographic_route"]
