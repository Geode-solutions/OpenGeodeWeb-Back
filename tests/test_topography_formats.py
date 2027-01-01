from __future__ import annotations

# Standard library imports
import contextlib
import io
import tempfile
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
    geotiff,
    slope,
)

if TYPE_CHECKING:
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
    "body", [geotiff(slope(4, 4)), geotiff(slope(100, 100))[:5_000], XML_ERROR]
)
def test_reading_a_tiff_leaves_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: bytes
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with contextlib.suppress(topography_formats.NotHeightsError):
        topography_formats.decode_tiff(body, 4, 4)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.filterwarnings("ignore::UserWarning")  # of Pillow, on the damaged tags
def test_a_damaged_tiff_is_never_another_error() -> None:
    body = geotiff(slope(64, 64))
    random = np.random.default_rng(0)
    # The directory and its values: the heights themselves may hold anything
    for place in range(8 + 64 * 64 * 4, len(body), 5):
        damaged = bytearray(body)
        damaged[place] = int(random.integers(256))
        with contextlib.suppress(topography_formats.NotHeightsError):
            assert topography_formats.decode_tiff(bytes(damaged), 64, 64)[0].shape == (64, 64)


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
