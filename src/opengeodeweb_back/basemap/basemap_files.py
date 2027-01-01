"""The files of the basemap: the folder keeping what was downloaded, and whole files only."""

from __future__ import annotations

# Standard library imports
import contextlib
import os
import tempfile
from pathlib import Path


def cache_folder() -> Path:
    default = Path(tempfile.gettempdir()) / "opengeodeweb_basemap_cache"
    return Path(os.environ.get("BASEMAP_CACHE_FOLDER", str(default)))


def write_whole(path: Path, content: bytes) -> None:
    """Writes a file in an existing folder: it is the former one until all its bytes are there."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(content)
        # Atomic: no one ever reads a half-written file
        Path(temporary).replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            Path(temporary).unlink()
        raise


def write_cache(cached: Path, content: bytes) -> None:
    # Best effort: what cannot be cached is still used
    with contextlib.suppress(OSError):
        cached.parent.mkdir(parents=True, exist_ok=True)
        write_whole(cached, content)
