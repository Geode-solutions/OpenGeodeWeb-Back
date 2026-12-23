from __future__ import annotations

# Standard library imports
import base64
import logging
import os
import re
import shutil
import sqlite3
import uuid
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import fastjsonschema  # type: ignore[import-untyped]
import flask
import opengeode as og
import pytest
from opengeodeweb_microservice.database.data import Data
from werkzeug.exceptions import HTTPException

# Local application imports
from opengeodeweb_back import background_save, geode_functions, utils_functions
from opengeodeweb_back.geode_objects.geode_brep import GeodeBRep
from opengeodeweb_back.geode_objects.geode_hybrid_solid3d import GeodeHybridSolid3D
from opengeodeweb_back.geode_objects.geode_image import GeodeImage
from opengeodeweb_back.geode_objects.geode_mesh import GeodeMesh
from opengeodeweb_back.geode_objects.geode_polygonal_surface3d import (
    GeodePolygonalSurface3D,
)
from opengeodeweb_back.geode_objects.geode_raster_image2d import GeodeRasterImage2D
from opengeodeweb_back.geode_objects.geode_raster_image3d import GeodeRasterImage3D
from opengeodeweb_back.geode_objects.geode_tetrahedral_solid3d import (
    GeodeTetrahedralSolid3D,
)
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)
from tests.utils_functions_helpers import data_count, data_folders, failing_second_save

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask.testing import FlaskClient


base_dir = Path(__file__).resolve().parent
data_dir = base_dir / "data"


@pytest.mark.usefixtures("app_context")
def test_increment_request_counter() -> None:
    assert flask.current_app.config.get("REQUEST_COUNTER") == 0
    utils_functions.increment_request_counter(flask.current_app)
    assert flask.current_app.config.get("REQUEST_COUNTER") == 1


@pytest.mark.usefixtures("app_context")
def test_decrement_request_counter() -> None:
    assert flask.current_app.config.get("REQUEST_COUNTER") == 1
    utils_functions.decrement_request_counter(flask.current_app)
    assert flask.current_app.config.get("REQUEST_COUNTER") == 0


@pytest.mark.usefixtures("app_context")
def test_update_last_request_time() -> None:
    last_request_time = flask.current_app.config.get("LAST_REQUEST_TIME")
    utils_functions.update_last_request_time(flask.current_app)
    assert flask.current_app.config.get("LAST_REQUEST_TIME", 0) >= last_request_time


@pytest.mark.usefixtures("app_context")
def test_before_request() -> None:
    assert flask.current_app.config.get("REQUEST_COUNTER") == 0
    utils_functions.before_request(flask.current_app)
    assert flask.current_app.config.get("REQUEST_COUNTER") == 1


@pytest.mark.usefixtures("app_context")
def test_teardown_request() -> None:
    last_request_time = flask.current_app.config.get("LAST_REQUEST_TIME")
    assert flask.current_app.config.get("REQUEST_COUNTER") == 1
    utils_functions.teardown_request(flask.current_app)
    assert flask.current_app.config.get("REQUEST_COUNTER") == 0
    assert flask.current_app.config.get("LAST_REQUEST_TIME", 0) >= last_request_time


@pytest.mark.usefixtures("app_context")
def test_teardown_commits_a_session_opened_after_the_database_reopened(
    closed_database: Callable[[], None],
) -> None:
    # A request started while import_project had the database closed, then the route used it
    utils_functions.before_request(flask.current_app)
    closed_database()
    data = Data.create(
        geode_id="teardown_test",
        geode_object_type=GeodePolygonalSurface3D.geode_object_type(),
        viewer_object_type=GeodePolygonalSurface3D.viewer_object_type(),
        viewer_elements_type=GeodePolygonalSurface3D.viewer_elements_type(),
    )
    data_id = data.id
    utils_functions.teardown_request(flask.current_app)
    with sqlite3.connect(os.environ["TEST_DB_PATH"]) as raw_connection:
        row = raw_connection.execute("SELECT id FROM datas WHERE id = ?", (data_id,)).fetchone()
        raw_connection.execute("DELETE FROM datas WHERE id = ?", (data_id,))
    assert row is not None


def test_versions() -> None:
    list_packages = [
        "OpenGeode-core",
        "OpenGeode-IO",
        "OpenGeode-Geosciences",
        "OpenGeode-GeosciencesIO",
    ]
    versions = utils_functions.versions(list_packages)
    assert type(versions) is list
    for version in versions:
        assert type(version) is dict


def test_extension_from_filename() -> None:
    extension = utils_functions.extension_from_filename("test.toto")
    assert type(extension) is str
    assert extension.count(".") == 0


def test_handle_exception(client: FlaskClient) -> None:
    route = "/error"
    response = client.post(route)
    assert response.status_code == 500
    data = response.get_json()
    assert type(data) is dict
    assert type(data["description"]) is str
    assert type(data["name"]) is str
    assert type(data["code"]) is int


def _unexpected_exception_response(
    client: FlaskClient, exception: Exception
) -> tuple[int, dict[str, object]]:
    with client.application.app_context():
        response = utils_functions.handle_unexpected_exception(exception)
    return response.status_code, response.get_json()


def test_data_error_is_a_bad_request(client: FlaskClient) -> None:
    with pytest.raises(og.OpenGeodeDataError) as error:
        og.load_brep("missing.og_brep")
    status, body = _unexpected_exception_response(client, error.value)
    assert status == 400
    assert body["code"] == 400
    assert body["name"] == "Bad Request"
    assert "does not exist" in str(body["description"])


def test_internal_error_stays_a_500(client: FlaskClient) -> None:
    status, body = _unexpected_exception_response(client, og.OpenGeodeInternalError("boom"))
    assert status == 500
    assert body == {"code": 500, "name": "Internal Server Error", "description": "boom"}


def test_description_holds_the_causes(client: FlaskClient) -> None:
    exception = og.OpenGeodeInternalError("outer")
    exception.__cause__ = og.OpenGeodeDataError("inner")
    status, body = _unexpected_exception_response(client, exception)
    assert status == 500
    assert body["description"] == "outer: inner"


def test_cause_already_in_the_message_is_not_repeated(client: FlaskClient) -> None:
    exception = og.OpenGeodeInternalError("Cannot save: inner")
    exception.__cause__ = og.OpenGeodeDataError("inner")
    _, body = _unexpected_exception_response(client, exception)
    assert body["description"] == "Cannot save: inner"


def test_empty_message_gives_the_exception_name(client: FlaskClient) -> None:
    _, body = _unexpected_exception_response(client, NotImplementedError())
    assert body["description"] == "NotImplementedError"


def test_only_an_unexpected_error_is_logged_as_an_error(
    client: FlaskClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _unexpected_exception_response(client, og.OpenGeodeDataError("bad file"))
        _unexpected_exception_response(client, og.OpenGeodeInternalError("boom"))
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "Data error: bad file"),
        ("ERROR", "Unexpected error: boom"),
    ]


def test_create_data_folder_from_id(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        test_id = str(uuid.uuid4()).replace("-", "")
        data_path = utils_functions.create_data_folder_from_id(test_id)
        assert isinstance(data_path, str)
        assert Path(data_path).exists()
        assert Path(data_path).is_relative_to(flask.current_app.config["DATA_FOLDER_PATH"])
        assert test_id in data_path
        shutil.rmtree(data_path, ignore_errors=True)
        assert not Path(data_path).exists()


def test_save_all_viewables_and_return_info(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        expected_db_path = (Path(app.config["DATA_FOLDER_PATH"]) / "project.db").resolve()
        expected_uri = f"sqlite:///{expected_db_path}"

        assert app.config["SQLALCHEMY_DATABASE_URI"] == expected_uri
        assert expected_db_path.exists()

        geode_object = GeodeBRep.load_one(str(data_dir / "test.og_brep"))

        data_entry = Data.create(
            geode_id=geode_object.identifier.id().string(),
            geode_object_type=geode_object.geode_object_type(),
            viewer_object_type=geode_object.viewer_object_type(),
            viewer_elements_type=geode_object.viewer_elements_type(),
        )
        data_path = utils_functions.create_data_folder_from_id(data_entry.id)

        result = utils_functions.save_all_viewables_and_return_info(
            geode_object, data_entry, data_path
        )

        assert isinstance(result, dict)
        native_file = result["native_file"]
        assert isinstance(native_file, str)
        assert native_file == "native.og_brep"
        viewable_file = result["viewable_file"]
        assert isinstance(viewable_file, str)
        assert viewable_file.endswith(".vtm")
        assert isinstance(result["id"], str)
        assert len(result["id"]) == 32
        assert re.match(r"[0-9a-f]{32}", result["id"])
        assert result["geode_id"] == geode_object.identifier.id().string()
        assert isinstance(result["viewer_object_type"], str)
        assert isinstance(result["binary_light_viewable"], str)
        assert result["geode_object_type"] == geode_object.geode_object_type()

        db_entry = Data.get(result["id"])
        assert db_entry is not None
        assert db_entry.native_file == result["native_file"]
        assert db_entry.viewable_file == result["viewable_file"]
        assert db_entry.geode_object_type == geode_object.geode_object_type()

        expected_data_path = Path(app.config["DATA_FOLDER_PATH"]) / result["id"]
        assert expected_data_path.exists()


def test_save_all_viewables_returns_bounding_box(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        geode_object = GeodeBRep.load_one(str(data_dir / "cube.og_brep"))
        geode_object.builder().set_name("cube")

        result = utils_functions.generate_files_from_object(geode_object)

        bounding_box = base64.b64decode(result["binary_light_viewable"], validate=True)
        assert b'type="PolyData"' in bounding_box
        for component in result["mesh_components"]:
            assert "binary_light_viewable" not in component
        background_save.wait_saved("save_light_viewable", result["id"])
        data_path = Path(app.config["DATA_FOLDER_PATH"]) / result["id"]
        assert (data_path / "simplified_viewable.vtm").is_file()
        assert (data_path / "simplified_viewable").is_dir()
        data = Data.get(result["id"])
        assert data is not None
        assert data.light_viewable_file == "simplified_viewable.vtm"


def test_save_all_viewables_saves_mesh_light_viewable(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        geode_object = GeodePolygonalSurface3D.load_one(str(data_dir / "test.og_psf3d"))
        geode_object.builder().set_name("surface")

        result = utils_functions.generate_files_from_object(geode_object)

        bounding_box = base64.b64decode(result["binary_light_viewable"], validate=True)
        assert b'type="PolyData"' in bounding_box
        background_save.wait_saved("save_light_viewable", result["id"])
        data_path = Path(app.config["DATA_FOLDER_PATH"]) / result["id"]
        assert (data_path / "simplified_viewable.vtp").is_file()
        data = Data.get(result["id"])
        assert data is not None
        assert data.light_viewable_file == "simplified_viewable.vtp"


def test_save_all_viewables_commits_to_db(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        geode_object = GeodeBRep.load_one(str(data_dir / "test.og_brep"))
        data_entry = Data.create(
            geode_id=geode_object.identifier.id().string(),
            geode_object_type=geode_object.geode_object_type(),
            viewer_object_type=geode_object.viewer_object_type(),
            viewer_elements_type=geode_object.viewer_elements_type(),
        )
        data_path = utils_functions.create_data_folder_from_id(data_entry.id)

        result = utils_functions.save_all_viewables_and_return_info(
            geode_object, data_entry, data_path
        )
        data_id = result["id"]
        assert isinstance(data_id, str)
        db_entry_before = Data.get(data_id)
        assert db_entry_before is not None
        assert db_entry_before.native_file == result["native_file"]


def test_generate_files_from_object(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        geode_object = GeodeBRep.load_one(str(data_dir / "test.og_brep"))

        result = utils_functions.generate_files_from_object(geode_object)

        assert isinstance(result, dict)
        assert isinstance(result["native_file"], str)
        assert result["native_file"].startswith("native.")
        assert isinstance(result["viewable_file"], str)
        assert result["viewable_file"].endswith(".vtm")
        assert isinstance(result["id"], str)
        assert re.match(r"[0-9a-f]{32}", result["id"])
        assert isinstance(result["viewer_object_type"], str)
        assert isinstance(result["binary_light_viewable"], str)
        light_viewable_bytes = base64.b64decode(result["binary_light_viewable"], validate=True)
        assert light_viewable_bytes.startswith(b'<?xml version="1.0"?>')
        assert b'type="PolyData"' in light_viewable_bytes

        data = Data.get(result["id"])
        assert data is not None
        assert data.light_viewable_file is not None
        assert data.light_viewable_file.endswith(".vtm")

        data_path = Path(app.config["DATA_FOLDER_PATH"]) / result["id"]
        # The native file is saved in background
        background_save.wait_saved("save_native", result["id"])
        assert (data_path / result["native_file"]).exists()
        assert (data_path / result["viewable_file"]).exists()
        background_save.wait_saved("save_light_viewable", result["id"])
        assert (data_path / data.light_viewable_file).exists()


def test_generate_files_from_file(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        results = utils_functions.generate_files_from_file(
            GeodeBRep.geode_object_type(), "test.og_brep"
        )

    assert isinstance(results, list)
    [result] = results
    # A named object keeps its own name
    assert result["name"] == "test_remesh"
    assert isinstance(result["native_file"], str)
    assert result["native_file"] == "native.og_brep"
    assert isinstance(result["viewable_file"], str)
    assert result["viewable_file"].endswith(".vtm")
    assert isinstance(result["id"], str)
    assert re.match(r"[0-9a-f]{32}", result["id"])
    assert isinstance(result["viewer_object_type"], str)
    assert isinstance(result["binary_light_viewable"], str)


def test_generate_files_from_file_with_multi_dots(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        [result] = utils_functions.generate_files_from_file(
            GeodeBRep.geode_object_type(), "cube.test.og_brep"
        )
    assert result["name"] == "cube.test"


@pytest.mark.parametrize(
    ("geode_object_class", "filename", "native_file"),
    [
        (GeodeRasterImage2D, "test.jpg", "native.og_img2d"),
        (GeodeRasterImage2D, "test.og_img2d", "native.og_img2d"),
        (GeodeRasterImage3D, "test.og_img3d", "native.og_img3d"),
    ],
)
def test_generate_files_from_raster_image(
    client: FlaskClient,
    geode_object_class: type[GeodeRasterImage2D | GeodeRasterImage3D],
    filename: str,
    native_file: str,
) -> None:
    # Raster images have no dedicated builder: naming them must still work
    app = client.application
    with app.app_context():
        [result] = utils_functions.generate_files_from_file(
            geode_object_class.geode_object_type(), filename
        )
    assert result["name"] == Path(filename).stem
    assert result["native_file"] == native_file
    assert result["viewable_file"].endswith(".vti")
    assert result["viewer_object_type"] == "image"
    assert issubclass(geode_object_class, GeodeImage)
    assert not issubclass(geode_object_class, GeodeMesh)


def test_generate_files_from_file_returns_geode_id(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        [result] = utils_functions.generate_files_from_file(
            GeodeBRep.geode_object_type(), "test.og_brep"
        )
        expected_geode_id = (
            GeodeBRep.load_one(str(data_dir / "test.og_brep")).identifier.id().string()
        )
        assert result["geode_id"] == expected_geode_id
        assert len(result["geode_id"]) == 36
        assert len(result["id"]) == 32
        data = Data.get(result["id"])
        assert data is not None
        assert data.geode_id == expected_geode_id


def test_generate_files_from_file_twice_shares_geode_id(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        [first] = utils_functions.generate_files_from_file(
            GeodeBRep.geode_object_type(), "test.og_brep"
        )
        [second] = utils_functions.generate_files_from_file(
            GeodeBRep.geode_object_type(), "test.og_brep"
        )
    assert first["id"] != second["id"]
    assert first["geode_id"] == second["geode_id"]


def test_generate_files_from_non_native_file_twice_shares_geode_id(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        [first] = utils_functions.generate_files_from_file(
            GeodePolygonalSurface3D.geode_object_type(), "hat.vtp"
        )
        [second] = utils_functions.generate_files_from_file(
            GeodePolygonalSurface3D.geode_object_type(), "hat.vtp"
        )
        assert first["id"] != second["id"]
        assert first["geode_id"] == second["geode_id"]
        # Ids of existing single object imports must not change
        assert first["geode_id"] == (
            utils_functions.content_based_uuid(str(data_dir / "hat.vtp")).string()
        )
        # An unnamed single object takes the file stem
        assert first["name"] == "hat"
        # The native file is saved in background
        background_save.wait_saved("save_native", first["id"])
        native_path = geode_functions.data_file_path(first["id"], first["native_file"])
        reloaded = GeodePolygonalSurface3D.load_one(native_path)
        assert reloaded.identifier.id().string() == first["geode_id"]


def test_generate_files_from_mixed_file_gives_distinct_geode_ids(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        [surface] = utils_functions.generate_files_from_file(
            GeodeTriangulatedSurface3D.geode_object_type(),
            "mixed_polygons_polyhedra.vtu",
        )
        [solid] = utils_functions.generate_files_from_file(
            GeodeTetrahedralSolid3D.geode_object_type(), "mixed_polygons_polyhedra.vtu"
        )
        [surface_again] = utils_functions.generate_files_from_file(
            GeodeTriangulatedSurface3D.geode_object_type(),
            "mixed_polygons_polyhedra.vtu",
        )
    # Each content family of one file is a distinct object
    assert surface["geode_id"] != solid["geode_id"]
    # Still deterministic per family
    assert surface_again["geode_id"] == surface["geode_id"]


def test_generate_files_from_single_content_file_keeps_geode_id(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        [result] = utils_functions.generate_files_from_file(
            GeodeHybridSolid3D.geode_object_type(), "polyhedron_attribute.vtu"
        )
    # Ids of existing single content imports must not change
    assert result["geode_id"] == (
        utils_functions.content_based_uuid(str(data_dir / "polyhedron_attribute.vtu")).string()
    )


def test_generate_files_from_multi_object_file(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        first_import = utils_functions.generate_files_from_file(
            GeodeTriangulatedSurface3D.geode_object_type(), "two_surfaces.ts"
        )
        second_import = utils_functions.generate_files_from_file(
            GeodeTriangulatedSurface3D.geode_object_type(), "two_surfaces.ts"
        )
        assert [item["name"] for item in first_import] == ["first_surf", "second_surf"]
        assert len({item["id"] for item in first_import}) == 2
        geode_ids = [item["geode_id"] for item in first_import]
        assert len(set(geode_ids)) == 2
        # The same file gives the same geode ids, in the same order
        assert [item["geode_id"] for item in second_import] == geode_ids
        # A multi object file does not reuse the single object content uuid
        single_uuid = utils_functions.content_based_uuid(str(data_dir / "two_surfaces.ts"))
        assert single_uuid.string() not in geode_ids
        for item in first_import:
            data = Data.get(item["id"])
            assert data is not None
            assert data.geode_id == item["geode_id"]
            # The native file is saved in background
            background_save.wait_saved("save_native", item["id"])
            native_path = geode_functions.data_file_path(item["id"], item["native_file"])
            reloaded = GeodeTriangulatedSurface3D.load_one(native_path)
            assert reloaded.identifier.id().string() == item["geode_id"]
            assert reloaded.identifier.name() == item["name"]


def test_generate_files_from_multi_object_file_names_unnamed_objects(
    client: FlaskClient,
) -> None:
    app = client.application
    with app.app_context():
        results = utils_functions.generate_files_from_file(
            GeodeTriangulatedSurface3D.geode_object_type(), "two_unnamed_surfaces.ts"
        )
    assert [item["name"] for item in results] == [
        "two_unnamed_surfaces_1",
        "two_unnamed_surfaces_2",
    ]


def test_generate_files_from_empty_file_aborts(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GeodeTriangulatedSurface3D, "load", staticmethod(lambda _filename: []))
    app = client.application
    with app.app_context():
        nb_data = data_count()
        folders = data_folders(app)
        with pytest.raises(HTTPException) as error:
            utils_functions.generate_files_from_file(
                GeodeTriangulatedSurface3D.geode_object_type(), "two_surfaces.ts"
            )
        assert error.value.code == 400
        assert "two_surfaces.ts" in str(error.value.description)
        assert data_count() == nb_data
        assert data_folders(app) == folders


def test_generate_files_from_file_rolls_back_on_failure(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_all = utils_functions.save_all_viewables_and_return_info
    calls: list[str] = []
    monkeypatch.setattr(
        utils_functions, "save_all_viewables_and_return_info", failing_second_save(calls, save_all)
    )
    app = client.application
    with app.app_context():
        nb_data = data_count()
        folders = data_folders(app)
        with pytest.raises(HTTPException):
            utils_functions.generate_files_from_file(
                GeodeTriangulatedSurface3D.geode_object_type(), "two_surfaces.ts"
            )
        assert len(calls) == 2
        assert Data.get(calls[0]) is None
        assert data_count() == nb_data
        assert data_folders(app) == folders


def test_generate_files_from_object_returns_geode_id(client: FlaskClient) -> None:
    app = client.application
    with app.app_context():
        geode_object = GeodeBRep.load_one(str(data_dir / "test.og_brep"))
        result = utils_functions.generate_files_from_object(geode_object)
    assert result["geode_id"] == geode_object.identifier.id().string()


def test_send_file_multiple_returns_zip(client: FlaskClient, tmp_path: Path) -> None:
    app = client.application
    with app.app_context():
        app.config["UPLOAD_FOLDER_PATH"] = str(tmp_path)
        file_paths = []
        for i, content in [(1, b"hello 1"), (2, b"hello 2")]:
            file_path = tmp_path / f"tmp_send_file_{i}.txt"
            file_path.write_bytes(content)
            file_paths.append(str(file_path))
        with app.test_request_context():
            response = utils_functions.send_file(
                app.config["UPLOAD_FOLDER_PATH"], file_paths, "bundle"
            )
            assert response.status_code == 200
            assert response.mimetype == "application/zip"
            new_file_name = response.headers.get("new-file-name")
            assert new_file_name == "bundle.zip"
            zip_path = Path(app.config["UPLOAD_FOLDER_PATH"]) / new_file_name
            with zipfile.ZipFile(zip_path, "r") as zip_file:
                zip_entries = zip_file.namelist()
                assert "tmp_send_file_1.txt" in zip_entries
                assert "tmp_send_file_2.txt" in zip_entries
            response.close()


def test_send_file_single_returns_octet_binary(client: FlaskClient, tmp_path: Path) -> None:
    app = client.application
    with app.app_context():
        app.config["UPLOAD_FOLDER_PATH"] = str(tmp_path)
        file_path = tmp_path / "tmp_send_file_1.txt"
        file_path.write_bytes(b"hello 1")
        with app.test_request_context():
            response = utils_functions.send_file(
                app.config["UPLOAD_FOLDER_PATH"],
                [str(file_path)],
                "tmp_send_file_1.txt",
            )
            assert response.status_code == 200
            assert response.mimetype == "application/octet-binary"
            new_file_name = response.headers.get("new-file-name")
            assert new_file_name == "tmp_send_file_1.txt"
            sent_path = Path(app.config["UPLOAD_FOLDER_PATH"]) / new_file_name
            assert sent_path.read_bytes() == b"hello 1"
            response.close()


def test_validate_request_compiles_a_schema_once(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    compiled: list[object] = []
    compile_schema = fastjsonschema.compile

    def counting_compile(definition: object) -> object:
        compiled.append(definition)
        return compile_schema(definition)

    monkeypatch.setattr(fastjsonschema, "compile", counting_compile)
    app = client.application
    with app.test_request_context(json={"name": "toto"}):
        assert utils_functions.validate_request(flask.request, schema) == {"name": "toto"}
    with app.test_request_context(json={}):
        with pytest.raises(HTTPException) as error:
            utils_functions.validate_request(flask.request, schema)
        assert error.value.code == 400
    assert len(compiled) == 1


def test_validate_request_tells_apart_schemas_sharing_an_id(client: FlaskClient) -> None:
    schema_id = "shared_schema_id"
    name_schema = {"$id": schema_id, "type": "object", "required": ["name"]}
    size_schema = {"$id": schema_id, "type": "object", "required": ["size"]}
    with client.application.test_request_context(json={"name": "toto"}):
        utils_functions.validate_request(flask.request, name_schema)
        with pytest.raises(HTTPException) as error:
            utils_functions.validate_request(flask.request, size_schema)
        assert error.value.code == 400
        assert error.value.description is not None
        assert "size" in error.value.description


def test_validate_request_rejects_a_malformed_schema_on_every_call(client: FlaskClient) -> None:
    schema = {"type": "not a type"}
    descriptions = []
    for _ in range(2):
        with (
            client.application.test_request_context(json={}),
            pytest.raises(HTTPException) as error,
        ):
            utils_functions.validate_request(flask.request, schema)
        assert error.value.code == 400
        descriptions.append(error.value.description)
    assert descriptions[0]
    assert descriptions[0] == descriptions[1]
