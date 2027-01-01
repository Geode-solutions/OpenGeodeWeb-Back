from __future__ import annotations

# Standard library imports
import contextlib
import functools
import http.client
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, override

# Third party imports
import numpy as np

# Local application imports
from opengeodeweb_back.basemap.basemap_providers import USER_AGENT
from opengeodeweb_back.basemap.basemap_tiles import (
    DOWNLOAD_ERRORS,
    FETCH_DEADLINE_SECONDS,
    FETCH_TIMEOUT_SECONDS,
    SSL_CONTEXT,
)
from opengeodeweb_back.basemap.topography_formats import NotHeightsError
from opengeodeweb_back.basemap.topography_grid import cells_from, stretch_of
from opengeodeweb_back.basemap.topography_providers import NATIONAL_PROVIDERS
from opengeodeweb_back.basemap.topography_services import Connection
from opengeodeweb_back.basemap.topography_store import Found, kept_heights, today

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from http.client import HTTPMessage
    from typing import IO

    from opengeodeweb_back.basemap.topography_formats import Bounds, Heights
    from opengeodeweb_back.basemap.topography_grid import Block, Cells
    from opengeodeweb_back.basemap.topography_services import Answer, Provider

logger = logging.getLogger(__name__)

# Missing cells a complete answer may have inside the area, as a part of them: small holes come
# from buildings, ponds and the joins of map sheets
MAX_MISSING_CELLS = 0.01


# The first and the last byte of an answer, and the size of the file or a star
CONTENT_RANGE = re.compile(r"bytes (\d{1,18})-(\d{1,18})/(\d{1,18}|\*)", re.ASCII)


class TopographyFailedError(Exception):
    """No server answered: the area may have heights."""


class NoTopographyError(Exception):
    """The servers answered, but have no height in the area."""


@dataclass(frozen=True)
class HeightGrid:
    """Heights at the centres of square Web Mercator cells."""

    bounds_3857: Bounds  # x_min, y_min, x_max, y_max
    heights: Heights  # (rows, columns), the north row first, NaN where missing
    source: str
    name: str
    attribution: str
    height_reference: str
    licence: str  # its name, then its address
    spacing: float  # ground metres between points, at the centre latitude
    finest_spacing: float  # the closest ones of the provider there
    # The ones asked that gave no answer, or not in time, even for a part of them
    failed_sources: tuple[str, ...] = ()

    @property
    def missing(self) -> float:
        """The share of the cells without height, from 0 to 1."""
        return float(np.isnan(self.heights).mean())


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect to another host: the area must only reach the intended servers."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        # The scheme too: a request must not go on without encryption
        if urllib.parse.urlsplit(newurl)[:2] != urllib.parse.urlsplit(req.full_url)[:2]:
            return None  # raised as an HTTPError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(*headers: tuple[str, str]) -> urllib.request.OpenerDirector:
    """Like urlopen, with the certificates and the name of the application on every request."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=SSL_CONTEXT), _SameHostRedirects
    )
    opener.addheaders = [("User-Agent", USER_AGENT), *headers]
    return opener


_OPENER = _opener()


def download(url: str) -> bytes:
    with _OPENER.open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        content: bytes = response.read()
    return content


def download_range(url: str, start: int, length: int) -> bytes:
    """Some bytes of a file, fewer at its end.

    Raises NotHeightsError, without reading the answer, when it is not that part of the file, and
    IncompleteRead when the answer is cut short.
    """
    last = start + length - 1
    opener = _opener(("Range", f"bytes={start}-{last}"))
    with opener.open(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
        part = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
        if response.status != HTTPStatus.PARTIAL_CONTENT or part is None:
            raise NotHeightsError
        end = int(part[2])
        # Shorter at the end of the file only
        whole = end == last or (start <= end < last and part[3] == str(end + 1))
        if int(part[1]) != start or not whole:
            raise NotHeightsError
        expected = end - start + 1
        content: bytes = response.read(expected + 1)
    if len(content) > expected:
        raise NotHeightsError
    if len(content) < expected:
        raise http.client.IncompleteRead(content, expected - len(content))
    return content


def cells_for(provider: Provider, bounds_3857: Bounds, max_side: int) -> Cells | None:
    """The cells to ask a provider for an area, None when it cannot answer.

    Not finer than its heights. On the side of its boxes, these cells may be too few inside for a
    surface: the largest ones of which there are enough are then asked, rather than nothing.
    """
    stretch = stretch_of(bounds_3857)
    finest = provider.finest_spacing_at(stretch) * stretch
    possible = cells_from(bounds_3857, max_side, finest)
    return next(filter(provider.can_answer, possible), None)


def _providers_of(bounds_3857: Bounds, max_side: int) -> list[tuple[Provider, Cells]]:
    asked = ((entry, cells_for(entry, bounds_3857, max_side)) for entry in NATIONAL_PROVIDERS)
    return [(provider, cells) for provider, cells in asked if cells is not None]


def possible_providers(bounds_3857: Bounds, max_side: int) -> list[Provider]:
    """The providers fetch_heights may contact for the same area, the preferred first."""
    return [provider for provider, _ in _providers_of(bounds_3857, max_side)]


def _is_complete(heights: Heights) -> bool:
    """Whether few cells are missing, none on the edge where a border or a coast may be."""
    missing = np.isnan(heights)
    edges = (missing[0], missing[-1], missing[:, 0], missing[:, -1])
    return not any(edge.any() for edge in edges) and bool(missing.mean() <= MAX_MISSING_CELLS)


@contextlib.contextmanager
def _failure_of(name: str) -> Iterator[None]:
    """Raises TopographyFailedError, naming who failed, for any failed download."""
    try:
        yield
    except urllib.error.HTTPError as error:
        error.close()
        msg = f"{name} failed (HTTP {error.code})"
        raise TopographyFailedError(msg) from error
    except NotHeightsError as error:
        msg = f"{name} failed (not a height grid)"
        raise TopographyFailedError(msg) from error
    except DOWNLOAD_ERRORS as error:  # TimeoutError included, past the deadline too
        msg = f"{name} failed ({type(error).__name__})"
        raise TopographyFailedError(msg) from error


def _best_answer[Source](
    answers: Iterable[tuple[Source, Callable[[], Found]]], deadline: float
) -> tuple[tuple[Source, Found] | None, list[Source]]:
    """The first complete answer, else the one with the largest part of its heights, never a mix.

    A part and not a number: the providers do not all have the same cells.

    None when all answered without any height. Then the sources that gave no answer, or not a whole
    one: those left at the deadline too, but not those after a complete answer.
    Raises TopographyFailedError when none has any height and one failed.
    """
    failed: list[Source] = []
    failure: TopographyFailedError | None = None
    best: tuple[Source, Found] | None = None
    most = 0.0
    for source, ask in answers:
        if time.monotonic() >= deadline:
            failure = failure or TopographyFailedError("The services are too slow")
            failed.append(source)
            continue
        try:
            answered = ask()
        except TopographyFailedError as error:
            failure = error
            failed.append(source)
            continue
        if _is_complete(answered.heights):
            return (source, answered), failed
        if answered.may_have_more:
            failed.append(source)
        found = float(np.mean(~np.isnan(answered.heights)))
        if found > most:
            best, most = (source, answered), found
    if best is None and failure is not None:
        raise failure
    return best, failed


def _ask(answer: Answer, source: str, cells: Cells, covered: Block) -> Found:
    try:
        with _failure_of(answer.name):
            return kept_heights(source, answer, cells, covered)
    except TopographyFailedError as error:
        logger.warning("%s", error)
        raise


def _provider_heights(provider: Provider, cells: Cells, connection: Connection) -> Found:
    """The heights of a provider, NaN where it has none and outside its boxes.

    Raises TopographyFailedError when it fails, even for one block.
    """
    covered = provider.covered(cells)
    best, failed = _best_answer(
        (
            (answer.name, functools.partial(_ask, answer, provider.source, cells, covered))
            for answer in provider.answers(cells, connection)
        ),
        connection.deadline,
    )
    heights = np.full((cells.whole.rows, cells.whole.columns), np.nan)
    if best is None:
        return Found(heights, today())
    heights[covered.inside(cells.whole)] = best[1].heights
    return Found(heights, best[1].downloaded, may_have_more=bool(failed))


def fetch_heights(bounds_3857: Bounds, max_side: int, sources: Sequence[str]) -> HeightGrid:
    """The ground heights of an area, about max_side cells on its longest side.

    Fewer where the provider has no heights that close to each other: none are made up between them.
    The area needs a width and a height. Only the offered providers named in sources are
    contacted, in that order, for the heights not kept on the computer yet.
    From the first provider having them, except in small holes, else from the one having the
    most, NaN where it has none. Sources are never mixed.
    Raises TopographyFailedError when a provider failed and no other has heights, and
    NoTopographyError when none has any.
    """
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    connection = Connection(download, download_range, deadline)
    asked = [found for found in _providers_of(bounds_3857, max_side) if found[0].source in sources]
    asked.sort(key=lambda found: sources.index(found[0].source))
    best, failed = _best_answer(
        (
            ((provider, cells), functools.partial(_provider_heights, provider, cells, connection))
            for provider, cells in asked
        ),
        deadline,
    )
    if best is None:
        msg = "No height in this area from the chosen sources"
        raise NoTopographyError(msg)
    (provider, cells), found = best
    return HeightGrid(
        bounds_3857=cells.bounds_3857,
        heights=found.heights,
        source=provider.source,
        name=provider.name,
        attribution=provider.attribution.format(downloaded=found.downloaded),
        height_reference=provider.height_reference,
        licence=provider.licence,
        spacing=cells.spacing,
        finest_spacing=provider.finest_spacing_at(cells.stretch),
        failed_sources=tuple(provider.source for provider, _ in failed),
    )
