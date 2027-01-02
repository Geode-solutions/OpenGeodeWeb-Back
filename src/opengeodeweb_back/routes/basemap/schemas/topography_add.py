from opengeodeweb_microservice.schema_types import DataId
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class TopographyAdd(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Add an online topography to the project, as it is: from then on it is exported as any
    other data, and the delete route of the basemaps refuses it. Answers 400 when the data is
    not an online topography, or was already added, and 404 when there is no such data.
    """
    id: DataId
    """Identifier of the online topography."""


@dataclass
class TopographyAddResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The surface added to the project."""

    id: DataId
    """Identifier of the surface, the one of the online topography."""


topography_add_route = Route(
    schema=load_schema(Path(__file__)),
    params=TopographyAdd,
    response=TopographyAddResponse,
)

__all__ = ["TopographyAdd", "TopographyAddResponse", "topography_add_route"]
