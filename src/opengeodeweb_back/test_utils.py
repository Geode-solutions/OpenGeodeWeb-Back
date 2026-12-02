from __future__ import annotations

# Standard library imports
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Third party imports
from werkzeug.datastructures import FileStorage

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask.testing import FlaskClient

# Local application imports

JsonData = dict[str, Any]


def _check(condition: bool, message: str) -> None:  # noqa: FBT001
    # Explicit raise instead of assert: this module is not rewritten by pytest
    # and asserts are stripped when Python runs with -O.
    if not condition:
        raise AssertionError(message)


def test_route_wrong_params(
    client: FlaskClient,
    route: str,
    get_full_data: Callable[[], JsonData],
) -> None:
    _check_wrong_params_at(client, route, get_full_data, [])


def _check_wrong_params_at(
    client: FlaskClient,
    route: str,
    get_full_data: Callable[[], JsonData],
    path: list[str | int],
) -> None:
    def get_json() -> tuple[JsonData, Any]:
        json = get_full_data()
        target: Any = json
        for sub_path in path:
            target = target[sub_path]
        return json, target

    data = get_json()[1]
    if isinstance(data, dict):
        for key, value in data.items():
            json, target = get_json()
            target.pop(key)
            response = client.post(route, json=json)
            if response.status_code == HTTPStatus.BAD_REQUEST:
                error_description: str = response.get_json()["description"]
                _check(
                    "must contain" in error_description and f"'{key}'" in error_description,
                    f"{route}: missing '{key}' gave unexpected error: {error_description}",
                )
            if isinstance(value, (dict, list)):
                _check_wrong_params_at(client, route, get_full_data, [*path, key])

        json, target = get_json()
        target["dumb_key"] = "dumb_value"
        response = client.post(route, json=json)
        _check(
            response.status_code == HTTPStatus.BAD_REQUEST,
            f"{route}: extra 'dumb_key' gave status {response.status_code}, expected 400",
        )
        error_description = response.get_json()["description"]
        _check(
            "must not contain" in error_description and "'dumb_key'" in error_description,
            f"{route}: extra 'dumb_key' gave unexpected error: {error_description}",
        )
    elif isinstance(data, list) and data:
        _check_wrong_params_at(client, route, get_full_data, [*path, 0])


def check_upload_file(client: FlaskClient, filename: str) -> None:
    # Test data lives in the "data" folder of the tests' project folder
    file = Path(client.application.config["PROJECT_FOLDER_PATH"]) / "data" / filename
    response = client.put(
        "/opengeodeweb_back/upload_file",
        data={"file": FileStorage(file.open("rb"))},
    )
    _check(response.status_code == HTTPStatus.CREATED, f"Upload of {filename} failed")


def check_save_viewable_file(
    client: FlaskClient,
    geode_object_type: str,
    filename: str,
) -> list[JsonData]:
    """Upload and import a file, check every created item and return them all.

    A file holding several objects gives one item per object, in file order.
    """
    check_upload_file(client, filename)
    route = "/opengeodeweb_back/save_viewable_file"

    def get_full_data() -> JsonData:
        return {
            "geode_object_type": geode_object_type,
            "filename": filename,
        }

    response = client.post(route, json=get_full_data())
    _check(response.status_code == HTTPStatus.OK, f"Saving {filename} failed")
    items: list[JsonData] = response.get_json()["data"]
    _check(len(items) > 0, f"Saving {filename} created no data")
    for item in items:
        _check(type(item["native_file"]) is str, "native_file is not a string")
        _check(type(item["viewable_file"]) is str, "viewable_file is not a string")
        _check(type(item.get("id")) is str, "id is not a string")
        _check(
            item["viewer_object_type"] in ["image", "mesh", "model"],
            "viewer_object_type is not image, mesh or model",
        )
        _check(type(item["binary_light_viewable"]) is str, "binary_light_viewable is not a string")
        for component in item.get("mesh_components", []):
            if component["type"] == "Block":
                continue
            _check(
                type(component.get("binary_light_viewable")) is str,
                f"Mesh component {component['geode_id']} has no light viewable",
            )

    # Test all params
    test_route_wrong_params(client, route, get_full_data)
    return items
