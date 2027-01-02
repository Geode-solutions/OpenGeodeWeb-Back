from opengeodeweb_back.schema_types import CRS
from pathlib import Path
from opengeodeweb_microservice.schemas import Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class TopographyProvidersBounds(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The area to cover, in the units of the CRS."""

    x_max: float
    """Highest X coordinate."""

    x_min: float
    """Lowest X coordinate."""

    y_max: float
    """Highest Y coordinate."""

    y_min: float
    """Lowest Y coordinate."""


@dataclass
class TopographyProviders(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """List the providers the topography route may contact for an area, to ask the user before.
    Makes no outside request. Given the same area, margin and number of heights, both routes
    agree. Answers 400 when the CRS is unknown or cannot represent the area.
    """
    bounds: TopographyProvidersBounds
    """The area to cover, in the units of the CRS."""

    crs: CRS
    """The CRS of the bounds."""

    max_side: int
    """About the number of heights on the longest side of the area, as it will be given to the
    topography route: the providers depend on it.
    """
    margin: bool | None = None
    """Whether to also cover a margin around the area, as the basemap does. An area without a
    width or a height always gets it.
    """


@dataclass
class TopographyProvider(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Heights, and the provider which receives the area and the IP address of the computer
    running this server when it is contacted.
    """
    country: str
    """Country of the provider, as an ISO 3166-1 alpha-2 code."""

    equivalent_protection: bool
    """Whether personal data is protected there as in the European Union: a country of the EU or
    the EEA, or an adequacy decision covering this provider.
    """
    exportable: bool
    """Whether the licence allows the heights in a saved, shared or exported project and in
    screenshots, with the credit.
    """
    finest_spacing: float
    """Distance on the ground between the closest heights it has, in metres, at the centre of
    the area. None are asked closer to each other.
    """
    host: str
    """Server asked for the heights, which may not belong to the provider."""

    id: str
    """Identifier to give in the sources of the topography route."""

    licence: str
    """Name of the licence of the heights, then the address of its text."""

    name: str
    """Name of the heights."""

    provider: str
    """Who receives the request, to show to the user."""


@dataclass
class TopographyProvidersResponse(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """The providers of the area."""

    providers: list[TopographyProvider]
    """The providers whose licence was checked and allows the heights in the project, in the
    order they are contacted: the first one having the heights, except in small holes, is
    used, else the one having the most. One covering only a part of the area is listed too,
    and only receives that part. Empty when none covers any.
    """


topography_providers_route = Route(
    schema=load_schema(Path(__file__)),
    params=TopographyProviders,
    response=TopographyProvidersResponse,
)

__all__ = ["TopographyProvidersBounds", "CRS", "TopographyProviders", "TopographyProvidersResponse", "topography_providers_route"]
