"""Helpers of the utils functions tests."""

from __future__ import annotations

# Standard library imports
from pathlib import Path
from typing import TYPE_CHECKING

# Third party imports
from opengeodeweb_microservice.database.connection import get_session
from opengeodeweb_microservice.database.data import Data

if TYPE_CHECKING:
    import flask


def data_count() -> int:
    return get_session().query(Data).count()


def data_folders(app: flask.Flask) -> set[str]:
    return {path.name for path in Path(app.config["DATA_FOLDER_PATH"]).iterdir()}
