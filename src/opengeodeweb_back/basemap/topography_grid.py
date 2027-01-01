from __future__ import annotations

# Standard library imports
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_tiles import EARTH_RADIUS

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

    def inside(self, outer: Block) -> tuple[slice, slice]:
        """Its rows and columns in an array of the cells of outer."""
        top, left = self.top - outer.top, self.left - outer.left
        return slice(top, top + self.rows), slice(left, left + self.columns)

    @property
    def is_empty(self) -> bool:
        return min(self.rows, self.columns) <= 0


@dataclass(frozen=True)
class Cells:
    """The square Web Mercator cells covering an area."""

    bounds_3857: Bounds
    rows: int
    columns: int

    @property
    def size(self) -> float:
        return (self.bounds_3857[2] - self.bounds_3857[0]) / self.columns

    @property
    def spacing(self) -> float:
        # Web Mercator stretches the ground by 1 / cos(latitude) = cosh(y / R)
        centre_y = (self.bounds_3857[1] + self.bounds_3857[3]) / 2
        return self.size / math.cosh(centre_y / EARTH_RADIUS)

    @property
    def whole(self) -> Block:
        return Block(0, 0, self.rows, self.columns)

    def bounds_of(self, block: Block) -> Bounds:
        x_min, _, _, y_max = self.bounds_3857
        left, top = x_min + block.left * self.size, y_max - block.top * self.size
        return (left, top - block.rows * self.size, left + block.columns * self.size, top)

    def centres_of(self, block: Block) -> tuple[Heights, Heights]:
        """One x per column and one y per row, the north row first."""
        x_min, _, _, y_max = self.bounds_3857
        return (
            x_min + (block.left + np.arange(block.columns) + 0.5) * self.size,
            y_max - (block.top + np.arange(block.rows) + 0.5) * self.size,
        )


def _mercator_x(longitude: float) -> float:
    return EARTH_RADIUS * math.radians(longitude)


def _mercator_y(latitude: float) -> float:
    return EARTH_RADIUS * math.asinh(math.tan(math.radians(latitude)))


def square_cells(bounds_3857: Bounds, max_side: int) -> Cells:
    x_min, y_min, x_max, y_max = bounds_3857
    width, height = x_max - x_min, y_max - y_min
    longest = max(width, height)
    columns = max(MIN_SIDE, round(width / longest * max_side))
    rows = max(MIN_SIDE, round(height / longest * max_side))
    # The larger of both: the whole cells never cover less than the area
    size = max(width / columns, height / rows)
    x, y = (x_min + x_max) / 2, (y_min + y_max) / 2
    half_width, half_height = columns * size / 2, rows * size / 2
    return Cells((x - half_width, y - half_height, x + half_width, y + half_height), rows, columns)


def boxes(areas: tuple[Bounds, ...], cells: Cells) -> list[Block]:
    """The cells wholly in each box in degrees, the ones outside the area included."""
    x_min, _, _, y_max = cells.bounds_3857
    found = []
    for west, south, east, north in areas:
        # A cell on the side of the box may be just outside by rounding
        left = math.ceil((_mercator_x(west) - x_min) / cells.size - ROUNDING)
        right = math.floor((_mercator_x(east) - x_min) / cells.size + ROUNDING)
        top = math.ceil((y_max - _mercator_y(north)) / cells.size - ROUNDING)
        bottom = math.floor((y_max - _mercator_y(south)) / cells.size + ROUNDING)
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
