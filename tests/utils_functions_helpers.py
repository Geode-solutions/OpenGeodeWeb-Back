"""Helpers of the utils functions tests."""

from __future__ import annotations

# Standard library imports
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
import flask
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.database.data import Data

if TYPE_CHECKING:
    from collections.abc import Callable

    from opengeodeweb_back.geode_objects.geode_object import GeodeObject


def data_count() -> int:
    return get_session().query(Data).count()


def data_folders(app: flask.Flask) -> set[str]:
    return {path.name for path in Path(app.config["DATA_FOLDER_PATH"]).iterdir()}


def failing_second_save(
    calls: list[str], save_all: Callable[[GeodeObject, Data, str], dict[str, object]]
) -> Callable[[GeodeObject, Data, str], dict[str, object]]:
    """Records the id of each saved data, and aborts the save of the second one."""

    def failing_save(geode_object: GeodeObject, data: Data, data_path: str) -> dict[str, object]:
        calls.append(data.id)
        if len(calls) == 2:
            flask.abort(500, "Save failed")
        return save_all(geode_object, data, data_path)

    return failing_save
