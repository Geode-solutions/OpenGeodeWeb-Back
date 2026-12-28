from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import Route, load_schema, print_dataclass

from opengeodeweb_back.schema_types import Filename


@dataclass
class ImportProject(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    filename: Filename | None = None


@dataclass
class ImportProjectResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    snapshot: dict[str, Any]


import_project_route = Route(
    schema=load_schema(Path(__file__)),
    params=ImportProject,
    response=ImportProjectResponse,
)

__all__ = ["ImportProject", "ImportProjectResponse", "import_project_route"]
