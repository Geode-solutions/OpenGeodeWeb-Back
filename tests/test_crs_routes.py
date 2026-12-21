from __future__ import annotations

# Standard library imports
import base64
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import pytest

# Local application imports
from opengeodeweb_microservice.database.data import Data

from opengeodeweb_back import geode_functions, test_utils
from opengeodeweb_back.background_save import write_native
from opengeodeweb_back.crs import crs_alignment, crs_functions
from opengeodeweb_back.geode_objects.geode_brep import GeodeBRep
from opengeodeweb_back.geode_objects.geode_point_set3d import GeodePointSet3D
from opengeodeweb_back.geode_objects.geode_wire import GeodeWire
from tests.crs_helpers import (
    LAMBERT,
    active_crs,
    brep_points,
    create_point_set,
    crs_names,
    first_point,
    fitting_list,
    frame,
    post_align,
    raise_unreadable_crs,
    vertex_attribute_count,
)

if TYPE_CHECKING:
    from flask.testing import FlaskClient

UTM = {"authority": "EPSG", "code": "32631", "name": "WGS 84 / UTM zone 31N"}


def test_geographic_list(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/geographic_list"

    full_data: test_utils.JsonData = {
        "geode_object_type": "BRep",
    }

    response = client.post(route, json=full_data)
    assert response.status_code == 200
    crs_list = response.get_json()["crs_list"]
    assert type(crs_list) is list
    for crs in crs_list:
        assert type(crs) is dict

    # Test all params
    test_utils.test_route_wrong_params(client, route, full_data)


# The corners of the Pukekohe model, in New Zealand
NZTM_POINTS: list[dict[str, float]] = [
    {"x": 1749500, "y": 5874500, "z": -1500},
    {"x": 1782000, "y": 5900000, "z": 324},
]


def test_fitting_list(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/fitting_list"
    data_id = create_point_set(client, NZTM_POINTS)

    crs_list = fitting_list(client, [data_id])
    assert crs_list is not None
    codes = [f"{crs['authority']}:{crs['code']}" for crs in crs_list]
    assert len(codes) < 300
    # A national grid comes before the world-wide CRS
    assert codes.index("EPSG:2193") < codes.index("EPSG:3857")
    assert not {"EPSG:4326", "EPSG:4167", "EPSG:2154", "EPSG:9528"} & set(codes)

    test_utils.test_route_wrong_params(
        client, route, {"geode_object_type": "PointSet3D", "ids": [data_id]}
    )


def test_fitting_list_fits_every_data(client: FlaskClient) -> None:
    new_zealand_id = create_point_set(client, NZTM_POINTS)
    france_id = create_point_set(client, [{"x": 652000, "y": 6862000, "z": 0}])
    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", "test.og_lrgd3d")

    def codes(ids: list[str]) -> set[str]:
        return {crs["code"] for crs in fitting_list(client, ids) or []}

    assert "2154" in codes([france_id])
    assert codes([new_zealand_id, france_id]) == codes([new_zealand_id]) & codes([france_id])
    # A grid cannot be assigned a CRS: left out, and alone it cannot be checked
    assert codes([new_zealand_id, grid["id"]]) == codes([new_zealand_id])
    assert fitting_list(client, [grid["id"]]) is None


def test_active(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/active"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]

    full_data: test_utils.JsonData = {"id": point_set_id}

    response = client.post(route, json=full_data)
    assert response.status_code == 200
    assert response.get_json()["crs_name"] == "points"
    assert "crs_info" not in response.get_json()

    test_utils.test_route_wrong_params(client, route, full_data)


def test_assign_geographic(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    active_route = "/opengeodeweb_back/crs/active"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]

    full_data: test_utils.JsonData = {"id": point_set_id, **LAMBERT}

    response = client.post(route, json=full_data)
    assert response.status_code == 200
    assert response.get_json()["crs"] == LAMBERT
    response = client.post(route, json={"id": point_set_id, **UTM})
    assert response.status_code == 200
    response = client.post(active_route, json={"id": point_set_id})
    assert response.get_json() == {"crs_name": "EPSG:32631", "crs_info": UTM}

    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    response = client.post(route, json={"id": brep_id, **LAMBERT})
    assert response.status_code == 200
    response = client.post(active_route, json={"id": brep_id})
    assert response.get_json() == {"crs_name": "EPSG:2154", "crs_info": LAMBERT}

    test_utils.test_route_wrong_params(client, route, full_data)


def test_crs_errors(client: FlaskClient) -> None:
    active_route = "/opengeodeweb_back/crs/active"
    assign_route = "/opengeodeweb_back/crs/assign_geographic"

    response = client.post(active_route, json={"id": "0" * 32})
    assert response.status_code == 404
    response = client.post(assign_route, json={"id": "0" * 32, **LAMBERT})
    assert response.status_code == 404

    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", "test.og_lrgd3d")
    grid_id = grid["id"]
    response = client.post(active_route, json={"id": grid_id})
    assert response.status_code == 400
    # Assigning leaves a data that cannot be assigned a CRS as it is, like a linked one
    response = client.post(assign_route, json={"id": grid_id, **LAMBERT})
    assert response.status_code == 200
    assert response.get_json() == {"unsupported": True}


def test_convert_geographic(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/convert_geographic"
    assign_route = "/opengeodeweb_back/crs/assign_geographic"
    active_route = "/opengeodeweb_back/crs/active"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    lambert_point = first_point(client, point_set_id)

    full_data: test_utils.JsonData = {"id": point_set_id, **UTM}

    response = client.post(route, json=full_data)
    assert response.status_code == 200
    # The front rebuilds its local actor from the new light viewable
    assert type(response.get_json()["binary_light_viewable"]) is str
    assert response.get_json()["crs"] == UTM
    response = client.post(active_route, json={"id": point_set_id})
    assert response.get_json() == {"crs_name": "EPSG:32631", "crs_info": UTM}
    assert first_point(client, point_set_id) != lambert_point

    response = client.post(route, json={"id": point_set_id, **LAMBERT})
    assert response.status_code == 200
    response = client.post(active_route, json={"id": point_set_id})
    assert response.get_json()["crs_name"] == "EPSG:2154"
    assert first_point(client, point_set_id) == pytest.approx(lambert_point, abs=1e-6)

    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    client.post(assign_route, json={"id": brep_id, **LAMBERT})
    response = client.post(route, json={"id": brep_id, **UTM})
    assert response.status_code == 200
    response = client.post(active_route, json={"id": brep_id})
    assert response.get_json()["crs_name"] == "EPSG:32631"

    test_utils.test_route_wrong_params(client, route, full_data)


def test_convert_geographic_errors(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/convert_geographic"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]

    response = client.post(route, json={"id": point_set_id, **UTM})
    assert response.status_code == 400

    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **UTM})
    response = client.post(route, json={"id": point_set_id, **UTM})
    assert response.status_code == 400

    response = client.post(route, json={"id": "0" * 32, **UTM})
    assert response.status_code == 404


SOURCE = [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 0, "y": 10}]
TARGET = [{"x": 1000, "y": 2000}, {"x": 1000, "y": 2020}, {"x": 980, "y": 2000}]


def test_align(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/align"
    point_set_id = create_point_set(client)

    full_data: test_utils.JsonData = {
        "id": point_set_id,
        "source_points": SOURCE,
        "target_points": TARGET,
        **LAMBERT,
    }

    response = client.post(route, json=full_data)
    assert response.status_code == 200
    assert type(response.get_json()["binary_light_viewable"]) is str
    assert response.get_json()["crs"] == LAMBERT
    response = client.post("/opengeodeweb_back/crs/active", json={"id": point_set_id})
    assert response.get_json() == {"crs_name": "EPSG:2154", "crs_info": LAMBERT}
    assert first_point(client, point_set_id) == [1000, 2000, 5]

    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    response = client.post(route, json={**full_data, "id": brep_id})
    assert response.status_code == 200

    test_utils.test_route_wrong_params(client, route, full_data)


def test_align_errors(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/align"
    point_set_id = create_point_set(client)
    colinear = [{"x": 0, "y": 0}, {"x": 1, "y": 1}, {"x": 2, "y": 2}]

    response = client.post(
        route,
        json={
            "id": point_set_id,
            "source_points": colinear,
            "target_points": TARGET,
            **LAMBERT,
        },
    )
    assert response.status_code == 400


def test_align_pair_count(client: FlaskClient) -> None:
    point_set_id = create_point_set(client)
    # The schema asks for exactly 3 pairs: fewer cannot place the data without guessing
    response = post_align(client, point_set_id, source_points=SOURCE[:2], target_points=TARGET[:2])
    assert response.status_code == 400
    response = post_align(client, point_set_id, source_points=SOURCE, target_points=TARGET[:2])
    assert response.status_code == 400


def test_align_2d(client: FlaskClient) -> None:
    # 2D data has no Z: only X and Y move
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet2D", "test.og_pts2d")
    point_set_id = point_set["id"]
    response = post_align(client, point_set_id, source_points=SOURCE, target_points=TARGET)
    assert response.status_code == 200


def test_align_linked(client: FlaskClient) -> None:
    # A model and its wells share the local frame: one request aligns both
    point_set_id = create_point_set(client)
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    pairs = {"source_points": SOURCE, "target_points": TARGET}
    response = post_align(client, point_set_id, linked_ids=[brep_id], **pairs)
    assert response.status_code == 200
    [linked] = response.get_json()["linked"]
    assert linked["id"] == brep_id
    assert linked["crs"] == LAMBERT
    assert type(linked["binary_light_viewable"]) is str
    [fresh_brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    fresh_brep_id = fresh_brep["id"]
    assert post_align(client, fresh_brep_id, **pairs).status_code == 200
    assert brep_points(client, brep_id) == pytest.approx(brep_points(client, fresh_brep_id))

    # Re-aligning both from points picked on the aligned data restarts from the originals
    picked = [{**point, "picked": True} for point in TARGET]
    other_target = [{"x": 500, "y": 700}, {"x": 500, "y": 720}, {"x": 480, "y": 700}]
    response = post_align(
        client,
        point_set_id,
        linked_ids=[brep_id],
        source_points=picked,
        target_points=other_target,
    )
    assert response.status_code == 200
    assert (
        post_align(
            client, fresh_brep_id, source_points=SOURCE, target_points=other_target
        ).status_code
        == 200
    )
    assert brep_points(client, brep_id) == pytest.approx(brep_points(client, fresh_brep_id))


def test_align_linked_2d(client: FlaskClient) -> None:
    # 2D and 3D data each get the CRS of their own dimension
    point_set_id = create_point_set(client)
    [point_set_2d] = test_utils.check_save_viewable_file(client, "PointSet2D", "test.og_pts2d")
    point_set_2d_id = point_set_2d["id"]
    response = post_align(
        client,
        point_set_id,
        linked_ids=[point_set_2d_id],
        source_points=SOURCE,
        target_points=TARGET,
    )
    assert response.status_code == 200
    assert response.get_json()["linked"][0]["crs"] == LAMBERT


def test_align_linked_errors(client: FlaskClient) -> None:
    point_set_id = create_point_set(client)
    pairs = {"source_points": SOURCE, "target_points": TARGET}
    # Every data is checked before any is written: the main one stays untouched
    response = post_align(client, point_set_id, linked_ids=["0" * 32], **pairs)
    assert response.status_code == 404
    assert first_point(client, point_set_id) == pytest.approx([0, 0, 5])
    response = post_align(client, point_set_id, linked_ids=[point_set_id], **pairs)
    assert response.status_code == 400


def test_realign(client: FlaskClient) -> None:
    shifted_target = [{"x": 500, "y": 2000}, {"x": 500, "y": 2020}, {"x": 480, "y": 2000}]

    point_set_id = create_point_set(client)
    assert (
        post_align(client, point_set_id, source_points=SOURCE, target_points=TARGET).status_code
        == 200
    )
    # The points are picked again on the aligned data, where SOURCE now lies at TARGET
    picked = [{**point, "picked": True} for point in TARGET]
    assert (
        post_align(
            client, point_set_id, source_points=picked, target_points=shifted_target
        ).status_code
        == 200
    )
    fresh_id = create_point_set(client)
    assert (
        post_align(client, fresh_id, source_points=SOURCE, target_points=shifted_target).status_code
        == 200
    )
    # Re-aligning restarts from the original coordinates, not from the first alignment
    assert first_point(client, point_set_id) == pytest.approx(first_point(client, fresh_id))
    assert crs_names(client, point_set_id) == ["EPSG:2154", "points"]
    assert vertex_attribute_count(client, point_set_id) == vertex_attribute_count(client, fresh_id)

    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    assert (
        post_align(client, brep_id, source_points=SOURCE, target_points=TARGET).status_code == 200
    )
    assert (
        post_align(client, brep_id, source_points=picked, target_points=shifted_target).status_code
        == 200
    )


def test_align_after_assign(client: FlaskClient) -> None:
    assign_route = "/opengeodeweb_back/crs/assign_geographic"

    # Assigning keeps the original coordinates: re-aligning always restarts from them
    point_set_id = create_point_set(client)
    client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    assert crs_names(client, point_set_id) == ["EPSG:2154", "points"]
    assert (
        post_align(client, point_set_id, source_points=SOURCE, target_points=TARGET).status_code
        == 200
    )
    fresh_id = create_point_set(client)
    assert (
        post_align(client, fresh_id, source_points=SOURCE, target_points=TARGET).status_code == 200
    )
    assert first_point(client, point_set_id) == pytest.approx(first_point(client, fresh_id))
    attribute_count = vertex_attribute_count(client, point_set_id)
    # The points are picked again on the aligned data, where SOURCE now lies at TARGET
    assert (
        post_align(
            client,
            point_set_id,
            source_points=[{**point, "picked": True} for point in TARGET],
            target_points=TARGET,
        ).status_code
        == 200
    )
    assert first_point(client, point_set_id) == pytest.approx(first_point(client, fresh_id))
    assert crs_names(client, point_set_id) == ["EPSG:2154", "points"]
    assert vertex_attribute_count(client, point_set_id) == attribute_count
    # Typed points are original coordinates: they are not mapped back
    other_target = [{"x": 500, "y": 700}, {"x": 500, "y": 720}, {"x": 480, "y": 700}]
    assert (
        post_align(
            client, point_set_id, source_points=SOURCE, target_points=other_target
        ).status_code
        == 200
    )
    other_fresh_id = create_point_set(client)
    assert (
        post_align(
            client, other_fresh_id, source_points=SOURCE, target_points=other_target
        ).status_code
        == 200
    )
    assert first_point(client, point_set_id) == pytest.approx(first_point(client, other_fresh_id))

    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    client.post(assign_route, json={"id": brep_id, **LAMBERT})
    assert (
        post_align(client, brep_id, source_points=SOURCE, target_points=TARGET).status_code == 200
    )
    [fresh_brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    fresh_brep_id = fresh_brep["id"]
    assert (
        post_align(client, fresh_brep_id, source_points=SOURCE, target_points=TARGET).status_code
        == 200
    )
    assert brep_points(client, brep_id) == pytest.approx(brep_points(client, fresh_brep_id))
    with client.application.app_context():
        brep = geode_functions.load_geode_object(brep_id)
    assert isinstance(brep, GeodeBRep)
    for mesh in brep.crs_meshes():
        crs_manager = mesh.main_coordinate_reference_system_manager()
        assert crs_manager.active_coordinate_reference_system_name() == "EPSG:2154"
        assert sorted(crs_manager.coordinate_reference_system_names()) == ["EPSG:2154", "points"]


WGS84 = {"authority": "EPSG", "code": "4326", "name": "WGS 84"}
PSEUDO_MERCATOR = {"authority": "EPSG", "code": "3857", "name": "WGS 84 / Pseudo-Mercator"}


def test_reassign_after_convert(client: FlaskClient) -> None:
    assign_route = "/opengeodeweb_back/crs/assign_geographic"
    convert_route = "/opengeodeweb_back/crs/convert_geographic"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    client.post(convert_route, json={"id": point_set_id, **UTM})
    stale_utm_point = first_point(client, point_set_id)

    # EPSG:2154 is still registered (inactive) after the conversion
    response = client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    assert response.status_code == 200
    response = client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    assert response.status_code == 400

    # Relabelling then converting must reproject, not reactivate the stale EPSG:32631
    client.post(assign_route, json={"id": point_set_id, **PSEUDO_MERCATOR})
    response = client.post(convert_route, json={"id": point_set_id, **UTM})
    assert response.status_code == 200
    assert first_point(client, point_set_id) != pytest.approx(stale_utm_point)


def test_convert_out_of_domain(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    convert_route = "/opengeodeweb_back/crs/convert_geographic"
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **LAMBERT})
    client.post(convert_route, json={"id": point_set_id, **UTM})
    # UTM metres read as degrees give an invalid latitude
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **WGS84})
    response = client.post(convert_route, json={"id": point_set_id, **LAMBERT})
    assert response.status_code == 400
    # The cause given by PROJ / OpenGeode is kept in the message
    description = response.get_json()["description"]
    assert description.startswith("Coordinates cannot be converted to EPSG:2154: ")
    assert len(description) > len("Coordinates cannot be converted to EPSG:2154: ")


def test_colinear_points_whatever_their_scale() -> None:
    # Lambert-93 coordinates: the check is relative to the size of the triangle
    assert crs_alignment.colinear(frame((700000, 6600000), (700010, 6600010), (700020, 6600020)))
    assert not crs_alignment.colinear(
        frame((700000, 6600000), (700010, 6600000), (700000, 6600010))
    )
    assert crs_alignment.colinear(frame((0, 0), (0, 0), (1, 1)))
    assert not crs_alignment.colinear(frame((0, 0), (1e-3, 0), (0, 1e-3)))


def test_saved_native_file_keeps_its_crs(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **LAMBERT})
    with client.application.app_context():
        data = Data.get(point_set_id)
        assert data is not None
        native_path = Path(geode_functions.data_file_path(point_set_id, data.native_file))
        upload_path = Path(geode_functions.upload_file_path("georeferenced.og_pts3d"))
    upload_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(native_path, upload_path)
    try:
        response = client.post(
            "/opengeodeweb_back/save_viewable_file",
            json={"geode_object_type": "PointSet3D", "filename": "georeferenced.og_pts3d"},
        )
    finally:
        upload_path.unlink()
    assert response.status_code == 200
    [item] = response.get_json()["data"]
    assert item["crs"] == LAMBERT
    # The copy lives in the shared test data folder: it must not outlive the test
    assert not upload_path.exists()


def test_round_trips_do_not_grow_the_native_file(client: FlaskClient) -> None:
    convert_route = "/opengeodeweb_back/crs/convert_geographic"
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **LAMBERT})
    client.post(convert_route, json={"id": point_set_id, **UTM})
    client.post(convert_route, json={"id": point_set_id, **LAMBERT})
    attribute_count = vertex_attribute_count(client, point_set_id)

    for _ in range(2):
        client.post(convert_route, json={"id": point_set_id, **UTM})
        client.post(convert_route, json={"id": point_set_id, **LAMBERT})
    assert vertex_attribute_count(client, point_set_id) == attribute_count


def test_unknown_crs(client: FlaskClient) -> None:
    unknown = {"authority": "FOO", "code": "1", "name": "Unknown"}
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]

    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **unknown}
    )
    assert response.status_code == 400
    response = client.post(
        "/opengeodeweb_back/crs/align",
        json={
            "id": create_point_set(client),
            "source_points": SOURCE,
            "target_points": TARGET,
            **unknown,
        },
    )
    assert response.status_code == 400

    # The name comes from the CRS list, not from the request
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic",
        json={"id": point_set_id, **LAMBERT, "name": "Wrong name"},
    )
    assert response.get_json()["crs"] == LAMBERT
    response = client.post(
        "/opengeodeweb_back/crs/convert_geographic", json={"id": point_set_id, **unknown}
    )
    assert response.status_code == 400


def test_vertical_crs_not_offered(client: FlaskClient) -> None:
    # A height-only CRS cannot place X and Y
    vertical = {"authority": "EPSG", "code": "7839", "name": "NZVD2016 height"}
    response = client.post(
        "/opengeodeweb_back/crs/geographic_list", json={"geode_object_type": "PointSet3D"}
    )
    codes = {(crs["authority"], crs["code"]) for crs in response.get_json()["crs_list"]}
    assert ("EPSG", "7839") not in codes
    assert ("EPSG", "2193") in codes
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": point_set["id"], **vertical}
    )
    assert response.status_code == 400


def test_assign_only_rewrites_the_native_file(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    point_set_id = point_set["id"]
    with client.application.app_context():
        data = Data.get(point_set_id)
        assert data is not None
        assert data.viewable_file is not None
        viewable_path = Path(geode_functions.data_file_path(point_set_id, data.viewable_file))
    viewable_mtime = viewable_path.stat().st_mtime_ns

    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **LAMBERT}
    )
    assert response.status_code == 200
    assert viewable_path.stat().st_mtime_ns == viewable_mtime


def test_unreadable_crs_does_not_fail_the_data_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crs_functions, "geographic_info", raise_unreadable_crs)
    assert crs_functions.active_crs(GeodePointSet3D()) is None


def test_proj_finds_its_database() -> None:
    # Packaged apps move libproj away from the opengeode share folder
    assert (Path(os.environ["PROJ_DATA"]) / "proj.db").is_file()


def test_assign_crs_without_area_of_use(client: FlaskClient) -> None:
    # proj.db gives some CRS an extent without bounds: the check must not fail on them
    sad69 = {"authority": "EPSG", "code": "29118", "name": "SAD69 / UTM zone 18N"}
    point_set_id = create_point_set(client, [{"x": 500000, "y": 100000, "z": 0}])
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": point_set_id, **sad69}
    )
    assert response.status_code == 200
    assert response.get_json()["crs"] == sad69


def test_assign_geographic_plausibility(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    for point, implausible in (
        ({"x": 650000, "y": 6860000, "z": 0}, False),
        # Local coordinates read as Lambert-93 land far outside the Earth
        ({"x": 6710278, "y": 48021667, "z": 0}, True),
        ({"x": 1e9, "y": 1e9, "z": 0}, True),
        # Lands on the Earth, but far from France where Lambert-93 is used
        ({"x": 1000, "y": 1000, "z": 0}, True),
    ):
        point_set_id = create_point_set(client, [point])
        response = client.post(route, json={"id": point_set_id, **LAMBERT})
        # A warning only: the CRS is assigned anyway
        assert response.status_code == 200
        assert response.get_json()["crs"] == LAMBERT
        assert response.get_json()["implausible"] is implausible


def test_assign_only_plausible(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    # Local coordinates: implausible in Lambert-93
    local_id = create_point_set(client, [{"x": 1000, "y": 1000, "z": 0}])
    plausible_id = create_point_set(client, [{"x": 650000, "y": 6860000, "z": 0}])
    response = client.post(
        route,
        json={"id": local_id, "linked_ids": [plausible_id], "only_plausible": True, **LAMBERT},
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["implausible"] is True
    assert "crs" not in body
    [linked] = body["linked"]
    assert linked == {
        "id": plausible_id,
        "crs": LAMBERT,
        "default_crs": {"name": "EPSG:2154", "dimension": 3},
        "implausible": False,
    }
    # The refused data was not written
    assert active_crs(client, local_id) is None
    assert active_crs(client, plausible_id) == LAMBERT


def test_convert_geographic_model_returns_bounding_box(client: FlaskClient) -> None:
    assign_route = "/opengeodeweb_back/crs/assign_geographic"
    route = "/opengeodeweb_back/crs/convert_geographic"
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    client.post(assign_route, json={"id": brep["id"], **LAMBERT})
    response = client.post(route, json={"id": brep["id"], **UTM})
    assert response.status_code == 200
    assert "mesh_components" not in response.get_json()
    bounding_box = base64.b64decode(response.get_json()["binary_light_viewable"], validate=True)
    assert b'type="PolyData"' in bounding_box


def test_assign_geographic_model_without_block_meshes(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    # Models built from surfaces often keep their blocks without mesh
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "corbi.og_brep")
    response = client.post(route, json={"id": brep["id"], **LAMBERT})
    assert response.status_code == 200
    assert response.get_json()["crs"] == LAMBERT
    assert active_crs(client, brep["id"]) == LAMBERT


def test_assign_linked(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    point_set_id = create_point_set(client)
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    response = client.post(route, json={"id": point_set_id, "linked_ids": [brep_id], **LAMBERT})
    assert response.status_code == 200
    [linked] = response.get_json()["linked"]
    assert linked["id"] == brep_id
    assert linked["crs"] == LAMBERT
    assert isinstance(linked["implausible"], bool)
    assert active_crs(client, brep_id) == LAMBERT
    assert active_crs(client, point_set_id) == LAMBERT


def test_convert_linked(client: FlaskClient) -> None:
    assign_route = "/opengeodeweb_back/crs/assign_geographic"
    route = "/opengeodeweb_back/crs/convert_geographic"
    [first] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    first_id = first["id"]
    [second] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    second_id = second["id"]
    client.post(assign_route, json={"id": first_id, "linked_ids": [second_id], **LAMBERT})
    response = client.post(route, json={"id": first_id, "linked_ids": [second_id], **UTM})
    assert response.status_code == 200
    [linked] = response.get_json()["linked"]
    assert linked["id"] == second_id
    assert linked["crs"] == UTM
    assert type(linked["binary_light_viewable"]) is str
    assert first_point(client, second_id) == pytest.approx(first_point(client, first_id))


def test_assign_and_convert_linked_errors(client: FlaskClient) -> None:
    assign_route = "/opengeodeweb_back/crs/assign_geographic"
    convert_route = "/opengeodeweb_back/crs/convert_geographic"
    point_set_id = create_point_set(client)
    # Every data is checked before any is written: the main one stays untouched
    response = client.post(
        assign_route, json={"id": point_set_id, "linked_ids": ["0" * 32], **LAMBERT}
    )
    assert response.status_code == 404
    assert active_crs(client, point_set_id) is None
    response = client.post(
        assign_route, json={"id": point_set_id, "linked_ids": [point_set_id], **LAMBERT}
    )
    assert response.status_code == 400
    # A linked data without CRS cannot be converted: nothing is converted
    other_id = create_point_set(client)
    client.post(assign_route, json={"id": point_set_id, **LAMBERT})
    response = client.post(
        convert_route, json={"id": point_set_id, "linked_ids": [other_id], **UTM}
    )
    assert response.status_code == 400
    assert active_crs(client, point_set_id) == LAMBERT


def test_assign_linked_skips_data_without_crs_support(client: FlaskClient) -> None:
    route = "/opengeodeweb_back/crs/assign_geographic"
    point_set_id = create_point_set(client, [{"x": 650000, "y": 6860000, "z": 0}])
    # A grid cannot be assigned a CRS: a batch of mixed data is assigned without it
    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", "test.og_lrgd3d")
    response = client.post(route, json={"id": point_set_id, "linked_ids": [grid["id"]], **LAMBERT})
    assert response.status_code == 200
    assert response.get_json()["crs"] == LAMBERT
    assert response.get_json()["linked"] == [{"id": grid["id"], "unsupported": True}]
    assert active_crs(client, point_set_id) == LAMBERT
    # Whichever comes first: the grid as the main data does not keep the others out
    other_id = create_point_set(client, [{"x": 650000, "y": 6860000, "z": 0}])
    response = client.post(route, json={"id": grid["id"], "linked_ids": [other_id], **LAMBERT})
    assert response.get_json()["unsupported"] is True
    assert response.get_json()["linked"] == [
        {
            "id": other_id,
            "crs": LAMBERT,
            "default_crs": {"name": "EPSG:2154", "dimension": 3},
            "implausible": False,
        }
    ]


def wire_points(client: FlaskClient, data_id: str) -> list[list[float]]:
    with client.application.app_context():
        wire = geode_functions.load_geode_object(data_id)
    assert isinstance(wire, GeodeWire)
    points = []
    for mesh in wire.crs_meshes():
        manager = mesh.coordinate_reference_system_manager3D()
        if manager.nb_coordinate_reference_systems() > 0:
            crs = manager.active_coordinate_reference_system()
            points.extend(crs.point(vertex) for vertex in range(mesh.nb_vertices()))
    return [[point.value(i) for i in range(3)] for point in points]


def test_convert_well(client: FlaskClient) -> None:
    [well] = test_utils.check_save_viewable_file(client, "Well", "test.og_well")
    original = wire_points(client, well["id"])
    for crs, name in ((UTM, "EPSG:32631"), (LAMBERT, "EPSG:2154")):
        response = client.post(
            "/opengeodeweb_back/crs/convert_geographic", json={"id": well["id"], **crs}
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["crs"] == crs
        assert body["default_crs"] == {"name": name, "dimension": 3}
        assert type(body["binary_light_viewable"]) is str
        if crs == UTM:
            converted = wire_points(client, well["id"])
            assert converted[0] == pytest.approx([452013.623, 5411682.073, 80], abs=1e-2)
    assert wire_points(client, well["id"]) == pytest.approx(np.array(original), abs=1e-3)


def test_assign_well(client: FlaskClient) -> None:
    [well] = test_utils.check_save_viewable_file(client, "Well", "test.og_well")
    original = wire_points(client, well["id"])
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": well["id"], **UTM}
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["crs"] == UTM
    assert body["default_crs"] == {"name": "EPSG:32631", "dimension": 3}
    # The viewables name the points after the CRS: they are written again
    assert type(body["binary_light_viewable"]) is str
    assert wire_points(client, well["id"]) == original


def test_assign_linked_well(client: FlaskClient) -> None:
    point_set_id = create_point_set(client, [{"x": 650000, "y": 6860000, "z": 0}])
    [wire] = test_utils.check_save_viewable_file(client, "Wire", "test.og_wire")
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic",
        json={"id": point_set_id, "linked_ids": [wire["id"]], "only_plausible": True, **LAMBERT},
    )
    assert response.status_code == 200
    # The 3D position of the wire is near the origin, not its measured depths
    assert response.get_json()["linked"] == [{"id": wire["id"], "implausible": True}]


def test_align_linked_wire(client: FlaskClient) -> None:
    # A re-aligned model restarts from its original coordinates, its wire from the displayed ones:
    # both must follow the same move
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    [wire] = test_utils.check_save_viewable_file(client, "Wire", "test.og_wire")
    original = wire_points(client, wire["id"])
    picked = [{**point, "picked": True} for point in TARGET]
    other_target = [{"x": 500, "y": 700}, {"x": 500, "y": 720}, {"x": 480, "y": 700}]
    for source, target in ((SOURCE, TARGET), (picked, other_target), (SOURCE, TARGET)):
        response = post_align(
            client,
            brep["id"],
            linked_ids=[wire["id"]],
            source_points=source,
            target_points=target,
        )
        assert response.status_code == 200
        [linked] = response.get_json()["linked"]
        assert linked["crs"] == LAMBERT
        assert linked["default_crs"] == {"name": "EPSG:2154", "dimension": 3}
    realigned = wire_points(client, wire["id"])
    [fresh_wire] = test_utils.check_save_viewable_file(client, "Wire", "test.og_wire")
    response = post_align(client, fresh_wire["id"], source_points=SOURCE, target_points=TARGET)
    assert response.status_code == 200
    aligned = wire_points(client, fresh_wire["id"])
    assert realigned == pytest.approx(np.array(aligned), abs=1e-6)
    # Only XY move
    assert [point[2] for point in aligned] == [point[2] for point in original]


LIST_ROUTE = "/opengeodeweb_back/crs/list"
SET_ACTIVE_ROUTE = "/opengeodeweb_back/crs/set_active"


def _converted_point_set(client: FlaskClient) -> str:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    client.post("/opengeodeweb_back/crs/assign_geographic", json={"id": point_set["id"], **LAMBERT})
    client.post("/opengeodeweb_back/crs/convert_geographic", json={"id": point_set["id"], **UTM})
    data_id: str = point_set["id"]
    return data_id


def test_list_point_set(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    full_data: test_utils.JsonData = {"id": point_set["id"]}
    response = client.post(LIST_ROUTE, json=full_data)
    assert response.status_code == 200
    assert response.get_json() == {
        "crs_list": [{"name": "points", "dimension": 3, "active": True}],
        "default_crs": {"name": "points", "dimension": 3},
    }
    test_utils.test_route_wrong_params(client, LIST_ROUTE, full_data)


def test_list_after_convert(client: FlaskClient) -> None:
    point_set_id = _converted_point_set(client)
    crs_list = client.post(LIST_ROUTE, json={"id": point_set_id}).get_json()["crs_list"]
    entries = {entry["name"]: entry for entry in crs_list}
    assert {"EPSG:2154", "EPSG:32631"} <= set(entries)
    assert entries["EPSG:2154"] == {
        "name": "EPSG:2154",
        "dimension": 3,
        "active": False,
        "crs_info": LAMBERT,
    }
    assert entries["EPSG:32631"] == {
        "name": "EPSG:32631",
        "dimension": 3,
        "active": True,
        "crs_info": UTM,
    }
    assert {entry["dimension"] for entry in crs_list} == {3}


def test_set_active(client: FlaskClient) -> None:
    point_set_id = _converted_point_set(client)
    full_data: test_utils.JsonData = {"id": point_set_id, "dimension": 3, "crs_name": "EPSG:2154"}
    response = client.post(SET_ACTIVE_ROUTE, json=full_data)
    assert response.status_code == 200
    body = response.get_json()
    crs_list = client.post(LIST_ROUTE, json={"id": point_set_id}).get_json()["crs_list"]
    entries = {entry["name"]: entry for entry in crs_list}
    assert entries["EPSG:2154"]["active"] is True
    assert entries["EPSG:32631"]["active"] is False
    # The viewables hold every CRS: the front only shows the activated one
    assert body == {"default_crs": {"name": "EPSG:2154", "dimension": 3}}
    assert active_crs(client, point_set_id) == LAMBERT
    test_utils.test_route_wrong_params(client, SET_ACTIVE_ROUTE, full_data)


def test_set_active_already_active(client: FlaskClient) -> None:
    point_set_id = _converted_point_set(client)
    listed = client.post(LIST_ROUTE, json={"id": point_set_id}).get_json()
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": point_set_id, "dimension": 3, "crs_name": "EPSG:32631"}
    )
    assert response.status_code == 200
    assert response.get_json()["default_crs"] == listed["default_crs"]
    assert client.post(LIST_ROUTE, json={"id": point_set_id}).get_json() == listed


def test_set_active_errors(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": point_set["id"], "dimension": 3, "crs_name": "unknown"}
    )
    assert response.status_code == 400
    assert "No 3D CRS named unknown" in response.get_json()["description"]
    # The name exists, but not among the CRSs of that dimension
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": point_set["id"], "dimension": 1, "crs_name": "points"}
    )
    assert response.status_code == 400
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": point_set["id"], "dimension": 4, "crs_name": "points"}
    )
    assert response.status_code == 400

    [grid] = test_utils.check_save_viewable_file(client, "LightRegularGrid3D", "test.og_lrgd3d")
    assert client.post(LIST_ROUTE, json={"id": grid["id"]}).status_code == 400
    assert client.post(LIST_ROUTE, json={"id": "0" * 32}).status_code == 404


def test_list_model_union(client: FlaskClient) -> None:
    [brep] = test_utils.check_save_viewable_file(client, "BRep", "cube.og_brep")
    brep_id = brep["id"]
    # Components may hold different CRSs: one corner lacks the "local" CRS
    with client.application.app_context():
        data, geode_object = crs_functions.load_crs_object(brep_id)
        assert isinstance(geode_object, GeodeBRep)
        identity = frame((0, 0), (1, 0), (0, 1))
        geode_object.create_crs(
            "local",
            crs_alignment.coordinate_system(identity),
            crs_alignment.coordinate_system(identity),
        )
        # Creating a CRS activates it
        geode_object.set_active_crs_of_dimension("points", 3)
        corner = next(iter(geode_object.brep.corners()))
        geode_object.builder().corner_mesh_builder(
            corner
        ).main_coordinate_reference_system_manager_builder().delete_coordinate_reference_system(
            "local"
        )
        write_native(geode_object, geode_functions.data_file_path(brep_id, data.native_file))

    crs_list = client.post(LIST_ROUTE, json={"id": brep_id}).get_json()["crs_list"]
    assert {"name": "local", "dimension": 3, "active": False} in crs_list
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": brep_id, "dimension": 3, "crs_name": "local"}
    )
    assert response.status_code == 200
    crs_list = client.post(LIST_ROUTE, json={"id": brep_id}).get_json()["crs_list"]
    # The corner without "local" keeps "points" active
    assert {"name": "local", "dimension": 3, "active": True} in crs_list
    assert {"name": "points", "dimension": 3, "active": False} in crs_list


def test_list_well(client: FlaskClient) -> None:
    [well] = test_utils.check_save_viewable_file(client, "Well", "test.og_well")
    # The project takes this CRS
    assert well["crs"] == LAMBERT
    assert well["default_crs"] == {"name": "position_3D", "dimension": 3}
    body = client.post(LIST_ROUTE, json={"id": well["id"]}).get_json()
    assert body["crs_list"] == [
        {"name": "position_3D", "dimension": 3, "active": True, "crs_info": LAMBERT},
        {"name": "points", "dimension": 1, "active": True},
    ]
    assert body["default_crs"] == {"name": "position_3D", "dimension": 3}
    # Any dimension can be activated: the front shows it, the default CRS keeps its rule
    response = client.post(
        SET_ACTIVE_ROUTE, json={"id": well["id"], "dimension": 1, "crs_name": "points"}
    )
    assert response.status_code == 200
    assert response.get_json() == {"default_crs": {"name": "position_3D", "dimension": 3}}


def test_georeference_only_1d_crs(client: FlaskClient) -> None:
    [well] = test_utils.check_save_viewable_file(client, "Well", "test.og_well")
    with client.application.app_context():
        data, geode_object = crs_functions.load_crs_object(well["id"])
        geode_object.delete_crs("position_3D")
        write_native(geode_object, geode_functions.data_file_path(well["id"], data.native_file))
    for route in ("assign_geographic", "convert_geographic"):
        response = client.post(f"/opengeodeweb_back/crs/{route}", json={"id": well["id"], **UTM})
        assert response.status_code == 400
        assert "no 2D or 3D CRS" in response.get_json()["description"]
    # Linked to another data, it is left as it is instead of failing the batch
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic",
        json={"id": point_set["id"], "linked_ids": [well["id"]], **LAMBERT},
    )
    assert response.status_code == 200
    assert response.get_json()["linked"] == [{"id": well["id"], "unsupported": True}]
    response = client.post("/opengeodeweb_back/crs/active", json={"id": well["id"]})
    assert response.get_json() == {"crs_name": "points"}


def test_default_crs_in_data_response(client: FlaskClient) -> None:
    [point_set] = test_utils.check_save_viewable_file(client, "PointSet3D", "test.og_pts3d")
    assert point_set["default_crs"] == {"name": "points", "dimension": 3}
    response = client.post(
        "/opengeodeweb_back/crs/assign_geographic", json={"id": point_set["id"], **LAMBERT}
    )
    assert response.get_json()["default_crs"] == {"name": "EPSG:2154", "dimension": 3}
    response = client.post(
        "/opengeodeweb_back/crs/convert_geographic", json={"id": point_set["id"], **UTM}
    )
    assert response.get_json()["default_crs"] == {"name": "EPSG:32631", "dimension": 3}
