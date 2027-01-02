from __future__ import annotations

# Standard library imports
import contextlib
import io
import struct
import tempfile
import tracemalloc
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

# Third party imports
import numpy as np
import pytest
from PIL import Image

# Local application imports
from opengeodeweb_back.basemap import (
    topography_formats,
    topography_services,
)
from tests.topography_helpers import (
    XML_ERROR,
    arcgrid,
    declaring,
    geotiff,
    slope,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


# The requests and the decoding are tested whatever the licence of each entry
pytestmark = pytest.mark.usefixtures("every_height_provider_offered")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(geotiff(slope(70, 90)), id="little-endian TIFF"),
        pytest.param(geotiff(slope(70, 90), order=">"), id="big-endian TIFF"),
        pytest.param(geotiff(slope(70, 90), bands=[64]), id="TIFF of float64"),
        pytest.param(arcgrid(slope(70, 90)), id="ArcGrid with cellsize"),
        pytest.param(arcgrid(slope(70, 90), "dx 10.0\ndy 9.5"), id="ArcGrid with dx and dy"),
        pytest.param(slope(70, 90).astype("<f4").tobytes(), id="BIL"),
    ],
)
def test_each_body_format_is_decoded(body: bytes) -> None:
    decode: topography_services.Decoder
    if body.startswith((b"II", b"MM")):
        decode = topography_formats.decode_tiff
    elif body.startswith(b"ncols"):
        decode = topography_formats.decode_arcgrid
    else:
        decode = topography_formats.decode_bil
    assert np.array_equal(decode(body, 70, 90)[0], slope(70, 90))
    # Another size than the one asked
    with pytest.raises(topography_formats.NotHeightsError):
        decode(body, 90, 71)


@pytest.mark.parametrize(
    ("corner", "size"),
    [
        ("xllcorner 100.0\nyllcorner -20.0", "dx 10.0\ndy 9.5"),
        ("xllcenter 105.0\nyllcenter -15.25", "dx 10.0\ndy 9.5"),
        ("XLLCORNER 100.0\nYLLCORNER -20.0", "DX 10.0\nDY 9.5"),
    ],
)
def test_an_arcgrid_says_where_it_is(corner: str, size: str) -> None:
    body = arcgrid(slope(70, 90), size, corner=corner)
    bounds = topography_formats.decode_arcgrid(body, 70, 90)[1]
    assert bounds == pytest.approx((100.0, -20.0, 1_000.0, 645.0))


@pytest.mark.parametrize(
    ("corner", "size"),
    [
        ("xllcorner 100.0", "cellsize 10.0"),
        ("xllcorner 100.0\nyllcorner here", "cellsize 10.0"),
        ("xllcorner 100.0\nyllcorner -20.0", "dx 10.0"),
    ],
)
def test_an_arcgrid_without_its_place_is_refused(corner: str, size: str) -> None:
    with pytest.raises(topography_formats.NotHeightsError):
        topography_formats.decode_arcgrid(arcgrid(slope(70, 90), size, corner=corner), 70, 90)


@pytest.mark.parametrize(
    "body", [geotiff(slope(4, 4)), geotiff(slope(100, 100))[:5_000], XML_ERROR]
)
def test_reading_a_tiff_leaves_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: bytes
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with contextlib.suppress(topography_formats.NotHeightsError):
        topography_formats.decode_tiff(body, 4, 4)
    assert list(tmp_path.iterdir()) == []


def test_a_damaged_tiff_is_never_another_error() -> None:
    body = geotiff(slope(64, 64))
    random = np.random.default_rng(0)
    # The directory and its values: the heights themselves may hold anything
    for place in range(8 + 64 * 64 * 4, len(body), 5):
        damaged = bytearray(body)
        damaged[place] = int(random.integers(256))
        with contextlib.suppress(topography_formats.NotHeightsError):
            assert topography_formats.decode_tiff(bytes(damaged), 64, 64)[0].shape == (64, 64)


@pytest.fixture
def no_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails as soon as the reader of OpenGeode, which allocates what a file declares, is called."""

    def read(file: str) -> None:
        pytest.fail(f"{file} was read")

    monkeypatch.setattr(topography_formats.og, "load_light_regular_grid2D", read)


def twice(body: bytes, tag: int, number: int) -> bytes:
    """A body of geotiff whose last tag is another number for one of the others."""
    (start,) = struct.unpack_from("<I", body, 4)
    (count,) = struct.unpack_from("<H", body, start)
    changed = bytearray(body)
    struct.pack_into("<HHII", changed, start + 2 + 12 * (count - 1), tag, 4, 1, number)
    return bytes(changed)


@pytest.mark.usefixtures("no_reading")
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            declaring(geotiff(slope(64, 64)), {256: 15_000, 257: 15_000}), id="huge image"
        ),
        pytest.param(declaring(geotiff(slope(64, 64)), {257: 65}), id="one row more"),
        pytest.param(declaring(geotiff(slope(64, 64)), {322: 1 << 20, 323: 1 << 20}), id="tiles"),
        # A reader may keep the first one, and another reader the last one
        pytest.param(
            twice(declaring(geotiff(slope(64, 64), nodata="0"), {256: 15_000}), 256, 64),
            id="two widths",
        ),
    ],
)
def test_a_tiff_larger_than_asked_is_not_read(body: bytes) -> None:
    for decode in (topography_formats.decode_tiff, topography_formats.decode_placed_tiff):
        with pytest.raises(topography_formats.NotHeightsError):
            decode(body, 64, 64)


def entry(tag: int, kind: int, count: int, value: int | bytes) -> bytes:
    """A tag of a little-endian directory, with its value or the place of it."""
    packed = value if isinstance(value, bytes) else struct.pack("<I", value)
    return struct.pack("<HHI", tag, kind, count) + packed


def directory_of(body: bytes) -> list[bytes]:
    (start,) = struct.unpack_from("<I", body, 4)
    (count,) = struct.unpack_from("<H", body, start)
    return [body[place : place + 12] for place in range(start + 2, start + 2 + 12 * count, 12)]


def with_directory(body: bytes, entries: list[bytes], following: int = 0) -> bytes:
    """A body with another directory, at its end."""
    directory = struct.pack("<H", len(entries)) + b"".join(entries)
    head = body[:4] + struct.pack("<I", len(body)) + body[8:]
    return head + directory + struct.pack("<I", following)


def hiding(tag: int, number: int, kind: int) -> bytes:
    """A body giving first another number of 8 bytes for one of its tags."""
    body = geotiff(slope(64, 64))
    hidden = entry(tag, kind, 1, len(body))
    return with_directory(body + struct.pack("<Q", number), [hidden, *directory_of(body)])


def giving(tag: int, kind: int, count: int, value: int | bytes) -> bytes:
    """A body giving one of its tags in another way."""
    body = geotiff(slope(64, 64))
    others = [item for item in directory_of(body) if item[:2] != struct.pack("<H", tag)]
    return with_directory(body, sorted([*others, entry(tag, kind, count, value)]))


@pytest.mark.usefixtures("no_reading")
@pytest.mark.parametrize(
    "body",
    [
        # Of integers of 8 bytes: two readers do not know the same types
        *(
            pytest.param(hiding(tag, 15_000, kind), id=f"tag {tag} hidden as type {kind}")
            for tag in (256, 257, 322, 323)
            for kind in (16, 17, 18)
        ),
        pytest.param(giving(256, 99, 1, 64), id="type of nobody"),
        pytest.param(giving(256, 9, 1, 64), id="signed width"),
        pytest.param(giving(257, 11, 1, struct.pack("<f", np.inf)), id="infinite height"),
        pytest.param(giving(257, 11, 1, struct.pack("<f", 64.0)), id="height as a float"),
        pytest.param(giving(256, 4, 0, 64), id="no width"),
        pytest.param(giving(256, 4, 2, 8), id="widths"),
        pytest.param(giving(256, 3, 2, struct.pack("<HH", 64, 15_000)), id="short widths"),
        pytest.param(giving(322, 4, 2, 8), id="tile widths"),
        pytest.param(giving(277, 3, 2, struct.pack("<HH", 1, 9)), id="numbers of bands"),
        pytest.param(b"II+\0" + geotiff(slope(64, 64))[4:], id="BigTIFF"),
        pytest.param(
            with_directory(
                geotiff(slope(64, 64)),
                [
                    *directory_of(geotiff(slope(64, 64))),
                    *(entry(50_000 + tag, 1, 16_000, 8) for tag in range(300)),
                ],
            ),
            id="the same bytes for many tags",
        ),
    ],
)
def test_a_tiff_two_readers_may_understand_differently_is_not_read(body: bytes) -> None:
    for decode in (topography_formats.decode_tiff, topography_formats.decode_placed_tiff):
        with pytest.raises(topography_formats.NotHeightsError):
            decode(body, 64, 64)


def test_a_tiff_is_read_whatever_the_order_of_its_tags() -> None:
    body = geotiff(slope(64, 64))
    body = with_directory(body, directory_of(body)[::-1])
    assert np.array_equal(topography_formats.decode_tiff(body, 64, 64)[0], slope(64, 64))


@pytest.mark.parametrize("kind", [0, 1, 4], ids=["page", "smaller copy", "mask"])
def test_only_the_first_image_of_a_tiff_is_read(kind: int) -> None:
    body = geotiff(slope(64, 64))
    other = [entry(254, 4, 1, kind), *directory_of(declaring(body, {256: 1 << 30, 257: 1 << 30}))]
    # The other directory, then the one of the heights again
    body = with_directory(with_directory(body, other), directory_of(body), following=len(body))
    assert np.array_equal(topography_formats.decode_tiff(body, 64, 64)[0], slope(64, 64))


def tiff_of_many_tags() -> bytes:
    """Each of its tags has nearly the whole file as its value."""
    tags, size = 200, 1 << 20
    entries = b"".join(struct.pack("<HHII", 1_000 + tag, 1, size - 8, 8) for tag in range(tags))
    return (b"II*\0" + struct.pack("<IH", 8, tags) + entries).ljust(size, b"\0")


def tiff_of_many_tiles() -> bytes:
    """Its single tile has millions of sizes."""
    body = bytearray(geotiff(slope(4, 4)) + bytes(1 << 23))
    (start,) = struct.unpack_from("<I", body, 4)
    place = body.index(struct.pack("<HH", 325, 4), start)
    struct.pack_into("<HII", body, place + 2, 3, 1 << 22, len(body) - (1 << 23))
    return bytes(body)


@pytest.mark.parametrize(
    ("decode", "body"),
    [
        pytest.param(topography_formats.decode_tiff, tiff_of_many_tags(), id="tags of a TIFF"),
        pytest.param(topography_formats.decode_tiff, tiff_of_many_tiles(), id="tiles of a TIFF"),
        pytest.param(
            topography_formats.decode_arcgrid, arcgrid(slope(4, 4)) + b"1 " * (1 << 19), id="values"
        ),
        pytest.param(
            topography_formats.decode_arcgrid,
            b"".join(b"a%d\n" % line for line in range(1 << 17)),
            id="lines of a header",
        ),
    ],
)
def test_a_body_takes_little_more_memory_than_its_size(
    decode: Callable[[bytes, int, int], object], body: bytes
) -> None:
    tracemalloc.start()
    try:
        with pytest.raises(topography_formats.NotHeightsError):
            decode(body, 4, 4)
        _, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert most < 4 * len(body)


def test_tiffs_read_at_once_are_not_mixed() -> None:
    grids = [slope(64, 64) + 1_000.0 * index for index in range(16)]
    bodies = [geotiff(grid) for grid in grids]
    with ThreadPoolExecutor(8) as pool:
        read = list(pool.map(lambda body: topography_formats.decode_tiff(body, 64, 64)[0], bodies))
    assert all(np.array_equal(*pair) for pair in zip(read, grids, strict=True))


def test_the_heights_of_a_japanese_pixel() -> None:
    pixels = np.zeros((256, 256, 3), np.uint8)
    # As in the specification of the GSI, with a resolution of a centimetre
    pixels[0, :4] = [(0, 2, 16), (128, 0, 0), (255, 255, 255), (5, 192, 228)]
    file = io.BytesIO()
    Image.fromarray(pixels).save(file, "PNG")
    heights = topography_formats.decode_gsi_png(file.getvalue())
    assert heights[0, [0, 2, 3]] == pytest.approx([5.28, -0.01, 3770.60])
    assert np.isnan(heights[0, 1])
    assert np.count_nonzero(np.isnan(heights)) == 1


def test_a_huge_png_is_not_read() -> None:
    file = io.BytesIO()
    Image.new("RGB", (256, 256)).save(file, "PNG")
    body = bytearray(file.getvalue())
    # After the signature, the length and the name of the first chunk, which is checked
    struct.pack_into(">II", body, 16, 1 << 15, 1 << 15)
    struct.pack_into(">I", body, 29, zlib.crc32(body[12:29]))
    with pytest.raises(topography_formats.NotHeightsError):
        topography_formats.decode_gsi_png(bytes(body))
