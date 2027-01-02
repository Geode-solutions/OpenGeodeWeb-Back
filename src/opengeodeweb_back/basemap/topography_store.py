"""The heights already downloaded, kept on the computer by squares of the grid of the cells.

A cell is unknown, without height as its provider said, or with a height: a square may have the
three. Only the unknown ones are asked. Each square has the day of its oldest download: it is
forgotten after some time, and the credit of some providers gives it.
"""

from __future__ import annotations

# Standard library imports
import datetime as dt
import hashlib
import struct
import threading
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import numpy.typing as npt

# Local application imports
from opengeodeweb_back.basemap.basemap_files import cache_folder, write_cache
from opengeodeweb_back.basemap.topography_grid import MIN_STRIP, UNKNOWN, Block

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from opengeodeweb_back.basemap.topography_formats import Heights
    from opengeodeweb_back.basemap.topography_grid import Cells
    from opengeodeweb_back.basemap.topography_services import Answer, Mask

# As kept: the height, NaN where there is none, or UNKNOWN. A float32 is exact to under a
# millimetre at the highest summit
type _Kept = npt.NDArray[np.float32]
KEPT_DTYPE = np.dtype("<f4")

FOLDER = "topography"
# To change when the same answers would give other heights, or other files
VERSION = 3
SQUARE_SIDE = 128
# The fastest
COMPRESSION = 1
# What reading a missing or a damaged file raises
BROKEN_FILE_ERRORS = (OSError, zlib.error)
# Before the heights: the day of the oldest download, counted as by date.toordinal
DAY = struct.Struct("<I")
# Days the heights are used: the providers correct them, or publish newer ones
KEPT_DAYS = 180
# The part of its cells a single rectangle must spare to be cut in two, which takes more requests
SPARED_PART = 0.25

# A square is read, completed and written by one request at a time. Another process may still lose
# some cells of this one: they are only asked again
_WRITING = threading.Lock()


def today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


@dataclass(frozen=True)
class Found:
    """The heights of some cells, NaN where there is none, and the day of their oldest download."""

    heights: Heights
    downloaded: dt.date
    # A part of the provider gave no answer: it may have some of the missing heights
    may_have_more: bool = False


def _squares(block: Block) -> Iterator[Block]:
    """The squares with the cells of a block."""
    side = SQUARE_SIDE
    for row in range(block.top // side, (block.top + block.rows - 1) // side + 1):
        for column in range(block.left // side, (block.left + block.columns - 1) // side + 1):
            yield Block(row * side, column * side, side, side)


def _read(file: Path, now: dt.date) -> tuple[_Kept, dt.date]:
    """A kept square and its day, all unknown when there is none, or when it is broken or old."""
    try:
        # Its checksum is verified too
        body = zlib.decompress(file.read_bytes())
    except BROKEN_FILE_ERRORS:
        body = b""
    if len(body) == DAY.size + SQUARE_SIDE * SQUARE_SIDE * KEPT_DTYPE.itemsize:
        (day,) = DAY.unpack_from(body)
        # Not one to come either: the clock of the computer was wrong
        if 0 <= now.toordinal() - day <= KEPT_DAYS:
            kept = np.frombuffer(body, KEPT_DTYPE, offset=DAY.size).astype(np.float32)
            return kept.reshape(SQUARE_SIDE, SQUARE_SIDE), dt.date.fromordinal(day)
    return np.full((SQUARE_SIDE, SQUARE_SIDE), UNKNOWN, np.float32), now


def _completed(known: _Kept, found: _Kept) -> _Kept:
    return np.where(known == UNKNOWN, found, known)


class _Store:
    """The squares of one origin of heights, at one size of cells."""

    def __init__(self, source: str, origin: str, step: int, now: dt.date) -> None:
        self._now = now
        # The hash keeps the heights of a changed source apart
        digest = hashlib.sha256(f"{VERSION}\n{origin}".encode()).hexdigest()[:12]
        self._folder = cache_folder() / FOLDER / source / digest / str(step)

    def _file(self, square: Block) -> Path:
        return self._folder / str(square.left // SQUARE_SIDE) / str(square.top // SQUARE_SIDE)

    def read(self, block: Block) -> tuple[_Kept, dt.date]:
        known = np.full((block.rows, block.columns), UNKNOWN, np.float32)
        oldest = self._now
        for square in _squares(block):
            part = square.within(block)
            kept, day = _read(self._file(square), self._now)
            cells = kept[part.inside(square)]
            known[part.inside(block)] = cells
            if not (cells == UNKNOWN).all():
                oldest = min(oldest, day)
        return known, oldest

    def add(self, block: Block, found: _Kept) -> dt.date:
        """Completes the squares: the cells already known do not change.

        Gives the oldest day of the squares completed: the one their new cells have from now on.
        """
        oldest = self._now
        for square in _squares(block):
            part = square.within(block)
            file, cells, new = self._file(square), part.inside(square), found[part.inside(block)]
            if (new == UNKNOWN).all():
                continue
            with _WRITING:
                known, day = _read(file, self._now)
                oldest = min(oldest, day)
                known[cells] = _completed(known[cells], new)
                body = DAY.pack(day.toordinal()) + known.astype(KEPT_DTYPE).tobytes()
                write_cache(file, zlib.compress(body, COMPRESSION))
        return oldest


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


def _strips(missing: Mask, allowed: Callable[[list[Block]], bool]) -> list[Block]:
    """One rectangle with all the missing cells, or two when they spare many others."""
    if not missing.any():
        return []
    rows, columns = missing.shape
    limits = Block(0, 0, rows, columns)
    single, *choices = (
        [block.at_least(MIN_STRIP, limits) for block in blocks]
        for blocks in (
            *_cuts(missing),
            *([_turned(block) for block in blocks] for blocks in _cuts(missing.T)),
        )
    )

    def asked(blocks: list[Block]) -> int:
        return sum(block.rows * block.columns for block in blocks)

    best = min(choices, key=asked)
    spares = asked(best) <= (1 - SPARED_PART) * asked(single)
    return best if spares and allowed(best) else single


def kept_heights(source: str, answer: Answer, cells: Cells, block: Block) -> Found:
    """The heights of a block of cells: only the ones not known are asked.

    What is received is kept, even when the rest fails.
    """
    store = _Store(source, answer.origin, cells.step, today())
    known, oldest = store.read(block)
    missing = known == UNKNOWN
    if missing.any():
        # The cells left out by our tables stay unknown: they may have heights once corrected
        reached = answer.reached(block)
        missing &= reached

        def allowed(strips: list[Block]) -> bool:
            requests = (
                answer.requests(strip.moved(block.top, block.left), missing[strip.inside(whole)])
                for strip in strips
            )
            return sum(requests) <= answer.most_requests

        whole = Block(0, 0, block.rows, block.columns)
        for strip in _strips(missing, allowed):
            wanted = missing[strip.inside(whole)]
            for part, heights in answer.ask(strip.moved(block.top, block.left), wanted):
                place = part.inside(block)
                found = np.where(reached[place], heights, UNKNOWN).astype(np.float32)
                # The same day as when the same cells are asked again
                oldest = min(oldest, store.add(part, found))
                known[place] = _completed(known[place], found)
    heights = known.astype(np.float64)
    heights[known == UNKNOWN] = np.nan
    return Found(heights, oldest)
