# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og

from .geode_grid3d import GeodeGrid3D

# Local application imports
from .geode_solid_mesh3d import GeodeSolidMesh3D

if TYPE_CHECKING:
    from collections.abc import Sequence

    import opengeode_inspector as og_inspector
    from opengeodeweb_microservice.database.data_types import GeodeMeshType


class GeodeRegularGrid3D(GeodeSolidMesh3D, GeodeGrid3D):
    regular_grid: og.RegularGrid3D

    def __init__(self, regular_grid: og.RegularGrid3D | None = None) -> None:
        self.regular_grid = regular_grid if regular_grid is not None else og.RegularGrid3D.create()
        super().__init__(self.regular_grid)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeMeshType:
        return "RegularGrid3D"

    @override
    def native_extension(self) -> str:
        return self.regular_grid.native_extension()

    @override
    def builder(self) -> og.RegularGridBuilder3D:
        return og.RegularGridBuilder3D.create(self.regular_grid)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodeRegularGrid3D]:
        return [GeodeRegularGrid3D(obj) for obj in og.load_regular_grid3D(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.regular_grid_additional_files3D(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_regular_grid_loadable3D(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.RegularGridInputFactory3D.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.RegularGridOutputFactory3D.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.regular_grid_object_priority3D(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_regular_grid_saveable3D(self.regular_grid, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_regular_grid3D(self.regular_grid, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_regular_grid3D(self.regular_grid, filename_without_extension)

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_regular_grid3D(
            self.regular_grid, filename_without_extension
        )

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_regular_grid3D(
            self.regular_grid, filename_without_extension
        )

    @override
    def cell_attribute_manager(self) -> og.AttributeManager:
        return self.regular_grid.cell_attribute_manager()

    @override
    def inspect(self) -> og_inspector.SolidInspectionResult:
        return super().inspect()

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "Grid"
