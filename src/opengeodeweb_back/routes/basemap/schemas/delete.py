from opengeodeweb_microservice.schema_types import DataId
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class Delete(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Delete a basemap or an online topography. Answers 400 for any other data, a topography
    added to the project included unless asked, and 404 when there is no such data.
    """
    id: DataId
    """Identifier of the data to delete."""

    added: bool | None = None
    """Whether a topography added to the project is deleted too: what topography_add did is
    undone when it cannot be shown.
    """


@dataclass
class DeleteResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The deleted data."""

    id: DataId
    """Identifier of the deleted data."""


delete_route = Route(
    schema=load_schema(Path(__file__)),
    params=Delete,
    response=DeleteResponse,
)

__all__ = ["Delete", "DeleteResponse", "delete_route"]
