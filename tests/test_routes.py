from __future__ import annotations

# Standard library imports
import base64
import contextlib
import json
import math
import os
import shutil
import sqlite3
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import opengeode as og
import pytest
from opengeodeweb_microservice.database import connection
from opengeodeweb_microservice.database.connection import get_session

# Local application imports
from opengeodeweb_microservice.database.data import Data

from opengeodeweb_back import geode_functions, test_utils, utils_functions
from opengeodeweb_back.geode_objects.geode_edged_curve3d import (
    GeodeEdgedCurve3D,
)
from opengeodeweb_back.geode_objects.geode_polygonal_surface3d import (
    GeodePolygonalSurface3D,
)
from opengeodeweb_back.geode_objects.geode_polyhedral_solid3d import (
    GeodePolyhedralSolid3D,
)
from opengeodeweb_back.geode_objects.geode_regular_grid2d import (
    GeodeRegularGrid2D,
)
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from opengeodeweb_back.routes.blueprint_routes import extract_valid_attribute_values

if TYPE_CHECKING:
    from collections.abc import Generator

    from flask.testing import FlaskClient
    from werkzeug.test import TestResponse

base_dir = Path(__file__).resolve().parent
data_dir = base_dir / "data"
DUMMY_GEODE_ID = "00000000-0000-0000-0000-000000000000"


def test_allowed_files(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/allowed_files"

    def get_full_data() -> test_utils.JsonData:
        return {}

    json = get_full_data()
    response = client.post(route, json=json)
    assert response.status_code == 200
    extensions = response.get_json()["data_extensions"]
    assert type(extensions) is list
    for extension in extensions:
        assert type(extension) is str
    time_series_extensions = response.get_json()["time_series_extensions"]
    assert "pvd" in time_series_extensions
    assert "pvd" not in extensions

    # Test all params
    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_allowed_objects(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/allowed_objects"

    def get_full_data() -> test_utils.JsonData:
        return {
            "filename": "corbi.og_brep",
        }

    # Normal test with filename 'corbi.og_brep'
    response = client.post(route, json=get_full_data())
    assert response.status_code == 200
    allowed_objects = response.get_json()["allowed_objects"]
    assert type(allowed_objects) is dict
    for allowed_object in allowed_objects:
        assert type(allowed_object) is str

    assert allowed_objects["BRep"]["loadable_family"] == "BRep"
    assert response.get_json()["objects_to_load"] == ["BRep"]

    # Test all params
    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_allowed_objects_multi_content(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/allowed_objects"
    response = client.post(route, json={"filename": "mixed_polygons_polyhedra.vtu"})
    assert response.status_code == 200
    body = response.get_json()
    assert body["allowed_objects"]["TriangulatedSurface3D"]["loadable_family"] == "SurfaceMesh"
    assert body["allowed_objects"]["TetrahedralSolid3D"]["loadable_family"] == "SolidMesh"
    assert body["objects_to_load"] == ["TriangulatedSurface3D", "TetrahedralSolid3D"]


def test_allowed_objects_single_content(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/allowed_objects"
    response = client.post(route, json={"filename": "polyhedron_attribute.vtu"})
    assert response.status_code == 200
    assert response.get_json()["objects_to_load"] == ["HybridSolid3D"]


def test_upload_file(client: FlaskClient) -> None:
    test_utils.check_upload_file(client, "test.og_brep")


def test_upload_file_raw(client: FlaskClient) -> None:
    filename: str = "test.og_brep"
    file_bytes = (data_dir / filename).read_bytes()

    raw_filename = "raw_upload_test.og_brep"
    response = client.put(
        f"/opengeodeweb_back/upload_file?filename={raw_filename}",
        data=file_bytes,
        content_type="application/octet-stream",
    )
    assert response.status_code == 201

    uploaded_path = data_dir / raw_filename
    try:
        assert uploaded_path.read_bytes() == file_bytes
    finally:
        uploaded_path.unlink()


def test_upload_file_raw_missing_filename(client: FlaskClient) -> None:
    response = client.put(
        "/opengeodeweb_back/upload_file",
        data=b"some raw bytes",
        content_type="application/octet-stream",
    )
    assert response.status_code == 400


def test_upload_file_chunked(client: FlaskClient) -> None:
    filename: str = "test.og_brep"
    file_bytes = (data_dir / filename).read_bytes()

    chunk_filename = "chunked_upload_test.og_brep"
    chunk_size = max(1, len(file_bytes) // 3)
    chunks = [
        file_bytes[index : index + chunk_size] for index in range(0, len(file_bytes), chunk_size)
    ]
    total_chunks = len(chunks)

    uploaded_path = data_dir / chunk_filename
    try:
        for chunk_index, chunk in enumerate(chunks):
            response = client.put(
                f"/opengeodeweb_back/upload_file"
                f"?filename={chunk_filename}"
                f"&chunk_index={chunk_index}"
                f"&total_chunks={total_chunks}",
                data=chunk,
                content_type="application/octet-stream",
            )
            if chunk_index < total_chunks - 1:
                assert response.status_code == 200
                assert not uploaded_path.exists()
            else:
                assert response.status_code == 201

        assert uploaded_path.read_bytes() == file_bytes
    finally:
        uploaded_path.unlink(missing_ok=True)
        uploaded_path.with_name(f"{uploaded_path.name}.part").unlink(missing_ok=True)


def test_upload_file_chunked_invalid_chunk_index(client: FlaskClient) -> None:
    response = client.put(
        "/opengeodeweb_back/upload_file"
        "?filename=invalid_chunk_index.og_brep"
        "&chunk_index=2"
        "&total_chunks=2",
        data=b"some raw bytes",
        content_type="application/octet-stream",
    )
    assert response.status_code == 400


def test_data_missing_files(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/data_missing_files"

    def get_full_data() -> test_utils.JsonData:
        return {
            "geode_object_type": "BRep",
            "filename": "test.og_brep",
        }

    json = get_full_data()
    response = client.post(route, json=json)
    assert response.status_code == 200
    has_missing_files = response.get_json()["has_missing_files"]
    mandatory_files = response.get_json()["mandatory_files"]
    additional_files = response.get_json()["additional_files"]
    assert type(has_missing_files) is bool
    assert type(mandatory_files) is list
    assert type(additional_files) is list

    # Test all params
    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_validate_object(client: FlaskClient) -> None:
    [model] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    model_id = model["id"]
    response = client.post("/opengeodeweb_back/validate", json={"id": model_id})
    assert response.status_code == 200
    json_data = response.get_json()
    assert json_data["is_valid"] is True
    assert json_data["nb_issues"] == 0
    assert type(json_data["issues"]) is list


def test_validate_invalid_object(client: FlaskClient) -> None:
    [model] = test_utils.check_save_viewable_file(
        client, "BRep", "wrong_boundary_surface_model.og_brep"
    )
    model_id = model["id"]
    response = client.post("/opengeodeweb_back/validate", json={"id": model_id})
    assert response.status_code == 200
    json_data = response.get_json()
    assert json_data["is_valid"] is False
    # Since opengeode-inspector 6.21, the wrong boundary surface also opens its blocks
    # And is not linked to another boundary surface by a line
    assert json_data["nb_issues"] == 3
    assert type(json_data["issues"]) is list


def test_geode_objects_and_output_extensions(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/geode_objects_and_output_extensions"

    def get_full_data() -> test_utils.JsonData:
        return {
            "geode_object_type": "BRep",
            "filename": "corbi.og_brep",
        }

    response = client.post(route, json=get_full_data())

    assert response.status_code == 200
    geode_objects_and_output_extensions = response.get_json()["geode_objects_and_output_extensions"]
    assert type(geode_objects_and_output_extensions) is dict
    for values in geode_objects_and_output_extensions.values():
        assert type(values) is dict
        for value in values.values():
            assert type(value) is bool

    # Test all params
    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_light_viewable_mesh(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/light_viewable"
    [item] = test_utils.check_save_viewable_file(client, "PolygonalSurface3D", "test.og_psf3d")

    def get_full_data() -> test_utils.JsonData:
        return {"id": item["id"]}

    response = client.post(route, json=get_full_data())
    assert response.status_code == 200
    light_viewable = base64.b64decode(response.get_json()["binary_light_viewable"], validate=True)
    assert b'type="PolyData"' in light_viewable
    assert "mesh_components" not in response.get_json()
    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_light_viewable_model(client: FlaskClient) -> None:
    [item] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    response = client.post("/opengeodeweb_back/light_viewable", json={"id": item["id"]})
    assert response.status_code == 200
    components = response.get_json()["mesh_components"]
    # 8 corners, 12 lines and 6 surfaces
    assert len(components) == 26
    for component in components:
        light_viewable = base64.b64decode(component["binary_light_viewable"], validate=True)
        assert b'type="PolyData"' in light_viewable
    block_ids = {
        component["geode_id"]
        for component in item["mesh_components"]
        if component["type"] == "Block"
    }
    assert block_ids.isdisjoint(component["geode_id"] for component in components)


def test_light_viewable_missing_file(client: FlaskClient) -> None:
    [item] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    with client.application.app_context():
        utils_functions.wait_light_viewable_saved(item["id"])
        data_path = Path(geode_functions.data_file_path(item["id"]))
    (data_path / "simplified_viewable.vtm").unlink()
    shutil.rmtree(data_path / "simplified_viewable")
    response = client.post("/opengeodeweb_back/light_viewable", json={"id": item["id"]})
    assert response.status_code == 200
    assert len(response.get_json()["mesh_components"]) == 26


def test_light_viewable_ignores_older_bounding_box(client: FlaskClient) -> None:
    [item] = test_utils.check_save_viewable_file(client, "PolygonalSurface3D", "test.og_psf3d")
    with client.application.app_context():
        utils_functions.wait_light_viewable_saved(item["id"])
        data_path = Path(geode_functions.data_file_path(item["id"]))
    # Projects saved before the simplification kept a bounding box as their light viewable
    for light_file in data_path.glob("*viewable.vtp"):
        if light_file.name != "viewable.vtp":
            light_file.unlink()
    older_bounding_box = base64.b64decode(item["binary_light_viewable"])
    (data_path / "light_viewable.vtp").write_bytes(older_bounding_box)
    response = client.post("/opengeodeweb_back/light_viewable", json={"id": item["id"]})
    assert response.status_code == 200
    light_viewable = base64.b64decode(response.get_json()["binary_light_viewable"])
    assert light_viewable != older_bounding_box


def test_save_viewable_file(client: FlaskClient) -> None:
    [item] = test_utils.check_save_viewable_file(client, "BRep", "corbi.og_brep")
    assert "crs" not in item


@pytest.mark.parametrize(
    ("geode_object_type", "filename", "viewer_elements_type"),
    [
        ("RasterImage2D", "test.og_img2d", "polygons"),
        ("RasterImage3D", "test.og_img3d", "polyhedra"),
    ],
)
def test_save_viewable_file_raster_image(
    client: FlaskClient, geode_object_type: str, filename: str, viewer_elements_type: str
) -> None:
    [item] = test_utils.check_save_viewable_file(client, geode_object_type, filename)
    assert item["viewer_object_type"] == "image"
    assert item["geode_object_type"] == geode_object_type
    assert item["viewable_file"].endswith(".vti")
    with client.application.app_context():
        data = Data.get(item["id"])
        assert data is not None
        assert data.viewer_object_type == "image"
        assert data.viewer_elements_type == viewer_elements_type
    for route, params in [
        ("vertex_attribute_names", {"id": item["id"]}),
        ("vertex_attribute_range", {"id": item["id"], "attribute_name": "Color"}),
    ]:
        response = client.post(f"/opengeodeweb_back/{route}", json=params)
        assert response.status_code == 400, route
        assert "is not a GeodeMesh" in response.get_json()["description"]


def test_save_viewable_file_multi_object(client: FlaskClient) -> None:
    first_import = test_utils.check_save_viewable_file(
        client, "TriangulatedSurface3D", "two_surfaces.ts"
    )
    second_import = test_utils.check_save_viewable_file(
        client, "TriangulatedSurface3D", "two_surfaces.ts"
    )
    assert [item["name"] for item in first_import] == ["first_surf", "second_surf"]
    assert len({item["id"] for item in first_import}) == 2
    geode_ids = [item["geode_id"] for item in first_import]
    assert len(set(geode_ids)) == 2
    assert [item["geode_id"] for item in second_import] == geode_ids


def test_save_viewable_file_multi_object_unnamed(client: FlaskClient) -> None:
    items = test_utils.check_save_viewable_file(
        client, "TriangulatedSurface3D", "two_unnamed_surfaces.ts"
    )
    assert [item["name"] for item in items] == [
        "two_unnamed_surfaces_1",
        "two_unnamed_surfaces_2",
    ]


def test_save_viewable_file_without_object(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GeodeTriangulatedSurface3D, "load", staticmethod(lambda _filename: []))
    with client.application.app_context():
        nb_data = get_session().query(Data).count()
    response = client.post(
        "/opengeodeweb_back/save_viewable_file",
        json={"geode_object_type": "TriangulatedSurface3D", "filename": "two_surfaces.ts"},
    )
    assert response.status_code == 400
    assert "two_surfaces.ts" in response.get_json()["description"]
    with client.application.app_context():
        assert get_session().query(Data).count() == nb_data


def test_texture_coordinates(client: FlaskClient) -> None:
    with client.application.app_context():
        file = str(data_dir / "hat.vtp")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
            viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
            viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post("/opengeodeweb_back/texture_coordinates", json={"id": data.id})
    assert response.status_code == 200
    texture_coordinates = response.get_json()["texture_coordinates"]
    assert type(texture_coordinates) is list
    for texture_coordinate in texture_coordinates:
        assert type(texture_coordinate) is str


def test_vertex_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/vertex_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "test.vtp")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
            viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
            viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert type(attributes) is list
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute
        assert "time_steps" in attribute
        assert isinstance(attribute["time_steps"], list)


def test_cell_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/cell_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "test.og_rgd2d")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodeRegularGrid2D.geode_object_type(),
            viewer_object_type=GeodeRegularGrid2D.viewer_object_type(),
            viewer_elements_type=GeodeRegularGrid2D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert type(attributes) is list
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute


def test_polygon_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/polygon_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "test.vtp")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
            viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
            viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert type(attributes) is list
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute


def test_polyhedron_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/polyhedron_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "test.vtu")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolyhedralSolid3D.geode_object_type(),
            viewer_object_type=GeodePolyhedralSolid3D.viewer_object_type(),
            viewer_elements_type=GeodePolyhedralSolid3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert type(attributes) is list
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute


def test_edge_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/edge_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "test.og_edc3d")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodeEdgedCurve3D.geode_object_type(),
            viewer_object_type=GeodeEdgedCurve3D.viewer_object_type(),
            viewer_elements_type=GeodeEdgedCurve3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert type(attributes) is list
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute


def test_database_uri_path(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        expected_db_path = (Path(app.config["DATA_FOLDER_PATH"]) / "project.db").resolve()
        expected_uri = f"sqlite:///{expected_db_path}"

        assert app.config["SQLALCHEMY_DATABASE_URI"] == expected_uri

        assert expected_db_path.exists()


def test_geode_object_inheritance(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/geode_object_inheritance"
    # Test BRep
    response = client.post(route, json={"geode_object_type": "BRep"})
    assert response.status_code == 200
    json_data = response.get_json()
    parents = json_data["parents"]
    children = json_data["children"]
    assert "BRep" not in parents
    assert "BRep" not in children
    # Descendants
    assert "StructuralModel" in children
    assert "ImplicitStructuralModel" in children

    # Test CrossSection
    response = client.post(route, json={"geode_object_type": "CrossSection"})
    assert response.status_code == 200
    json_data = response.get_json()
    parents = json_data["parents"]
    children = json_data["children"]
    assert "CrossSection" not in parents
    assert "CrossSection" not in children
    # Parent
    assert "Section" in parents
    # Descendant
    assert "ImplicitCrossSection" in children

    # Test PolyhedralSolid3D
    response = client.post(route, json={"geode_object_type": "PolyhedralSolid3D"})
    assert response.status_code == 200
    json_data = response.get_json()
    parents = json_data["parents"]
    children = json_data["children"]
    assert "PolyhedralSolid3D" not in parents
    assert "PolyhedralSolid3D" not in children
    # Parent
    assert "VertexSet" in parents

    # Not a GeodeObjectType: rejected by the enum of the schema
    response = client.post(route, json={"geode_object_type": "NotAGeodeObject"})
    assert response.status_code == 400

    # Test all params
    def get_full_data() -> test_utils.JsonData:
        return {"geode_object_type": "BRep"}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_model_components(client: FlaskClient) -> None:
    geode_object_type = "BRep"
    filename = "cube.og_brep"
    [model] = test_utils.check_save_viewable_file(client, geode_object_type, filename)
    assert "mesh_components" in model
    mesh_components = model["mesh_components"]
    assert isinstance(mesh_components, list)
    assert len(mesh_components) > 0
    for mesh_component in mesh_components:
        assert isinstance(mesh_component, dict)
        assert isinstance(mesh_component["geode_id"], str)
        assert isinstance(mesh_component["viewer_id"], int)
        assert isinstance(mesh_component["name"], str)
        assert isinstance(mesh_component["type"], str)
        assert isinstance(mesh_component["boundaries"], list)
        for boundary_uuid in mesh_component["boundaries"]:
            assert isinstance(boundary_uuid, str)
        assert isinstance(mesh_component["internals"], list)
        for internal_uuid in mesh_component["internals"]:
            assert isinstance(internal_uuid, str)
        assert isinstance(mesh_component["is_active"], bool)
    assert "collection_components" in model
    collection_components = model["collection_components"]
    assert isinstance(collection_components, list)
    for collection_component in collection_components:
        assert isinstance(collection_component, dict)
        assert isinstance(collection_component["geode_id"], str)
        assert isinstance(collection_component["name"], str)
        assert isinstance(collection_component["items"], list)
        for item_uuid in collection_component["items"]:
            assert isinstance(item_uuid, str)
        assert isinstance(collection_component["is_active"], bool)


def test_export_project_route(client: FlaskClient, tmp_path: Path) -> None:
    route = "/opengeodeweb_back/export_project"
    snapshot = {"styles": {"1": {"visibility": True, "opacity": 1.0, "color": [0.2, 0.6, 0.9]}}}
    filename = "export_project_test.vease"
    project_folder = Path(client.application.config["DATA_FOLDER_PATH"])
    project_folder.mkdir(parents=True, exist_ok=True)
    assert (project_folder / "project.db").is_file()

    with get_session() as session:
        session.query(Data).delete()
        session.commit()

        data1 = Data(
            id="test_data_1",
            geode_id=DUMMY_GEODE_ID,
            geode_object_type="BRep",
            viewer_object_type="BRep",
            viewer_elements_type="default",
            native_file="native.txt",
        )
        data2 = Data(
            id="test_data_2",
            geode_id=DUMMY_GEODE_ID,
            geode_object_type="Section",
            viewer_object_type="Section",
            viewer_elements_type="default",
            native_file="native.txt",
        )
        basemap = Data(
            id="test_basemap",
            geode_id=DUMMY_GEODE_ID,
            geode_object_type="TriangulatedSurface3D",
            viewer_object_type="mesh",
            viewer_elements_type="polygons",
            native_file="native.og_tsf3d",
        )
        session.add(data1)
        session.add(data2)
        session.add(basemap)
        session.commit()

        data1_dir = project_folder / "test_data_1"
        data1_dir.mkdir(parents=True, exist_ok=True)
        (data1_dir / "native.txt").write_text("native file content")

        data2_dir = project_folder / "test_data_2"
        data2_dir.mkdir(parents=True, exist_ok=True)
        (data2_dir / "native.txt").write_text("native file content")

        # Basemaps are rebuilt on import: their tiles stay out of the export
        basemap_tiles = project_folder / "test_basemap" / "tiles"
        basemap_tiles.mkdir(parents=True, exist_ok=True)
        (basemap_tiles / "0_0.png").write_bytes(b"\x89PNG")

    response = client.post(route, json={"snapshot": snapshot, "filename": filename})
    assert response.status_code == 200
    assert response.headers.get("new-file-name") == filename
    assert response.mimetype == "application/octet-binary"
    response.direct_passthrough = False
    zip_bytes = response.get_data()
    tmp_zip_path = tmp_path / filename
    tmp_zip_path.write_bytes(zip_bytes)

    with zipfile.ZipFile(tmp_zip_path, "r") as zip_file:
        names = zip_file.namelist()
        assert "snapshot.json" in names
        parsed = json.loads(zip_file.read("snapshot.json").decode("utf-8"))
        assert parsed == snapshot
        assert "project.db" in names
        assert "test_data_1/native.txt" in names
        assert "test_data_2/native.txt" in names
        assert not any(name.startswith("test_basemap/") for name in names)
        # Nor their rows: they would stay as orphans after each import
        exported_db = tmp_path / "exported_project.db"
        exported_db.write_bytes(zip_file.read("project.db"))
        with contextlib.closing(sqlite3.connect(exported_db)) as connection:
            ids = {row[0] for row in connection.execute("SELECT id FROM datas")}
        assert ids == {"test_data_1", "test_data_2"}

    response.close()

    (project_folder / filename).unlink(missing_ok=True)


def test_import_project_route(client: FlaskClient, tmp_path: Path) -> None:
    route = "/opengeodeweb_back/import_project"
    snapshot = {"styles": {"1": {"visibility": True, "opacity": 1.0, "color": [0.2, 0.6, 0.9]}}}

    original_data_folder = client.application.config["DATA_FOLDER_PATH"]
    client.application.config["DATA_FOLDER_PATH"] = str(tmp_path / "project_data")
    db_path = tmp_path / "project_data" / "project.db"

    temp_db = tmp_path / "temp_project.db"
    conn = sqlite3.connect(str(temp_db))
    conn.execute(
        "CREATE TABLE datas (id TEXT PRIMARY KEY, geode_id TEXT, geode_object_type TEXT, "
        "viewer_object_type TEXT, viewer_elements_type TEXT, native_file TEXT, "
        "viewable_file TEXT, light_viewable_file TEXT)"
    )
    conn.commit()
    conn.close()

    z = tmp_path / "import_project_test.vease"
    with zipfile.ZipFile(z, "w", compression=zipfile.ZIP_DEFLATED) as zipf:
        zipf.writestr("snapshot.json", json.dumps(snapshot))
        zipf.write(str(temp_db), "project.db")

    with z.open("rb") as f:
        resp = client.post(
            route,
            data={"file": (f, "import_project_test.vease")},
            content_type="multipart/form-data",
        )

    assert resp.status_code == 200
    assert resp.get_json().get("snapshot") == snapshot
    assert db_path.exists()

    client.application.config["DATA_FOLDER_PATH"] = original_data_folder
    test_db_path = os.environ.get("TEST_DB_PATH")
    if test_db_path:
        connection.init_database(Path(test_db_path), create_tables=True)

    client.application.config["DATA_FOLDER_PATH"] = original_data_folder


@pytest.mark.usefixtures("closed_database")
def test_ping_while_project_database_is_closed(client: FlaskClient) -> None:
    # The client keeps pinging while import_project has the database closed
    response = client.post("/opengeodeweb_back/ping", json={})
    assert response.status_code == 200


def test_save_viewable_workflow_from_object(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/create/point_set"
    point_data = {
        "name": "workflow_point_3d",
        "points": [{"x": 0.0, "y": 0.0, "z": 0.0}],
    }

    response = client.post(route, json=point_data)
    assert response.status_code == 200

    data_id = response.get_json()["id"]
    assert isinstance(data_id, str)
    assert len(data_id) > 0
    assert response.get_json()["geode_object_type"] == "PointSet3D"
    assert response.get_json()["viewable_file"].endswith(".vtp")


def _load_brep_components(client: FlaskClient) -> tuple[str, dict[str, list[str]]]:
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


def _assert_attributes_response(response: TestResponse) -> None:
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    assert isinstance(attributes, list)
    for attribute in attributes:
        assert "attribute_name" in attribute
        assert "nb_items" in attribute
        assert "time_steps" in attribute
        assert isinstance(attribute["time_steps"], list)


def test_model_component_vertex_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_vertex_attribute_names"
    model_id, by_type = _load_brep_components(client)

    corner_ids = by_type.get("Corner", [])
    assert len(corner_ids) > 0, "cube.og_brep should have Corner components"

    response = client.post(route, json={"id": model_id, "component_ids": corner_ids})
    _assert_attributes_response(response)

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id, "component_ids": corner_ids}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_model_component_edge_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_edge_attribute_names"
    model_id, by_type = _load_brep_components(client)

    line_ids = by_type.get("Line", [])
    assert len(line_ids) > 0, "cube.og_brep should have Line components"

    response = client.post(route, json={"id": model_id, "component_ids": line_ids})
    _assert_attributes_response(response)

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id, "component_ids": line_ids}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_model_component_polygon_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_polygon_attribute_names"
    model_id, by_type = _load_brep_components(client)

    surface_ids = by_type.get("Surface", [])
    assert len(surface_ids) > 0, "cube.og_brep should have Surface components"

    response = client.post(route, json={"id": model_id, "component_ids": surface_ids})
    _assert_attributes_response(response)

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id, "component_ids": surface_ids}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_model_component_polyhedron_attribute_names(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_polyhedron_attribute_names"
    model_id, by_type = _load_brep_components(client)

    block_ids = by_type.get("Block", [])
    assert len(block_ids) > 0, "cube.og_brep should have Block components"

    response = client.post(route, json={"id": model_id, "component_ids": block_ids})
    _assert_attributes_response(response)

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id, "component_ids": block_ids}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_extract_valid_attribute_values_with_sentinel_no_value() -> None:
    mesh = og.TriangulatedSurface3D.create()
    builder = og.TriangulatedSurfaceBuilder3D.create(mesh)
    vertex_0 = builder.create_point(og.Point3D([0, 0, 0]))
    vertex_1 = builder.create_point(og.Point3D([1, 0, 0]))
    builder.create_triangle([vertex_0, vertex_1, vertex_0])

    attribute_manager = mesh.vertex_attribute_manager()
    values_config = og.AttributeValuesDouble()
    values_config.no_value = -999.0
    attribute_id = attribute_manager.create_attribute_variable_double(
        "variable_double", values_config, og.AttributeProperties()
    )
    attribute = attribute_manager.find_attribute_variable_double(attribute_id)
    attribute.set_value(vertex_0, -999.0)
    attribute.set_value(vertex_1, 42.0)

    valid_values, has_nan = extract_valid_attribute_values(attribute_manager, "variable_double", 0)
    assert has_nan is True
    assert valid_values == [42.0]


def test_extract_valid_attribute_values_with_non_transferable_attribute() -> None:
    mesh = og.TriangulatedSurface3D.create()
    builder = og.TriangulatedSurfaceBuilder3D.create(mesh)
    vertex_0 = builder.create_point(og.Point3D([0, 0, 0]))
    builder.create_triangle([vertex_0, vertex_0, vertex_0])

    attribute_manager = mesh.vertex_attribute_manager()
    properties = og.AttributeProperties()
    properties.transferable = False
    attribute_manager.create_attribute_variable_double(
        "internal_attribute", og.AttributeValuesDouble(), properties
    )

    valid_values, has_nan = extract_valid_attribute_values(
        attribute_manager, "internal_attribute", 0
    )
    assert has_nan is False
    assert valid_values == []


def test_data_id_length_is_strict(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/vertex_attribute_names"
    for wrong_id in ["a" * 31, "a" * 33, DUMMY_GEODE_ID]:
        response = client.post(route, json={"id": wrong_id})
        assert response.status_code == 400, wrong_id


def test_component_id_length_is_strict(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_vertex_attribute_names"
    model_id, _ = _load_brep_components(client)
    response = client.post(route, json={"id": model_id, "component_ids": ["a" * 32]})
    assert response.status_code == 400


def test_vertex_attribute_names_time_series(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/vertex_attribute_names"

    with client.application.app_context():
        file = str(data_dir / "time_series.og_psf3d")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
            viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
            viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id})
    assert response.status_code == 200
    attributes = response.get_json()["attributes"]
    temperature = [
        attribute for attribute in attributes if attribute["attribute_name"] == "temperature"
    ]
    assert len(temperature) == 1
    assert temperature[0]["time_steps"] == [0.5, 1.0, 2.0]


def test_polyhedron_attribute_range(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/polyhedron_attribute_range"

    with client.application.app_context():
        file = str(data_dir / "polyhedron_attribute.vtu")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolyhedralSolid3D.geode_object_type(),
            viewer_object_type=GeodePolyhedralSolid3D.viewer_object_type(),
            viewer_elements_type=GeodePolyhedralSolid3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
        data_id = data.id
    response = client.post(route, json={"id": data_id, "attribute_name": "toto_on_polyhedra"})
    assert response.status_code == 200
    assert response.get_json()["min_values"] == [3.0]
    assert response.get_json()["max_values"] == [6.0]
    assert isinstance(response.get_json()["no_data"], bool)

    def get_full_data() -> test_utils.JsonData:
        return {"id": data_id, "attribute_name": "toto_on_polyhedra"}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_upload_file_relative_path(client: FlaskClient) -> None:
    upload_folder = Path(client.application.config["UPLOAD_FOLDER_PATH"]).resolve()
    try:
        for filename, expected in [
            ("nested_upload/sub/file.txt", upload_folder / "nested_upload/sub/file.txt"),
            ("../nested_upload/escape.txt", upload_folder / "nested_upload/escape.txt"),
        ]:
            response = client.put(
                "/opengeodeweb_back/upload_file",
                query_string={"filename": filename},
                data=b"content",
            )
            assert response.status_code == 201
            assert expected.is_file()
    finally:
        shutil.rmtree(upload_folder / "nested_upload", ignore_errors=True)


def test_time_series_missing_files(client: FlaskClient) -> None:
    upload_folder = Path(client.application.config["UPLOAD_FOLDER_PATH"]).resolve()
    try:
        response = client.put(
            "/opengeodeweb_back/upload_file",
            query_string={"filename": "lonely_time_series/time_series.pvd"},
            data=(data_dir / "time_series" / "time_series.pvd").read_bytes(),
        )
        assert response.status_code == 201
        response = client.post(
            "/opengeodeweb_back/time_series_missing_files",
            json={"filename": "lonely_time_series/time_series.pvd"},
        )
        assert response.status_code == 200
        assert response.get_json()["has_missing_files"] is True
        assert "vtkOutput/000000.vtm" in response.get_json()["mandatory_files"]
    finally:
        shutil.rmtree(upload_folder / "lonely_time_series", ignore_errors=True)


def test_time_series_missing_files_outside_folder(client: FlaskClient) -> None:
    upload_folder = Path(client.application.config["UPLOAD_FOLDER_PATH"]).resolve()
    pvd = (
        '<?xml version="1.0"?>\n<VTKFile type="Collection" version="0.1"><Collection>'
        '<DataSet timestep="0" file="../000000.vtm" /></Collection></VTKFile>\n'
    )
    try:
        response = client.put(
            "/opengeodeweb_back/upload_file",
            query_string={"filename": "outside_time_series/sub/time_series.pvd"},
            data=pvd.encode(),
        )
        assert response.status_code == 201
        response = client.post(
            "/opengeodeweb_back/time_series_missing_files",
            json={"filename": "outside_time_series/sub/time_series.pvd"},
        )
        assert response.status_code == 400
    finally:
        shutil.rmtree(upload_folder / "outside_time_series", ignore_errors=True)


def test_time_series_allowed_objects(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/time_series_allowed_objects"

    def get_full_data() -> test_utils.JsonData:
        return {"filename": "time_series/time_series.pvd"}

    response = client.post(route, json=get_full_data())
    assert response.status_code == 200
    allowed_objects = response.get_json()["allowed_objects"]
    assert allowed_objects == ["BRep"]

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_vertex_attribute_range_time_series(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/vertex_attribute_range"

    with client.application.app_context():
        file = str(data_dir / "time_series.og_psf3d")
        data = Data.create(
            geode_id=DUMMY_GEODE_ID,
            geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
            viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
            viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
        )
        data.native_file = file
        session = get_session()
        if session:
            session.commit()

        data_path = Path(geode_functions.data_file_path(data.id, data.native_file))
        data_path.parent.mkdir(parents=True, exist_ok=True)
        assert data_path.exists(), f"File not found at {data_path}"
    response = client.post(route, json={"id": data.id, "attribute_name": "temperature"})
    assert response.status_code == 200
    assert response.get_json()["min_values"] == [5.0]
    assert response.get_json()["max_values"] == [23.0]


def test_model_component_vertex_attribute_range(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_component_vertex_attribute_range"
    model_id, by_type = _load_brep_components(client)

    response = client.post(
        route,
        json={
            "id": model_id,
            "attribute_name": "unique vertices",
            "component_ids": by_type["Corner"],
        },
    )
    assert response.status_code == 200
    assert len(response.get_json()["min_values"]) == 1
    assert len(response.get_json()["max_values"]) == 1


def test_apply_time_series(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/apply_time_series"
    model_id, by_type = _load_brep_components(client)

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id, "filename": "time_series/time_series.pvd"}

    response = client.post(route, json=get_full_data())
    assert response.status_code == 200

    response = client.post(
        "/opengeodeweb_back/model_component_polyhedron_attribute_names",
        json={"id": model_id, "component_ids": by_type["Block"]},
    )
    pressure = [
        attribute
        for attribute in response.get_json()["attributes"]
        if attribute["attribute_name"] == "pressure"
    ]
    assert len(pressure) == 1
    assert pressure[0]["time_steps"] == [0.0, 1.0]

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_apply_time_series_errors(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/apply_time_series"
    filename = "time_series/time_series.pvd"
    response = client.post(route, json={"id": "0" * 32, "filename": filename})
    assert response.status_code == 404

    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    response = client.post(route, json={"id": point_set_id, "filename": filename})
    assert response.status_code == 400


PHYSICAL_PROPERTIES_FILE = "cube_physical_properties.og_brep"
POROSITY = 0.25


def _write_physical_properties_brep(path: Path) -> None:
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


@pytest.fixture
def physical_properties_brep() -> Generator[str]:
    path = data_dir / PHYSICAL_PROPERTIES_FILE
    _write_physical_properties_brep(path)
    yield PHYSICAL_PROPERTIES_FILE
    path.unlink(missing_ok=True)


def test_model_physical_properties(client: FlaskClient, physical_properties_brep: str) -> None:
    route = "/opengeodeweb_back/model_physical_properties"
    [model] = test_utils.check_save_viewable_file(client, "BRep", physical_properties_brep)
    model_id: str = model["id"]
    block_ids = [
        component["geode_id"]
        for component in model["mesh_components"]
        if component["type"] == "Block"
    ]

    response = client.post(route, json={"id": model_id})
    assert response.status_code == 200
    properties = {
        physical_property["name"]: physical_property
        for physical_property in response.get_json()["physical_properties"]
    }
    assert set(properties) == {"porosity", "boundary_displacement"}

    porosity = properties["porosity"]
    assert porosity["component_type"] == "Block"
    assert porosity["element_type"] == "polyhedron"
    assert porosity["attribute_name"] == "porosity"
    assert porosity["nb_items"] == 1
    assert [component["geode_id"] for component in porosity["components"]] == block_ids
    for component in porosity["components"]:
        assert component["min_values"] == [POROSITY]
        assert component["max_values"] == [POROSITY]

    displacement = properties["boundary_displacement"]
    assert displacement["component_type"] == "Surface"
    assert displacement["element_type"] == "polygon"
    # The attribute keeps its own name, the front colors the model with it
    assert displacement["attribute_name"] == "displacement"
    assert displacement["nb_items"] == 3
    # The Surface carrying it on its vertices is left out: the property is on polygons
    assert len(displacement["components"]) == 2
    for component in displacement["components"]:
        # Free components have no value: null, as NaN is not JSON
        assert component["min_values"] == [None, 0.0, None]
        assert component["max_values"] == [None, 0.0, None]

    def get_full_data() -> test_utils.JsonData:
        return {"id": model_id}

    test_utils.test_route_wrong_params(client, route, get_full_data)


def test_model_physical_properties_without_any(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/model_physical_properties"
    model_id, _ = _load_brep_components(client)
    response = client.post(route, json={"id": model_id})
    assert response.status_code == 200
    assert response.get_json()["physical_properties"] == []

    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    response = client.post(route, json={"id": point_set["id"]})
    assert response.status_code == 400
