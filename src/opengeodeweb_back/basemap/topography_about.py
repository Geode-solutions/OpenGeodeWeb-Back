"""The file telling where the heights of a topography come from, kept with its data."""

from __future__ import annotations

# Standard library imports
import json
from pathlib import Path
from typing import Any

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.basemap.basemap_files import write_whole

# In the data folder: only topographies have one
TOPOGRAPHY_FILE = "topography.json"
# False while the topography is online: out of the exported project, until the user adds it
IN_PROJECT = "in_project"


def _file(data_id: str) -> Path:
    return Path(geode_functions.data_file_path(data_id, TOPOGRAPHY_FILE))


def _read(data_id: str) -> dict[str, Any]:
    about: dict[str, Any] = json.loads(_file(data_id).read_text(encoding="utf-8"))
    return about


def _write(data_id: str, about: dict[str, Any]) -> None:
    write_whole(_file(data_id), json.dumps(about, ensure_ascii=False).encode())


def save_online(data_id: str, about: dict[str, Any]) -> None:
    _write(data_id, about | {IN_PROJECT: False})


def is_topography(data_id: str) -> bool:
    return _file(data_id).is_file()


def is_online(data_id: str) -> bool:
    try:
        about = _read(data_id)
    except FileNotFoundError:
        # No topography
        return False
    # Without the key, it was made before topographies could be online: it is in its project
    return not about.get(IN_PROJECT, True)


def add_to_project(data_id: str) -> None:
    _write(data_id, _read(data_id) | {IN_PROJECT: True})
