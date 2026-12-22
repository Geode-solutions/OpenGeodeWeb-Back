# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

# Third party imports
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector

# Local application imports
from .geode_model import ComponentRegistry, GeodeModel

if TYPE_CHECKING:
    from collections.abc import Sequence

    import opengeode as og
    from opengeodeweb_microservice.database.data_types import GeodeModelType


class GeodePhysicalProblem(GeodeModel):
    """Physical problem of a simulation, set up on a model: not viewable, it has no components.

    It subclasses GeodeModel, like GeodeHorizonStack3D: the database only knows the image, mesh
    and model viewer types, and its type is listed among the model types. The overrides below
    give the empty values of a model without components.
    """

    physical_problem: og_geosciences.PhysicalProblem

    def __init__(self, physical_problem: og_geosciences.PhysicalProblem | None = None) -> None:
        self.physical_problem = (
            physical_problem if physical_problem is not None else og_geosciences.PhysicalProblem()
        )
        super().__init__(self.physical_problem)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeModelType:
        return "PhysicalProblem"

    @override
    def native_extension(self) -> str:
        return self.physical_problem.native_extension()

    @override
    @classmethod
    def is_3d(cls) -> bool:
        # It has no geometry: only the coordinate system routes read it, and it has none.
        # It is set up on a BRep, a 3D model, hence True.
        return True

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return False

    @override
    def builder(self) -> og_geosciences.PhysicalProblemBuilder:
        return og_geosciences.PhysicalProblemBuilder(self.physical_problem)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodePhysicalProblem]:
        return [GeodePhysicalProblem(obj) for obj in og_geosciences.load_physical_problem(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og_geosciences.physical_problem_additional_files(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og_geosciences.is_physical_problem_loadable(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og_geosciences.PhysicalProblemInputFactory.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og_geosciences.PhysicalProblemOutputFactory.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og_geosciences.physical_problem_object_priority(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og_geosciences.is_physical_problem_saveable(self.physical_problem, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og_geosciences.save_physical_problem(self.physical_problem, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return ""

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return ""

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        msg = "PhysicalProblem is not viewable: it has no bounding box viewable"
        raise NotImplementedError(msg)

    @override
    def mesh_components(self) -> ComponentRegistry:
        return {}

    @override
    def collection_components(self) -> ComponentRegistry:
        return {}

    @override
    def boundaries(self, component_id: og.uuid) -> list[og.ComponentID]:
        return []

    @override
    def internals(self, component_id: og.uuid) -> list[og.ComponentID]:
        return []

    @override
    def items(self, component_id: og.uuid) -> list[og.ComponentID]:
        return []

    @override
    def component(self, component_id: og.uuid) -> og.Component3D:
        msg = "PhysicalProblem has no mesh components"
        raise NotImplementedError(msg)

    @override
    def inspect(self) -> None:
        return None

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.ObjectValidity()

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "PhysicalProblem"
