from opengeodeweb_back.schema_types import AttributeName
from opengeodeweb_microservice.schema_types import DataId, GeodeId
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class ModelComponentPolygonAttributeRange(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    attribute_name: AttributeName
    component_ids: list[GeodeId]
    id: DataId


@dataclass
class ModelComponentPolygonAttributeRangeResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    max_values: list[float]
    min_values: list[float]
    no_data: bool


model_component_polygon_attribute_range_route = Route(
    schema=load_schema(Path(__file__)),
    params=ModelComponentPolygonAttributeRange,
    response=ModelComponentPolygonAttributeRangeResponse,
)

__all__ = ["ModelComponentPolygonAttributeRange", "ModelComponentPolygonAttributeRangeResponse", "model_component_polygon_attribute_range_route"]
