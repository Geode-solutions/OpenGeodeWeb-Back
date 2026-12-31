from pathlib import Path
from opengeodeweb_microservice.schemas import BinaryResponse, Route, load_schema
from dataclasses_json import DataClassJsonMixin
from opengeodeweb_microservice.schemas import print_dataclass
from dataclasses import dataclass


@dataclass
class Tile(DataClassJsonMixin):
    def __post_init__(self) -> None:
        print_dataclass(self)

    """Get one 256 px satellite tile of the Web Mercator tile grid, as a JPEG or PNG image.
    Answers 404 when there is no tile, and 400 when the tile is outside the grid.
    """
    x: int
    """Column of the tile, from 0 at longitude -180 degrees to 2^z - 1, growing eastward."""

    y: int
    """Row of the tile, from 0 at the north edge of the grid to 2^z - 1, growing southward."""

    z: int
    """Zoom level, from 0 (one tile for the whole world) to 17. The grid has 2^z columns and 2^z
    rows.
    """


tile_route = Route(
    schema=load_schema(Path(__file__)),
    params=Tile,
    response=BinaryResponse,
)

__all__ = ["Tile", "tile_route"]
