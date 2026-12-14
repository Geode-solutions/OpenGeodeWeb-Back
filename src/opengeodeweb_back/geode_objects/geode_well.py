# Standard library imports
from __future__ import annotations

from typing import TYPE_CHECKING, override

import geode_viewables as viewables

# Third party imports
import opengeode_geosciences as og_geosciences
import opengeode_inspector as og_inspector
import opengeode_inspector_geosciences as og_inspector_geosciences

# Local application imports
from .geode_wire import GeodeWire

if TYPE_CHECKING:
    from collections.abc import Sequence

    import opengeode as og
    from opengeodeweb_microservice.database.data_types import GeodeModelType


class GeodeWell(GeodeWire):
    well: og_geosciences.Well

    def __init__(self, well: og_geosciences.Well | None = None) -> None:
        self.well = well if well is not None else og_geosciences.Well()
        super().__init__(self.well)

    @override
    @classmethod
    def geode_object_type(cls) -> GeodeModelType:
        return "Well"

    @override
    def native_extension(self) -> str:
        return self.well.native_extension()

    @override
    def builder(self) -> og_geosciences.WellBuilder:
        return og_geosciences.WellBuilder(self.well)

    @override
    @classmethod
    def load(cls, filename: str) -> Sequence[GeodeWell]:
        return [GeodeWell(obj) for obj in og_geosciences.load_well(filename)]

    @override
    @classmethod
    def additional_files(cls, filename: str) -> og.AdditionalFiles:
        return og_geosciences.well_additional_files(filename)

    @override
    @classmethod
    def is_loadable(cls, filename: str) -> og.Percentage:
        return og_geosciences.is_well_loadable(filename)

    @override
    @classmethod
    def input_extensions(cls) -> list[str]:
        return og_geosciences.WellInputFactory.list_creators()

    @override
    @classmethod
    def output_extensions(cls) -> list[str]:
        return og_geosciences.WellOutputFactory.list_creators()

    @override
    @classmethod
    def object_priority(cls, filename: str) -> int:
        return og_geosciences.well_object_priority(filename)

    @override
    def is_saveable(self, filename: str) -> bool:
        return og_geosciences.is_well_saveable(self.well, filename)

    @override
    def save(self, filename: str) -> list[str]:
        return og_geosciences.save_well(self.well, filename)

    @override
    def save_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_viewable_well(self.well, filename_without_extension)  # type: ignore[attr-defined,no-any-return]

    @override
    def save_light_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_light_viewable_well(self.well, filename_without_extension)  # type: ignore[attr-defined,no-any-return]

    @override
    def save_bounding_box_viewable(self, filename_without_extension: str) -> str:
        return viewables.save_bounding_box_viewable_well(self.well, filename_without_extension)  # type: ignore[attr-defined,no-any-return]

    @override
    def component(self, component_id: og.uuid) -> og.Component1D:
        return self.well.well_component(component_id)

    @override
    def inspect(self) -> object:
        return og_inspector_geosciences.inspect_well(self.well)

    @override
    def validate(self) -> og_inspector.ObjectValidity:
        # The geosciences inspector binds no well validity function yet: check the wire part
        return og_inspector.is_wire_valid(self.well)
