# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector

# Local application imports
from .crs_coordinates import delete_crs_with_coordinates, scale_z, set_active_crs_of_dimension
from .geode_vertex_set import GeodeVertexSet

if TYPE_CHECKING:
    from opengeodeweb_microservice.database.data_types import ViewerElementsType

    from .crs_coordinates import Mesh


class GeodeSolidMesh3D(GeodeVertexSet):
    solid_mesh: og.SolidMesh3D

    def __init__(self, solid_mesh: og.SolidMesh3D | None = None) -> None:
        self.solid_mesh = solid_mesh if solid_mesh is not None else og.SolidMesh3D()
        super().__init__(self.solid_mesh)

    @override
    @classmethod
    def is_3d(cls) -> bool:
        return True

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return True

    @override
    @classmethod
    def viewer_elements_type(cls) -> ViewerElementsType:
        return "polyhedra"

    @override
    def builder(self) -> og.SolidMeshBuilder3D:
        return og.SolidMeshBuilder3D.create(self.solid_mesh)

    @override
    def inspect(self) -> og_inspector.SolidInspectionResult:
        return og_inspector.inspect_solid3D(self.solid_mesh)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.is_solid_valid3D(self.solid_mesh)

    def crs_manager(self) -> og.CoordinateReferenceSystemManager3D:
        return self.solid_mesh.main_coordinate_reference_system_manager()

    def delete_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        delete_crs_with_coordinates(self.solid_mesh, crs_builder, crs_name)

    def set_active_crs(self, crs_name: str) -> None:
        crs_builder = self.builder().main_coordinate_reference_system_manager_builder()
        crs_builder.set_active_coordinate_reference_system(crs_name)

    def set_active_crs_of_dimension(self, crs_name: str, dimension: int) -> None:
        set_active_crs_of_dimension(self.solid_mesh, self.builder(), crs_name, dimension)

    def crs_meshes(self) -> list[Mesh]:
        return [self.solid_mesh]

    def assign_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.assign_solid_mesh_geographic_coordinate_system_info3D(
            self.solid_mesh, builder, crs_name, info
        )

    def convert_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        builder = self.builder()
        og_geosciences.convert_solid_mesh_coordinate_reference_system3D(
            self.solid_mesh, builder, crs_name, info
        )

    def create_crs(
        self,
        crs_name: str,
        input_crs: og.CoordinateSystem2D,
        output_crs: og.CoordinateSystem2D,
    ) -> None:
        builder = self.builder()
        og.create_solid_mesh_coordinate_system3D(
            self.solid_mesh, builder, crs_name, input_crs, output_crs
        )

    def scale_z(self, factor: float) -> None:
        scale_z(self.solid_mesh, self.builder(), factor)

    def polyhedron_attribute_manager(self) -> og.AttributeManager:
        return self.solid_mesh.polyhedron_attribute_manager()

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "SolidMesh"
