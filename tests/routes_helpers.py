"""Helpers of the route tests: model components, attributes and physical properties."""

from __future__ import annotations

# Standard library imports
import math
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import opengeode as og

# Local application imports
from opengeodeweb_back import test_utils

if TYPE_CHECKING:
    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

DATA_FOLDER = Path(__file__).resolve().parent / "data"
POROSITY = 0.25


def load_brep_components(client: FlaskClient) -> tuple[str, dict[str, list[str]]]:
    """Load cube.og_brep and return (model_id, {component_type: [geode_id, ...]})."""
    [model] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    model_id: str = model["id"]
    mesh_components: list[dict[str, object]] = model["mesh_components"]
    by_type: dict[str, list[str]] = {}
    for mesh_component in mesh_components:
        component_type = mesh_component["type"]
        geode_id = mesh_component["geode_id"]
        assert isinstance(component_type, str)
        assert isinstance(geode_id, str)
        by_type.setdefault(component_type, []).append(geode_id)
    return model_id, by_type


def assert_attributes_response(response: TestResponse) -> None:
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert isinstance(attributes, list)
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute
        assert "time_steps" in attribute
        assert isinstance(attribute["time_steps"], list)


PHYSICAL_PROPERTIES_FILE = "cube_physical_properties.og_brep"


def write_physical_properties_brep(path: Path) -> None:
    """cube.og_brep with a porosity on its Block and a displacement on two of its Surfaces.

    The displacement attribute is named "displacement", not like the physical property, and
    its x and z components are free (NaN). The last Surface also carries it, on its vertices
    instead of its polygons: the route leaves it out.
    """
    [brep] = og.load_brep(str(path.parent / "cube.og_brep"))
    builder = og.BRepBuilder(brep)

    porosity_id = og.uuid()
    porosity_values = og.AttributeValuesDouble()
    porosity_values.default_value = POROSITY
    for block in brep.blocks():
        block.mesh().polyhedron_attribute_manager().create_attribute_variable_double(
            "porosity", porosity_id, porosity_values, og.AttributeProperties()
        )
    builder.set_physical_property(
        og.PhysicalPropertyName.porosity, og.Block3D.component_type_static(), porosity_id
    )

    displacement_id = og.uuid()
    displacement_values = og.AttributeValuesArrayDouble3()
    displacement_values.default_value = [math.nan, 0.0, math.nan]
    surfaces = list(brep.surfaces())
    for surface in surfaces[:2]:
        surface.mesh().polygon_attribute_manager().create_attribute_variable_arraydouble3(
            "displacement", displacement_id, displacement_values, og.AttributeProperties()
        )
    surfaces[-1].mesh().vertex_attribute_manager().create_attribute_variable_arraydouble3(
        "displacement", displacement_id, displacement_values, og.AttributeProperties()
    )
    builder.set_physical_property(
        og.PhysicalPropertyName.boundary_displacement,
        og.Surface3D.component_type_static(),
        displacement_id,
    )
    og.save_brep(brep, str(path))
