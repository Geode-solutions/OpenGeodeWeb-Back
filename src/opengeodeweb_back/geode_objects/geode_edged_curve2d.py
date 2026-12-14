# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector

# Local application imports
from .crs_coordinates import delete_crs_with_coordinates, set_active_crs_of_dimension
from .geode_graph import GeodeGraph

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_microservice.database.data_types import GeodeMeshType

    from .crs_coordinates import Mesh


class GeodeEdgedCurve2D(GeodeGraph):
    edged_curve: og.EdgedCurve2D

    def __init__(self, edged_curve: og.EdgedCurve2D | None = None) -> None:
        self.edged_curve = edged_curve if edged_curve is not None else og.EdgedCurve2D.create()
        super().__init__(self.edged_curve)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeMeshType:
        return "EdgedCurve2D"

    @override
    def native_extension(self) -> str:
        return self.edged_curve.native_extension()

    @override
    @classmethod
    def is_3d(cls) -> bool:
        return False

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return True

    @override
    def builder(self) -> og.EdgedCurveBuilder2D:
        return og.EdgedCurveBuilder2D.create(self.edged_curve)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodeEdgedCurve2D]:
        return [GeodeEdgedCurve2D(obj) for obj in og.load_edged_curve2D(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.edged_curve_additional_files2D(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_edged_curve_loadable2D(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.EdgedCurveInputFactory2D.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.EdgedCurveOutputFactory2D.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.edged_curve_object_priority2D(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_edged_curve_saveable2D(self.edged_curve, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_edged_curve2D(self.edged_curve, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_edged_curve2D(self.edged_curve, filename_without_extension)

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_edged_curve2D(
            self.edged_curve, filename_without_extension
        )

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_edged_curve2D(
            self.edged_curve, filename_without_extension
        )

    @override
    def inspect(self) -> og_inspector.EdgedCurveInspectionResult:
        return og_inspector.inspect_edged_curve2D(self.edged_curve)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.is_edged_curve_valid2D(self.edged_curve)

    def crs_manager(self) -> og.CoordinateReferenceSystemManager2D:
        return self.edged_curve.main_coordinate_reference_system_manager()

    def delete_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        delete_crs_with_coordinates(self.edged_curve, crs_builder, crs_name)

    def set_active_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        crs_builder.set_active_coordinate_reference_system(crs_name)

    def set_active_crs_of_dimension(self, crs_name: str, dimension: int) -> None:
        set_active_crs_of_dimension(self.edged_curve, self.builder(), crs_name, dimension)

    def crs_meshes(self) -> list[Mesh]:
        return [self.edged_curve]

    def assign_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.assign_edged_curve_geographic_coordinate_system_info2D(
            self.edged_curve, builder, crs_name, info
        )

    def convert_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.convert_edged_curve_coordinate_reference_system2D(
            self.edged_curve, builder, crs_name, info
        )

    def create_crs(
        self,
        crs_name: str,
        input_crs: og.CoordinateSystem2D,
        output_crs: og.CoordinateSystem2D,
    ) -> None:
        builder = self.builder()
        og.create_edged_curve_coordinate_system2D(
            self.edged_curve, builder, crs_name, input_crs, output_crs
        )
