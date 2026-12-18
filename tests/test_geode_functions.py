# Standard library imports
from __future__ import annotations

from pathlib import Path

# Third party imports
import pytest
from opengeodeweb_microservice.database.data_types import GeodeObjectType_values

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.geode_objects import geode_objects
from opengeodeweb_back.geode_objects.geode_horizon_stack3d import GeodeHorizonStack3D
from opengeodeweb_back.geode_objects.geode_physical_problem import GeodePhysicalProblem
from tests.geode_functions_helpers import (
    allowed_objects,
    check_save_and_output_extensions,
    output_folder,
)

data_folder = Path(__file__).parent / "data"


def test_geode_objects() -> None:
    for geode_object_type in GeodeObjectType_values:
        assert geode_object_type in geode_objects


def test_horizon_stack_has_no_bounding_box_viewable() -> None:
    with pytest.raises(NotImplementedError):
        GeodeHorizonStack3D().save_bounding_box_viewable(str(output_folder / "bounding_box"))


def test_physical_problem_has_no_bounding_box_viewable() -> None:
    with pytest.raises(NotImplementedError):
        GeodePhysicalProblem().save_bounding_box_viewable(str(output_folder / "bounding_box"))


def test_physical_problem_keeps_its_id_and_model() -> None:
    physical_problem = GeodePhysicalProblem.load_one(str(data_folder / "test.og_phpb"))
    assert physical_problem.identifier.name() == "test"
    assert physical_problem.physical_problem.model_id().string() == (
        "00000000-4335-411d-8000-000079b34fe5"
    )
    assert not physical_problem.is_viewable()
    assert physical_problem.mesh_components() == {}


def test_input_output() -> None:
    for generic_geode_object in geode_objects.values():
        for input_extension in generic_geode_object.input_extensions():
            file_absolute_path = str(data_folder / f"test.{input_extension}")
            if generic_geode_object.is_loadable(file_absolute_path).value() == 0.0:
                continue
            for geode_object in generic_geode_object.load(file_absolute_path):
                check_save_and_output_extensions(geode_object, file_absolute_path)


def test_validate() -> None:
    # Test on BRep (uses is_brep_valid)
    brep_path = str(data_folder / "cube.og_brep")
    brep_object = geode_objects["BRep"].load_one(brep_path)
    brep_validity = brep_object.validate()
    assert type(brep_validity.nb_issues()) is int

    # Test on PointSet2D (uses is_pointset_valid2D)
    pts_path = str(data_folder / "test.og_pts2d")
    pts_object = geode_objects["PointSet2D"].load_one(pts_path)
    pts_validity = pts_object.validate()
    assert type(pts_validity.nb_issues()) is int

    # Test on CrossSection (uses is_section_valid)
    section_path = str(data_folder / "test.og_xsctn")
    section_object = geode_objects["CrossSection"].load_one(section_path)
    section_validity = section_object.validate()
    assert type(section_validity.nb_issues()) is int


def test_loadable_family() -> None:
    expected = {
        "VertexSet": "VertexSet",
        "PointSet2D": "PointSet",
        "PointSet3D": "PointSet",
        "Graph": "Graph",
        "EdgedCurve2D": "Graph",
        "EdgedCurve3D": "Graph",
        "PolygonalSurface2D": "SurfaceMesh",
        "PolygonalSurface3D": "SurfaceMesh",
        "TriangulatedSurface2D": "SurfaceMesh",
        "TriangulatedSurface3D": "SurfaceMesh",
        "PolyhedralSolid3D": "SolidMesh",
        "TetrahedralSolid3D": "SolidMesh",
        "HybridSolid3D": "SolidMesh",
        "RegularGrid2D": "Grid",
        "RegularGrid3D": "Grid",
        "LightRegularGrid2D": "Grid",
        "LightRegularGrid3D": "Grid",
        "RasterImage2D": "RasterImage",
        "RasterImage3D": "RasterImage",
        "BRep": "BRep",
        "StructuralModel": "BRep",
        "ImplicitStructuralModel": "BRep",
        "Section": "Section",
        "CrossSection": "Section",
        "ImplicitCrossSection": "Section",
        "HorizonStack3D": "HorizonsStack",
        "Wire": "Wire",
        "Well": "Wire",
        "PhysicalProblem": "PhysicalProblem",
    }
    assert set(expected) == set(geode_objects)
    for object_type, geode_object in geode_objects.items():
        assert geode_object.loadable_family() == expected[object_type]


def test_objects_to_load_mixed_vtu() -> None:
    allowed = allowed_objects(
        ("PolygonalSurface3D", "SurfaceMesh", 0.5, 0),
        ("TriangulatedSurface3D", "SurfaceMesh", 0.5, 1),
        ("PolyhedralSolid3D", "SolidMesh", 0.5, 0),
        ("TetrahedralSolid3D", "SolidMesh", 0.5, 2),
        ("HybridSolid3D", "SolidMesh", 0.5, 1),
    )
    assert geode_functions.objects_to_load(allowed) == [
        "TriangulatedSurface3D",
        "TetrahedralSolid3D",
    ]


def test_objects_to_load_json_curve_and_grid() -> None:
    allowed = allowed_objects(
        ("EdgedCurve3D", "Graph", 1.0, 1),
        ("RegularGrid3D", "Grid", 0.7, 1),
        ("LightRegularGrid3D", "Grid", 0.7, 3),
    )
    assert geode_functions.objects_to_load(allowed) == ["EdgedCurve3D", "LightRegularGrid3D"]


def test_objects_to_load_loadability_beats_priority() -> None:
    allowed = allowed_objects(
        ("RegularGrid3D", "Grid", 1.0, 0),
        ("LightRegularGrid3D", "Grid", 0.5, 9),
    )
    assert geode_functions.objects_to_load(allowed) == ["RegularGrid3D"]


def test_objects_to_load_dimensions_are_alternatives() -> None:
    allowed = allowed_objects(
        ("TriangulatedSurface2D", "SurfaceMesh", 1.0, 1),
        ("TriangulatedSurface3D", "SurfaceMesh", 1.0, 2),
    )
    assert geode_functions.objects_to_load(allowed) == ["TriangulatedSurface3D"]


def test_objects_to_load_single_content() -> None:
    allowed = allowed_objects(("BRep", "BRep", 1.0, 0))
    assert geode_functions.objects_to_load(allowed) == ["BRep"]


def test_objects_to_load_tie_gives_nothing() -> None:
    allowed = allowed_objects(
        ("EdgedCurve3D", "Graph", 1.0, 1),
        ("TriangulatedSurface2D", "SurfaceMesh", 1.0, 1),
        ("TriangulatedSurface3D", "SurfaceMesh", 1.0, 1),
    )
    assert geode_functions.objects_to_load(allowed) == []


def test_objects_to_load_nothing_loadable() -> None:
    allowed = allowed_objects(
        ("TriangulatedSurface3D", "SurfaceMesh", 0.0, 1),
        ("TetrahedralSolid3D", "SolidMesh", 0.0, 2),
    )
    assert geode_functions.objects_to_load(allowed) == []
    assert geode_functions.objects_to_load({}) == []


def test_objects_to_load_ignores_unloadable_family() -> None:
    allowed = allowed_objects(
        ("TriangulatedSurface3D", "SurfaceMesh", 1.0, 1),
        ("TetrahedralSolid3D", "SolidMesh", 0.0, 2),
    )
    assert geode_functions.objects_to_load(allowed) == ["TriangulatedSurface3D"]
