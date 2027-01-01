"""The files of the basemap: the folder keeping what was downloaded, and whole files only."""

from __future__ import annotations

# Standard library imports
import contextlib
import os
import tempfile
import uuid
from pathlib import Path

# Before what the user forbids to all his files
ANY_FILE = 0o666
OWN_FILE = 0o600


def cache_folder() -> Path:
    default = Path(tempfile.gettempdir()) / "opengeodeweb_basemap_cache"
    return Path(os.environ.get("BASEMAP_CACHE_FOLDER", str(default)))


def write_whole(path: Path, content: bytes, rights: int = ANY_FILE) -> None:
    """Writes a file in an existing folder: it is the former one until all its bytes are there."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, rights)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(content)
        # Atomic: no one ever reads a half-written file
        temporary.replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def write_cache(cached: Path, content: bytes) -> None:
    # Best effort: what cannot be cached is still used
    with contextlib.suppress(OSError):
        cached.parent.mkdir(parents=True, exist_ok=True)
        # Of no other user of the computer: the folder may be shared
        write_whole(cached, content, OWN_FILE)
