"""Helpers of the atomic native write tests: file operations refused by the system."""

from __future__ import annotations

# Standard library imports
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

StrPath = str | os.PathLike[str]


def refusing_unlink(_path: Path, *, missing_ok: bool = False) -> None:  # noqa: ARG001
    msg = "temporary file in use"
    raise PermissionError(msg)


def replace_refused_first(
    count: int, refusals: list[StrPath], original_replace: Callable[[StrPath, StrPath], None]
) -> Callable[[StrPath, StrPath], None]:
    """Refuses the first count replaces, recording each refused source, then replaces."""

    def refusing_replace(source: StrPath, destination: StrPath) -> None:
        if len(refusals) < count:
            refusals.append(source)
            msg = "file in use"
            raise PermissionError(msg)
        original_replace(source, destination)

    return refusing_replace


def replace_always_refused(attempts: list[StrPath]) -> Callable[[StrPath, StrPath], None]:
    def refusing_replace(source: StrPath, _destination: StrPath) -> None:
        attempts.append(source)
        msg = "file in use"
        raise PermissionError(msg)

    return refusing_replace
