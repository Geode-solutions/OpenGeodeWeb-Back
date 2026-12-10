# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector

# Local application imports
from .crs_coordinates import delete_crs_with_coordinates
from .geode_model import ComponentRegistry, GeodeModel

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opengeodeweb_microservice.database.data_types import GeodeModelType

    from .crs_coordinates import Mesh


class GeodeSection(GeodeModel):
    section: og.Section

    def __init__(self, section: og.Section | None = None) -> None:
        self.section = section if section is not None else og.Section()
        super().__init__(self.section)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeModelType:
        return "Section"

    @override
    def native_extension(self) -> str:
        return self.section.native_extension()

    @override
    @classmethod
    def is_3d(cls) -> bool:
        return False

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return True

    @override
    def builder(self) -> og.SectionBuilder:
        return og.SectionBuilder(self.section)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodeSection]:
        return [GeodeSection(obj) for obj in og.load_section(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.section_additional_files(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_section_loadable(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.SectionInputFactory.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.SectionOutputFactory.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.section_object_priority(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_section_saveable(self.section, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_section(self.section, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_section(self.section, filename_without_extension)

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_section(self.section, filename_without_extension)

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_section(
            self.section, filename_without_extension
        )

    @override
    def mesh_components(self) -> ComponentRegistry:
        return self.section.mesh_components()

    @override
    def collection_components(self) -> ComponentRegistry:
        return self.section.collection_components()

    @override
    def boundaries(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.section.boundaries(component_id)

    @override
    def internals(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.section.internals(component_id)

    @override
    def items(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.section.items(component_id)

    @override
    def component(self, component_id: og.uuid) -> og.Component2D:
        return self.section.section_component(component_id)

    @override
    def inspect(self) -> og_inspector.SectionInspectionResult:
        return og_inspector.inspect_section(self.section)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.is_section_valid(self.section)

    def crs_manager(self) -> og.CoordinateReferenceSystemManager2D:
        # Models have no CRS manager of their own: CRS are assigned to every component mesh
        for components in (
            self.section.corners(),
            self.section.lines(),
            self.section.surfaces(),
        ):
            for component in components:
                return component.mesh().main_coordinate_reference_system_manager()
        msg = "Section has no mesh component"
        raise ValueError(msg)

    def delete_crs(self, crs_name: str) -> None:
        # Models have no CRS manager of their own: the CRS lives on every component mesh
        builder = self.builder()
        for corner in self.section.corners():
            crs_builder = builder.corner_mesh_builder(
                corner
            ).main_coordinate_reference_system_manager_builder()
            delete_crs_with_coordinates(corner.mesh(), crs_builder, crs_name)
        for line in self.section.lines():
            crs_builder = builder.line_mesh_builder(
                line
            ).main_coordinate_reference_system_manager_builder()
            delete_crs_with_coordinates(line.mesh(), crs_builder, crs_name)
        for surface in self.section.surfaces():
            crs_builder = builder.surface_mesh_builder(
                surface
            ).main_coordinate_reference_system_manager_builder()
            delete_crs_with_coordinates(surface.mesh(), crs_builder, crs_name)

    def set_active_crs(self, crs_name: str) -> None:
        # Models have no CRS manager of their own: activate the CRS on every component mesh
        builder = self.builder()
        for corner in self.section.corners():
            crs_builder = builder.corner_mesh_builder(
                corner
            ).main_coordinate_reference_system_manager_builder()
            crs_builder.set_active_coordinate_reference_system(crs_name)
        for line in self.section.lines():
            crs_builder = builder.line_mesh_builder(
                line
            ).main_coordinate_reference_system_manager_builder()
            crs_builder.set_active_coordinate_reference_system(crs_name)
        for surface in self.section.surfaces():
            crs_builder = builder.surface_mesh_builder(
                surface
            ).main_coordinate_reference_system_manager_builder()
            crs_builder.set_active_coordinate_reference_system(crs_name)

    def crs_meshes(self) -> list[Mesh]:
        # Models have no CRS manager of their own: CRS live on every component mesh
        meshes: list[Mesh] = []
        meshes.extend(corner.mesh() for corner in self.section.corners())
        meshes.extend(line.mesh() for line in self.section.lines())
        meshes.extend(surface.mesh() for surface in self.section.surfaces())
        return meshes

    def assign_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.assign_section_geographic_coordinate_system_info(
            self.section, builder, crs_name, info
        )

    def convert_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.convert_section_coordinate_reference_system(
            self.section, builder, crs_name, info
        )

    def create_crs(
        self,
        crs_name: str,
        input_crs: og.CoordinateSystem2D,
        output_crs: og.CoordinateSystem2D,
    ) -> None:
        builder = self.builder()
        og.create_section_coordinate_system(self.section, builder, crs_name, input_crs, output_crs)

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "Section"
