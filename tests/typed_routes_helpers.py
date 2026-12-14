"""Helpers of the typed route tests."""

from __future__ import annotations


def failing_upload_file_path(_filename: str) -> str:
    msg = "unexpected failure"
    raise RuntimeError(msg)
