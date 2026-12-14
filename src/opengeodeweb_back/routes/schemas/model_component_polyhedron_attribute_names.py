from opengeodeweb_microservice.schema_types import DataId, GeodeId
from opengeodeweb_back.schema_types import AttributeInfo, AttributeName
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class ModelComponentPolyhedronAttributeNames(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    component_ids: list[GeodeId]
    id: DataId


@dataclass
class ModelComponentPolyhedronAttributeNamesResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    attributes: list[AttributeInfo]


model_component_polyhedron_attribute_names_route = Route(
    schema=load_schema(Path(__file__)),
    params=ModelComponentPolyhedronAttributeNames,
    response=ModelComponentPolyhedronAttributeNamesResponse,
)

__all__ = ["ModelComponentPolyhedronAttributeNames", "ModelComponentPolyhedronAttributeNamesResponse", "model_component_polyhedron_attribute_names_route"]
