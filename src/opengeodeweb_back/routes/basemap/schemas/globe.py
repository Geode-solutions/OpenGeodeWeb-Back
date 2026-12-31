from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class Globe(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Describe the satellite imagery of a web map: the credit to show on it and its deepest
    zoom. Its tiles come one by one from the basemap/tile route.
    """
    pass


@dataclass
class GlobeResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    attribution: str
    """Credit of the imagery provider, as plain text. It must stay visible on the map."""

    max_zoom: int
    """Deepest zoom level the imagery has tiles for, in the Web Mercator tile grid."""


globe_route = Route(
    schema=load_schema(Path(__file__)),
    params=Globe,
    response=GlobeResponse,
)

__all__ = ["Globe", "GlobeResponse", "globe_route"]
