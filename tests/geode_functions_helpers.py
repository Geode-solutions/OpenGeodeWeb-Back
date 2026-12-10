"""Helpers of the geode functions tests."""

from __future__ import annotations

# Standard library imports
import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

# Local application imports
from opengeodeweb_back import geode_functions
from opengeodeweb_back.geode_objects import geode_objects
from opengeodeweb_back.routes.schemas.allowed_objects import AllowedObject

if TYPE_CHECKING:
    from opengeodeweb_back.geode_objects.geode_object import GeodeObject

output_folder = Path("./output").resolve()


def check_save_and_output_extensions(geode_object: GeodeObject, file_absolute_path: str) -> None:
    data_name = geode_object.identifier.name() or Path(file_absolute_path).name
    if geode_object.is_viewable():
        viewable_file_path = geode_object.save_viewable(str(output_folder / data_name))
        Path(viewable_file_path).unlink()
    if geode_object.is_viewable():
        light_viewable_file_path = geode_object.save_light_viewable(str(output_folder / data_name))
        Path(light_viewable_file_path).unlink()
        shutil.rmtree(Path(light_viewable_file_path).with_suffix(""), ignore_errors=True)
        bounding_box_file_path = geode_object.save_bounding_box_viewable(
            str(output_folder / f"{data_name}_box")
        )
        assert bounding_box_file_path.endswith(".vtp")
        assert Path(bounding_box_file_path).read_bytes().startswith(b"<?xml")
        Path(bounding_box_file_path).unlink()
    geode_objects_output_extensions = geode_functions.geode_object_output_extensions(geode_object)
    assert type(geode_objects_output_extensions) is dict
    for (
        output_geode_object_type,
        output_geode_extensions,
    ) in geode_objects_output_extensions.items():
        for (
            output_extension,
            output_is_saveable,
        ) in output_geode_extensions.items():
            uu_id = str(uuid.uuid4()).replace("-", "")
            filename = f"{uu_id}.{output_extension}"
            if output_is_saveable:
                saved_files = geode_objects[output_geode_object_type].save(
                    geode_object,
                    str(output_folder / filename),
                )
                assert type(saved_files) is list
                for saved_file in saved_files:
                    Path(saved_file).unlink()


def allowed_objects(
    *entries: tuple[str, str, float, int],
) -> dict[str, AllowedObject]:
    return {
        object_type: AllowedObject(
            is_loadable=is_loadable,
            object_priority=priority,
            loadable_family=family,
        )
        for object_type, family, is_loadable, priority in entries
    }
