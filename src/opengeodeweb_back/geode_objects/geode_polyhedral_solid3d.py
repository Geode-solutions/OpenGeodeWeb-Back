# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og

# Local application imports
from .geode_solid_mesh3d import GeodeSolidMesh3D

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_microservice.database.data_types import GeodeMeshType


class GeodePolyhedralSolid3D(GeodeSolidMesh3D):
    polyhedral_solid: og.PolyhedralSolid3D

    def __init__(self, polyhedral_solid: og.PolyhedralSolid3D | None = None) -> None:
        self.polyhedral_solid = (
            polyhedral_solid if polyhedral_solid is not None else og.PolyhedralSolid3D.create()
        )
        super().__init__(self.polyhedral_solid)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeMeshType:
        return "PolyhedralSolid3D"

    @override
    def native_extension(self) -> str:
        return self.polyhedral_solid.native_extension()

    @override
    def builder(self) -> og.PolyhedralSolidBuilder3D:
        return og.PolyhedralSolidBuilder3D.create(self.polyhedral_solid)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodePolyhedralSolid3D]:
        return [GeodePolyhedralSolid3D(obj) for obj in og.load_polyhedral_solid3D(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.polyhedral_solid_additional_files3D(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_polyhedral_solid_loadable3D(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.PolyhedralSolidInputFactory3D.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.PolyhedralSolidOutputFactory3D.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.polyhedral_solid_object_priority3D(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_polyhedral_solid_saveable3D(self.polyhedral_solid, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_polyhedral_solid3D(self.polyhedral_solid, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_polyhedral_solid3D(
            self.polyhedral_solid, filename_without_extension
        )

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_polyhedral_solid3D(
            self.polyhedral_solid, filename_without_extension
        )

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_polyhedral_solid3D(
            self.polyhedral_solid, filename_without_extension
        )
