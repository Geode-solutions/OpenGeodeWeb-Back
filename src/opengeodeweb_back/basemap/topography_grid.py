from __future__ import annotations

# Standard library imports
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_providers import TILE_SIZE
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS, HALF_WORLD

if TYPE_CHECKING:
    from opengeodeweb_back.basemap.topography_formats import Bounds, Heights

# Lower than the shore of the Dead Sea (-430 m), or higher than Mount Everest (8849 m): the
# servers write such values where they have no height
LOWEST_GROUND = -500.0
HIGHEST_HEIGHT = 9_000.0
# Cells on each side of a grid, and of the part of it a provider covers
MIN_SIDE = 2
# Part of a cell
ROUNDING = 1e-6
# The cells of step 0 are the pixels of the map of the world in one tile. They are half as large
# every second step, as the pixels of the next zoom
LARGEST_CELL = 2 * HALF_WORLD / TILE_SIZE
STEPS_PER_ZOOM = 2


@dataclass(frozen=True)
class Block:
    """Some neighbouring cells, from the first row and column they take."""

    top: int
    left: int
    rows: int
    columns: int

    def widened(self, border: int) -> Block:
        return Block(
            self.top - border,
            self.left - border,
            self.rows + 2 * border,
            self.columns + 2 * border,
        )

    def within(self, limits: Block) -> Block:
        top, left = max(self.top, limits.top), max(self.left, limits.left)
        bottom = min(self.top + self.rows, limits.top + limits.rows)
        right = min(self.left + self.columns, limits.left + limits.columns)
        return Block(top, left, bottom - top, right - left)

    def at_least(self, side: int, limits: Block) -> Block:
        """Widened to some rows and columns, as far as the limits allow."""
        rows = max(self.rows, min(side, limits.rows))
        columns = max(self.columns, min(side, limits.columns))
        top = min(self.top, limits.top + limits.rows - rows)
        left = min(self.left, limits.left + limits.columns - columns)
        return Block(top, left, rows, columns)

    def trimmed(self, border: int) -> Block:
        """Without its outermost cells, but at least one is left in each direction."""
        down, across = (max(0, min(border, (side - 1) // 2)) for side in (self.rows, self.columns))
        return Block(
            self.top + down, self.left + across, self.rows - 2 * down, self.columns - 2 * across
        )

    def inside(self, outer: Block) -> tuple[slice, slice]:
        """Its rows and columns in an array of the cells of outer."""
        top, left = self.top - outer.top, self.left - outer.left
        return slice(top, top + self.rows), slice(left, left + self.columns)

    @property
    def is_empty(self) -> bool:
        return min(self.rows, self.columns) <= 0


def _size_of(step: int) -> float:
    return float(LARGEST_CELL / 2 ** (step / STEPS_PER_ZOOM))


@dataclass(frozen=True)
class Cells:
    """Some cells of a fixed grid of squares, the same for any area.

    The columns are counted eastward and the rows southward, from the point 0, 0 of Web Mercator.
    """

    step: int
    whole: Block

    @property
    def size(self) -> float:
        """In metres of Web Mercator."""
        return _size_of(self.step)

    @property
    def bounds_3857(self) -> Bounds:
        return self.bounds_of(self.whole)

    @property
    def spacing(self) -> float:
        # Web Mercator stretches the ground by 1 / cos(latitude) = cosh(y / R)
        centre_y = -(self.whole.top + self.whole.rows / 2) * self.size
        return self.size / math.cosh(centre_y / EARTH_RADIUS)

    def bounds_of(self, block: Block) -> Bounds:
        # From 0.0: no -0.0 in the requests
        return (
            block.left * self.size,
            0.0 - (block.top + block.rows) * self.size,
            (block.left + block.columns) * self.size,
            0.0 - block.top * self.size,
        )

    def centres_of(self, block: Block) -> tuple[Heights, Heights]:
        """One x per column and one y per row, the north row first."""
        return (
            (block.left + np.arange(block.columns) + 0.5) * self.size,
            -(block.top + np.arange(block.rows) + 0.5) * self.size,
        )


def _mercator_x(longitude: float) -> float:
    return EARTH_RADIUS * math.radians(longitude)


def _mercator_y(latitude: float) -> float:
    return EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))


def cells_around(bounds_3857: Bounds, max_side: int) -> Cells:
    """The cells of an area, about max_side on its longest side, of the nearest size there is.

    The surface through their centres covers the area, and goes past it by less than a cell.
    """
    x_min, y_min, x_max, y_max = bounds_3857
    wanted = max(x_max - x_min, y_max - y_min) / max_side
    step = round(STEPS_PER_ZOOM * math.log2(LARGEST_CELL / wanted))
    size = _size_of(step)
    left, right = math.floor(x_min / size - 0.5), math.ceil(x_max / size - 0.5)
    top, bottom = math.floor(-y_max / size - 0.5), math.ceil(-y_min / size - 0.5)
    return Cells(step, Block(top, left, bottom - top + 1, right - left + 1))


def boxes(areas: tuple[Bounds, ...], cells: Cells) -> list[Block]:
    """The cells wholly in each box in degrees, the ones outside the area included."""
    found = []
    for west, south, east, north in areas:
        # A cell on the side of the box may be just outside by rounding
        left = math.ceil(_mercator_x(west) / cells.size - ROUNDING)
        right = math.floor(_mercator_x(east) / cells.size + ROUNDING)
        top = math.ceil(-_mercator_y(north) / cells.size - ROUNDING)
        bottom = math.floor(-_mercator_y(south) / cells.size + ROUNDING)
        found.append(Block(top, left, bottom - top, right - left))
    return found


def covered_part(areas: tuple[Bounds, ...], cells: Cells, margin: int = 0) -> Block:
    """The rectangle around the cells in the boxes the area touches, maybe empty.

    With a margin, also around the cells these boxes have that far from the area.
    """
    wanted = cells.whole.widened(margin)
    parts = [
        box.within(wanted) for box in boxes(areas, cells) if not box.within(cells.whole).is_empty
    ]
    if not parts:
        return Block(0, 0, 0, 0)
    top, left = min(part.top for part in parts), min(part.left for part in parts)
    bottom = max(part.top + part.rows for part in parts)
    right = max(part.left + part.columns for part in parts)
    return Block(top, left, bottom - top, right - left)


def without_missing(heights: Heights, missing: tuple[float, ...]) -> Heights:
    values = heights.copy()
    values[
        ~np.isfinite(values)
        | (values < LOWEST_GROUND)
        | (values > HIGHEST_HEIGHT)
        | np.isin(values, missing)
    ] = np.nan
    return values


def bilinear(pixels: Heights, rows: Heights, columns: Heights) -> Heights:
    """Pixels at fractional rows and columns, NaN outside and when any pixel used is."""
    last_row, last_column = pixels.shape[0] - 1, pixels.shape[1] - 1
    inside = (rows >= 0) & (rows <= last_row) & (columns >= 0) & (columns <= last_column)
    rows, columns = np.clip(rows, 0, last_row), np.clip(columns, 0, last_column)
    # On a pixel centre both neighbours are that pixel: the next one is not touched
    top, bottom = np.floor(rows).astype(int), np.ceil(rows).astype(int)
    left, right = np.floor(columns).astype(int), np.ceil(columns).astype(int)
    down, across = rows - top, columns - left
    upper = pixels[top, left] * (1 - across) + pixels[top, right] * across
    lower = pixels[bottom, left] * (1 - across) + pixels[bottom, right] * across
    resampled: Heights = np.where(inside, upper * (1 - down) + lower * down, np.nan)
    return resampled


def sampled(pixels: Heights, bounds: Bounds, xs: Heights, ys: Heights) -> Heights:
    """Pixels between some bounds, at positions in the same CRS, as bilinear."""
    left, bottom, right, top = bounds
    rows, columns = pixels.shape
    return bilinear(
        pixels,
        (top - ys) / (top - bottom) * rows - 0.5,
        (xs - left) / (right - left) * columns - 0.5,
    )
