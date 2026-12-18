# Standard library imports
from __future__ import annotations

from typing import Protocol

# Third party imports
import opengeode as og
import opengeode_geosciences as og_geosciences

Mesh = (
    og.PointSet2D
    | og.PointSet3D
    | og.EdgedCurve2D
    | og.EdgedCurve3D
    | og.SurfaceMesh2D
    | og.SurfaceMesh3D
    | og.SolidMesh3D
)
# Wire meshes are 1D: their 3D position lives in their 3D CRS manager
WireMesh = og.PointSet1D | og.EdgedCurve1D
CrsManager = (
    og.CoordinateReferenceSystemManager1D
    | og.CoordinateReferenceSystemManager2D
    | og.CoordinateReferenceSystemManager3D
)
CrsBuilder = (
    og.CoordinateReferenceSystemManagerBuilder2D | og.CoordinateReferenceSystemManagerBuilder3D
)
Mesh2D = og.PointSet2D | og.EdgedCurve2D | og.SurfaceMesh2D
MeshBuilder2D = og.PointSetBuilder2D | og.EdgedCurveBuilder2D | og.SurfaceMeshBuilder2D
Mesh3D = og.PointSet3D | og.EdgedCurve3D | og.SurfaceMesh3D | og.SolidMesh3D
MeshBuilder3D = (
    og.PointSetBuilder3D | og.EdgedCurveBuilder3D | og.SurfaceMeshBuilder3D | og.SolidMeshBuilder3D
)


class CrsMeshBuilder(Protocol):
    """Any mesh builder: it builds the CRS managers of the three dimensions."""

    def coordinate_reference_system_manager_builder1D(  # noqa: N802 named by the bindings
        self,
    ) -> og.CoordinateReferenceSystemManagerBuilder1D: ...

    def coordinate_reference_system_manager_builder2D(  # noqa: N802 named by the bindings
        self,
    ) -> og.CoordinateReferenceSystemManagerBuilder2D: ...

    def coordinate_reference_system_manager_builder3D(  # noqa: N802 named by the bindings
        self,
    ) -> og.CoordinateReferenceSystemManagerBuilder3D: ...


def crs_manager_of_dimension(mesh: Mesh | WireMesh, dimension: int) -> CrsManager:
    """The CRS manager of a dimension, whatever the dimension of the mesh."""
    if dimension == 1:
        return mesh.coordinate_reference_system_manager1D()
    if dimension == 2:  # noqa: PLR2004 a dimension
        return mesh.coordinate_reference_system_manager2D()
    return mesh.coordinate_reference_system_manager3D()


def manager_dimension(manager: CrsManager) -> int:
    """The dimension of the coordinates a CRS manager holds."""
    if isinstance(manager, og.CoordinateReferenceSystemManager1D):
        return 1
    if isinstance(manager, og.CoordinateReferenceSystemManager2D):
        return 2
    return 3


def set_active_crs_of_dimension(
    mesh: Mesh | WireMesh, mesh_builder: CrsMeshBuilder, crs_name: str, dimension: int
) -> None:
    """Make crs_name the active CRS of its dimension: meshes lacking it are left as they are."""
    if not crs_manager_of_dimension(mesh, dimension).coordinate_reference_system_exists(crs_name):
        return
    crs_builder: (
        og.CoordinateReferenceSystemManagerBuilder1D
        | og.CoordinateReferenceSystemManagerBuilder2D
        | og.CoordinateReferenceSystemManagerBuilder3D
    )
    if dimension == 1:
        crs_builder = mesh_builder.coordinate_reference_system_manager_builder1D()
    elif dimension == 2:  # noqa: PLR2004 a dimension
        crs_builder = mesh_builder.coordinate_reference_system_manager_builder2D()
    else:
        crs_builder = mesh_builder.coordinate_reference_system_manager_builder3D()
    crs_builder.set_active_coordinate_reference_system(crs_name)


def _coordinates_name(
    crs: (
        og.CoordinateReferenceSystem1D
        | og.CoordinateReferenceSystem2D
        | og.CoordinateReferenceSystem3D
    ),
) -> str | None:
    # A geographic CRS stores its coordinates in a vertex attribute named after the CRS
    if isinstance(
        crs,
        og_geosciences.GeographicCoordinateSystem2D | og_geosciences.GeographicCoordinateSystem3D,
    ):
        return crs.info().name
    return None


def delete_crs_with_coordinates(
    mesh: Mesh | WireMesh,
    crs_builder: CrsBuilder,
    crs_name: str,
    *,
    crs_manager: CrsManager | None = None,
) -> None:
    """Delete an inactive CRS and its coordinates: each conversion stores new ones.

    crs_manager defaults to the main one of the mesh, and must match crs_builder.
    """
    if crs_manager is None:
        crs_manager = mesh.main_coordinate_reference_system_manager()
    # Model components may not all hold the same CRS
    if not crs_manager.coordinate_reference_system_exists(crs_name):
        return
    coordinates_name = _coordinates_name(crs_manager.find_coordinate_reference_system(crs_name))
    active_name = _coordinates_name(crs_manager.active_coordinate_reference_system())
    crs_builder.delete_coordinate_reference_system(crs_name)
    # Attributes are only found by name: keep them when the active CRS shares it
    if coordinates_name is None or coordinates_name == active_name:
        return
    attribute_manager = mesh.vertex_attribute_manager()
    for attribute_id in attribute_manager.attribute_ids_matching_name(coordinates_name) or []:
        attribute_manager.delete_attribute(attribute_id)


def scale_z(mesh: Mesh3D, builder: MeshBuilder3D, factor: float) -> None:
    """Scale the active coordinates along Z around Z = 0."""
    for vertex in range(mesh.nb_vertices()):
        point = mesh.point(vertex)
        builder.set_point(
            vertex, og.Point3D([point.value(0), point.value(1), point.value(2) * factor])
        )
