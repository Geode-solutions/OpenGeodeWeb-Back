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
from .geode_model import ComponentRegistry, GeodeModel

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from opengeodeweb_microservice.database.data_types import GeodeModelType

    from .crs_coordinates import WireMesh


class GeodeWire(GeodeModel):
    wire: og.Wire

    def __init__(self, wire: og.Wire | None = None) -> None:
        self.wire = wire if wire is not None else og.Wire()
        super().__init__(self.wire)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeModelType:
        return "Wire"

    @override
    def native_extension(self) -> str:
        return self.wire.native_extension()

    @override
    @classmethod
    def is_3d(cls) -> bool:
        return True

    @override
    @classmethod
    def is_viewable(cls) -> bool:
        return True

    @override
    def builder(self) -> og.WireBuilder:
        return og.WireBuilder(self.wire)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodeWire]:
        return [GeodeWire(obj) for obj in og.load_wire(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og.wire_additional_files(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og.is_wire_loadable(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og.WireInputFactory.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og.WireOutputFactory.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og.wire_object_priority(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og.is_wire_saveable(self.wire, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og.save_wire(self.wire, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_wire(self.wire, filename_without_extension)

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_wire(self.wire, filename_without_extension)

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_wire(self.wire, filename_without_extension)

    @override
    def mesh_components(self) -> ComponentRegistry:
        return self.wire.mesh_components()

    @override
    def collection_components(self) -> ComponentRegistry:
        return self.wire.collection_components()

    @override
    def boundaries(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.wire.boundaries(component_id)

    @override
    def internals(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.wire.internals(component_id)

    @override
    def items(self, component_id: og.uuid) -> list[og.ComponentID]:
        return self.wire.items(component_id)

    @override
    def component(self, component_id: og.uuid) -> og.Component1D:
        return self.wire.wire_component(component_id)

    @override
    def inspect(self) -> object:
        return og_inspector.inspect_wire(self.wire)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        return og_inspector.is_wire_valid(self.wire)

    def _mesh_builders(
        self,
    ) -> Iterator[tuple[WireMesh, og.PointSetBuilder1D | og.EdgedCurveBuilder1D]]:
        # Wire meshes are 1D: their 3D position lives in the 3D CRS manager, not the main one.
        # Pass the components to the builder, not their uuid
        builder = self.builder()
        for corner in self.wire.corners():
            yield corner.mesh(), builder.corner_mesh_builder(corner)
        for line in self.wire.lines():
            yield line.mesh(), builder.line_mesh_builder(line)

    def has_position(self) -> bool:
        """Whether a component holds a 3D CRS: the others only know their measured depth."""
        return any(
            mesh.coordinate_reference_system_manager3D().nb_coordinate_reference_systems() > 0
            for mesh in self.crs_meshes()
        )

    def active_crs_names(self) -> set[str]:
        """The active 3D CRS of every component that has one: they may differ."""
        managers = (mesh.coordinate_reference_system_manager3D() for mesh in self.crs_meshes())
        return {
            manager.active_coordinate_reference_system_name()
            for manager in managers
            if manager.nb_coordinate_reference_systems() > 0
        }

    def position_points(self) -> list[og.Point3D]:
        """The vertices in the active 3D CRS, of the components that have one."""
        points: list[og.Point3D] = []
        for mesh in self.crs_meshes():
            manager = mesh.coordinate_reference_system_manager3D()
            if manager.nb_coordinate_reference_systems() > 0:
                crs = manager.active_coordinate_reference_system()
                points.extend(crs.point(vertex) for vertex in range(mesh.nb_vertices()))
        return points

    def crs_manager(self) -> og.CoordinateReferenceSystemManager3D:
        # Models have no CRS manager of their own, and some components may have no 3D CRS
        for mesh in self.crs_meshes():
            manager = mesh.coordinate_reference_system_manager3D()
            if manager.nb_coordinate_reference_systems() > 0:
                return manager
        msg = "Wire has no 3D CRS"
        raise ValueError(msg)

    def crs_meshes(self) -> list[WireMesh]:
        # Models have no CRS manager of their own: CRS live on every component mesh
        meshes: list[WireMesh] = []
        meshes.extend(corner.mesh() for corner in self.wire.corners())
        meshes.extend(line.mesh() for line in self.wire.lines())
        return meshes

    def set_active_crs(self, crs_name: str) -> None:
        self.set_active_crs_of_dimension(crs_name, 3)

    def set_active_crs_of_dimension(self, crs_name: str, dimension: int) -> None:
        for mesh, mesh_builder in self._mesh_builders():
            set_active_crs_of_dimension(mesh, mesh_builder, crs_name, dimension)

    def delete_crs(self, crs_name: str) -> None:
        for mesh, mesh_builder in self._mesh_builders():
            delete_crs_with_coordinates(
                mesh,
                mesh_builder.coordinate_reference_system_manager_builder3D(),
                crs_name,
                crs_manager=mesh.coordinate_reference_system_manager3D(),
            )

    def assign_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        og_geosciences.assign_wire_geographic_coordinate_system_info(
            self.wire, self.builder(), crs_name, info
        )

    def convert_crs(
        self, crs_name: str, info: og_geosciences.GeographicCoordinateSystemInfo
    ) -> None:
        og_geosciences.convert_wire_coordinate_reference_system(
            self.wire, self.builder(), crs_name, info
        )

    def move_active_crs(
        self, input_crs: og.CoordinateSystem2D, output_crs: og.CoordinateSystem2D
    ) -> None:
        """Move the points of the active 3D CRS from one XY frame to the other.

        In place: no binding registers a moved copy, as create_crs does on the other objects.
        """
        for mesh, mesh_builder in self._mesh_builders():
            manager = mesh.coordinate_reference_system_manager3D()
            if manager.nb_coordinate_reference_systems() == 0:
                continue
            crs_builder = mesh_builder.coordinate_reference_system_manager_builder3D()
            crs = crs_builder.active_coordinate_reference_system()
            for vertex in range(mesh.nb_vertices()):
                point = crs.point(vertex)
                moved = output_crs.global_coordinates(
                    input_crs.coordinates(og.Point2D([point.value(0), point.value(1)]))
                )
                crs.set_point(vertex, og.Point3D([moved.value(0), moved.value(1), point.value(2)]))

    @override
    @classmethod
    def loadable_family(cls) -> str:
        return "Wire"
