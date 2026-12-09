from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_back.schema_types import ComponentLightViewable
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from typing import List
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class LightViewable(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    id: DataId


@dataclass
class LightViewableResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    binary_light_viewable: str | None = None
    mesh_components: List[ComponentLightViewable] | None = None


light_viewable_route = Route(
    schema=load_schema(Path(__file__)),
    params=LightViewable,
    response=LightViewableResponse,
)

__all__ = ["LightViewable", "LightViewableResponse", "light_viewable_route"]
