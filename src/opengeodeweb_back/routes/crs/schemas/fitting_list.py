from opengeodeweb_microservice.schema_types import DataId
from opengeodeweb_microservice.database.data_types import GeodeObjectType
from opengeodeweb_back.schema_types import CRS, GeographicArea
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class FittingList(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """List the CRSs in which the coordinates of every given data fall in the area where the CRS
    is used, smallest area of use first.
    """
    geode_object_type: GeodeObjectType
    """Type of the data, which tells whether the 2D or the 3D CRSs are listed."""

    ids: list[DataId]
    """Ids of the data, all read in the same CRS. Data that cannot be assigned a CRS, like
    grids, are ignored.
    """
    area: GeographicArea | None = None
    """Only list the CRSs placing every data in this geographic area, or near it: up to half its
    width and height away. Ignored when no CRS does. By default, the whole Earth.
    """


@dataclass
class FittingListResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The CRSs fitting the data."""

    crs_list: list[CRS] | None = None
    """The fitting CRSs, smallest area of use first. Absent when none of the data can be
    assigned a CRS.
    """


fitting_list_route = Route(
    schema=load_schema(Path(__file__)),
    params=FittingList,
    response=FittingListResponse,
)

__all__ = ["GeographicArea", "FittingList", "FittingListResponse", "fitting_list_route"]
