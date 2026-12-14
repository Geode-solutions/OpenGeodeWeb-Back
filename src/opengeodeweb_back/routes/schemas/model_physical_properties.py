from opengeodeweb_microservice.schema_types import DataId, GeodeId
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from enum import Enum
from dataclasses import dataclass


@dataclass
class ModelPhysicalProperties(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    id: DataId


class ComponentType(Enum):
    BLOCK = "Block"
    CORNER = "Corner"
    LINE = "Line"
    SURFACE = "Surface"


@dataclass
class PhysicalPropertyComponent(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    geode_id: GeodeId
    max_values: list[float | None]
    min_values: list[float | None]


class ElementType(Enum):
    EDGE = "edge"
    POLYGON = "polygon"
    POLYHEDRON = "polyhedron"
    VERTEX = "vertex"


@dataclass
class PhysicalProperty(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    attribute_id: str
    attribute_name: str
    component_type: ComponentType
    components: list[PhysicalPropertyComponent]
    element_type: ElementType
    name: str
    nb_items: int


@dataclass
class ModelPhysicalPropertiesResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    physical_properties: list[PhysicalProperty]


model_physical_properties_route = Route(
    schema=load_schema(Path(__file__)),
    params=ModelPhysicalProperties,
    response=ModelPhysicalPropertiesResponse,
)

__all__ = ["ModelPhysicalProperties", "ModelPhysicalPropertiesResponse", "model_physical_properties_route"]
