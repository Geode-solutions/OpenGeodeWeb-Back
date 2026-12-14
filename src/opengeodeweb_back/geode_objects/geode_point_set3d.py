# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector

# Local application imports
from .crs_coordinates import delete_crs_with_coordinates, scale_z, set_active_crs_of_dimension
from .geode_vertex_set import GeodeVertexSet

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_microservice.database.data_types import GeodeMeshType

    from .crs_coordinates import Mesh


class GeodePointSet3D(GeodeVertexSet):
    point_set: og.PointSet3D

    def __init__(self, point_set: og.PointSet3D | None = None) -> None:
        self.point_set = point_set if point_set is not None else og.PointSet3D.create()
        super().__init__(self.point_set)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeMeshType:
        return "PointSet3D"

    @override
    def native_extension(self) -> str:
        return self.point_set.native_extension()

    @override
    @classmethod
    def is_3d(cls) -> bool:
        return True

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return True

    @override
    def builder(self) -> og.PointSetBuilder3D:
        return og.PointSetBuilder3D.create(self.point_set)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodePointSet3D]:
        return [GeodePointSet3D(obj) for obj in og.load_point_set3D(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.point_set_additional_files3D(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_point_set_loadable3D(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.PointSetInputFactory3D.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.PointSetOutputFactory3D.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.point_set_object_priority3D(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_point_set_saveable3D(self.point_set, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_point_set3D(self.point_set, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_point_set3D(self.point_set, filename_without_extension)

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_point_set3D(self.point_set, filename_without_extension)

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_point_set3D(
            self.point_set, filename_without_extension
        )

    @override
    def inspect(self) -> og_inspector.PointSetInspectionResult:
        return og_inspector.inspect_point_set3D(self.point_set)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.is_pointset_valid3D(self.point_set)

    def crs_manager(self) -> og.CoordinateReferenceSystemManager3D:
        return self.point_set.main_coordinate_reference_system_manager()

    def delete_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        delete_crs_with_coordinates(self.point_set, crs_builder, crs_name)

    def set_active_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        crs_builder.set_active_coordinate_reference_system(crs_name)

    def set_active_crs_of_dimension(self, crs_name: str, dimension: int) -> None:
        set_active_crs_of_dimension(self.point_set, self.builder(), crs_name, dimension)

    def crs_meshes(self) -> list[Mesh]:
        return [self.point_set]

    def assign_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.assign_point_set_geographic_coordinate_system_info3D(
            self.point_set, builder, crs_name, info
        )

    def convert_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.convert_point_set_coordinate_reference_system3D(
            self.point_set, builder, crs_name, info
        )

    def create_crs(
        self,
        crs_name: str,
        input_crs: og.CoordinateSystem2D,
        output_crs: og.CoordinateSystem2D,
    ) -> None:
        builder = self.builder()
        og.create_point_set_coordinate_system3D(
            self.point_set, builder, crs_name, input_crs, output_crs
        )

    def scale_z(self, factor: float) -> None:
        scale_z(self.point_set, self.builder(), factor)

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "PointSet"
