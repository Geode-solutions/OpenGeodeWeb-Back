from opengeodeweb_back.schema_types import CRS, GeographicArea
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class Area(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Get a CRS suited to a geographic area, and the bounds of the area in this CRS. Answers
    400 when the CRS is unknown, or cannot represent the area.
    """
    area: GeographicArea
    """The geographic area, in WGS 84 degrees."""

    crs: CRS | None = None
    """The CRS to give the bounds in. By default, the WGS 84 UTM zone of the centre of the area."""


@dataclass
class AreaBounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Bounds of the four corners of the area, in the units of the CRS."""

    x_max: float
    """Highest X coordinate."""

    x_min: float
    """Lowest X coordinate."""

    y_max: float
    """Highest Y coordinate."""

    y_min: float
    """Lowest Y coordinate."""


@dataclass
class AreaResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The CRS and the bounds of the area."""

    bounds: AreaBounds
    """Bounds of the four corners of the area, in the units of the CRS."""

    crs: CRS
    """The given CRS, or the WGS 84 UTM zone of the centre of the area."""


area_route = Route(
    schema=load_schema(Path(__file__)),
    params=Area,
    response=AreaResponse,
)

__all__ = ["GeographicArea", "CRS", "Area", "AreaResponse", "area_route"]
