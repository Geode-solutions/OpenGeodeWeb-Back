from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class Maps(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    pass


@dataclass
class MapSource(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    country: str
    exportable: bool
    host: str
    id: str
    provider: str


@dataclass
class MapSources(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    map: str
    sources: list[MapSource]


@dataclass
class MapsResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    maps: list[MapSources]


maps_route = Route(
    schema=load_schema(Path(__file__)),
    params=Maps,
    response=MapsResponse,
)

__all__ = ["Maps", "MapsResponse", "maps_route"]
