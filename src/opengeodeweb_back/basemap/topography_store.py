"""The heights already downloaded, kept on the computer by squares of the grid of the cells.

A cell is unknown, without height as its provider said, or with a height: a square may have the
three. Only the unknown ones are asked.
"""

from __future__ import annotations

# Standard library imports
import hashlib
import threading
import zlib
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import numpy.typing as npt

# Local application imports
from opengeodeweb_back.basemap.basemap_files import cache_folder, write_cache
from opengeodeweb_back.basemap.topography_grid import Block

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from opengeodeweb_back.basemap.topography_formats import Heights
    from opengeodeweb_back.basemap.topography_grid import Cells
    from opengeodeweb_back.basemap.topography_services import Answer

# As kept: the height, NaN where there is none, or UNKNOWN. A float32 is exact to under a
# millimetre at the highest summit
type _Kept = npt.NDArray[np.float32]
KEPT_DTYPE = np.dtype("<f4")
UNKNOWN = np.inf

FOLDER = "topography"
# To change when the same answers would give other heights, or other files
VERSION = 1
SQUARE_SIDE = 128
# The fastest
COMPRESSION = 1
# What reading a missing or a damaged file raises
BROKEN_FILE_ERRORS = (OSError, zlib.error)
# Cells of a strip: a service may refuse a thinner one, or badly place its few pixels
MIN_STRIP = 16

# A square is read, completed and written by one request at a time. Another process may still lose
# some cells of this one: they are only asked again
_WRITING = threading.Lock()


def _squares(block: Block) -> Iterator[Block]:
    """The squares with the cells of a block."""
    side = SQUARE_SIDE
    for row in range(block.top // side, (block.top + block.rows - 1) // side + 1):
        for column in range(block.left // side, (block.left + block.columns - 1) // side + 1):
            yield Block(row * side, column * side, side, side)


def _read(file: Path) -> _Kept:
    """A kept square, all unknown when there is none or when it is broken."""
    try:
        # Its checksum is verified too
        body = zlib.decompress(file.read_bytes())
    except BROKEN_FILE_ERRORS:
        body = b""
    if len(body) != SQUARE_SIDE * SQUARE_SIDE * KEPT_DTYPE.itemsize:
        return np.full((SQUARE_SIDE, SQUARE_SIDE), UNKNOWN, np.float32)
    return np.frombuffer(body, KEPT_DTYPE).astype(np.float32).reshape(SQUARE_SIDE, SQUARE_SIDE)


def _completed(known: _Kept, found: _Kept) -> _Kept:
    return np.where(known == UNKNOWN, found, known)


class _Store:
    """The squares of one origin of heights, at one size of cells."""

    def __init__(self, source: str, origin: str, step: int) -> None:
        # The hash keeps the heights of a changed source apart
        digest = hashlib.sha256(f"{VERSION}\n{origin}".encode()).hexdigest()[:12]
        self._folder = cache_folder() / FOLDER / source / digest / str(step)

    def _file(self, square: Block) -> Path:
        return self._folder / str(square.left // SQUARE_SIDE) / str(square.top // SQUARE_SIDE)

    def read(self, block: Block) -> _Kept:
        known = np.full((block.rows, block.columns), UNKNOWN, np.float32)
        for square in _squares(block):
            part = square.within(block)
            known[part.inside(block)] = _read(self._file(square))[part.inside(square)]
        return known

    def add(self, block: Block, found: _Kept) -> None:
        """Completes the squares: the cells already known do not change."""
        for square in _squares(block):
            part = square.within(block)
            file, cells = self._file(square), part.inside(square)
            with _WRITING:
                known = _read(file)
                known[cells] = _completed(known[cells], found[part.inside(block)])
                write_cache(file, zlib.compress(known.astype(KEPT_DTYPE).tobytes(), COMPRESSION))


def _cuts(missing: npt.NDArray[np.bool_]) -> list[list[Block]]:
    """One rectangle around the missing cells, or two on both sides of a row."""
    rows = np.flatnonzero(missing.any(axis=1))
    first = missing[rows].argmax(axis=1)
    last = missing.shape[1] - missing[rows][:, ::-1].argmax(axis=1)
    # Of the rows from the first one, and of the rows to the last one
    lefts, rights = np.minimum.accumulate(first), np.maximum.accumulate(last)
    lefts_after = np.minimum.accumulate(first[::-1])[::-1]
    rights_after = np.maximum.accumulate(last[::-1])[::-1]

    def rectangle(start: int, end: int, left: int, right: int) -> Block:
        top = int(rows[start])
        return Block(top, int(left), int(rows[end]) + 1 - top, int(right - left))

    end = len(rows) - 1
    single = [rectangle(0, end, lefts[-1], rights[-1])]
    return [single] + [
        [
            rectangle(0, cut - 1, lefts[cut - 1], rights[cut - 1]),
            rectangle(cut, end, lefts_after[cut], rights_after[cut]),
        ]
        for cut in range(1, len(rows))
    ]


def _turned(block: Block) -> Block:
    return Block(block.left, block.top, block.columns, block.rows)


def _strips(missing: npt.NDArray[np.bool_]) -> list[Block]:
    """One or two rectangles with all the missing cells, and as few others as possible."""
    if not missing.any():
        return []
    rows, columns = missing.shape
    choices = [
        *_cuts(missing),
        *([_turned(block) for block in blocks] for blocks in _cuts(missing.T)),
    ]
    limits = Block(0, 0, rows, columns)
    wide = ([block.at_least(MIN_STRIP, limits) for block in blocks] for blocks in choices)
    # The single rectangle is the first one: two are never asked without sparing any cell
    return min(wide, key=lambda blocks: sum(block.rows * block.columns for block in blocks))


def kept_heights(source: str, answer: Answer, cells: Cells, block: Block) -> Heights:
    """The heights of a block of cells, NaN where there is none: only the unknown are asked.

    What is received is kept, unless the answer raises.
    """
    store = _Store(source, answer.origin, cells.step)
    known = store.read(block)
    for strip in _strips(known == UNKNOWN):
        asked = Block(block.top + strip.top, block.left + strip.left, strip.rows, strip.columns)
        found = answer.ask(asked).astype(np.float32)
        store.add(asked, found)
        place = asked.inside(block)
        known[place] = _completed(known[place], found)
    return known.astype(np.float64)
