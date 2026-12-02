# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og

# Local application imports
from .geode_surface_mesh3d import GeodeSurfaceMesh3D

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_microservice.database.data_types import GeodeMeshType


class GeodePolygonalSurface3D(GeodeSurfaceMesh3D):
    polygonal_surface: og.PolygonalSurface3D

    def __init__(self, polygonal_surface: og.PolygonalSurface3D | None = None) -> None:
        self.polygonal_surface = (
            polygonal_surface if polygonal_surface is not None else og.PolygonalSurface3D.create()
        )
        super().__init__(self.polygonal_surface)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeMeshType:
        return "PolygonalSurface3D"

    @override
    def native_extension(self) -> str:
        return self.polygonal_surface.native_extension()

    @override
    def builder(self) -> og.PolygonalSurfaceBuilder3D:
        return og.PolygonalSurfaceBuilder3D.create(self.polygonal_surface)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodePolygonalSurface3D]:
        return [GeodePolygonalSurface3D(obj) for obj in og.load_polygonal_surface3D(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.polygonal_surface_additional_files3D(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_polygonal_surface_loadable3D(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.PolygonalSurfaceInputFactory3D.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.PolygonalSurfaceOutputFactory3D.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.polygonal_surface_object_priority3D(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_polygonal_surface_saveable3D(self.polygonal_surface, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_polygonal_surface3D(self.polygonal_surface, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_polygonal_surface3D(
            self.polygonal_surface, filename_without_extension
        )

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_polygonal_surface3D(
            self.polygonal_surface, filename_without_extension
        )

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_polygonal_surface3D(
            self.polygonal_surface, filename_without_extension
        )
