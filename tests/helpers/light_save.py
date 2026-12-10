"""Blocks the background light viewable saves of a TriangulatedSurface3D until released."""

from __future__ import annotations

# Standard library imports
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

# Local application imports
from opengeodeweb_back.geode_objects.geode_triangulated_surface3d import (
    GeodeTriangulatedSurface3D,
)

if TYPE_CHECKING:
    import pytest

TIMEOUT = 25.0


@dataclass
class LightSave:
    release: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    entered: int = 0
    # How many saves fail before one succeeds
    failures: int = 0


def block_light_saves(monkeypatch: pytest.MonkeyPatch, state: LightSave) -> None:
    original_save = GeodeTriangulatedSurface3D.save_light_viewable

    def blocked_save(self: GeodeTriangulatedSurface3D, filename_without_extension: str) -> str:
        with state.lock:
            state.entered += 1
        if not state.release.wait(TIMEOUT):
            msg = "light viewable save never released"
            raise TimeoutError(msg)
        with state.lock:
            failing = state.failures > 0
            state.failures -= int(failing)
        if failing:
            msg = "simplification exploded"
            raise RuntimeError(msg)
        return original_save(self, filename_without_extension)

    monkeypatch.setattr(GeodeTriangulatedSurface3D, "save_light_viewable", blocked_save)
