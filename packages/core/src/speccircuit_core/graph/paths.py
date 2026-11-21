"""Repository-relative source path validation."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def normalize_source_path(path: str) -> str:
    """Normalize a repository path and reject absolute or traversing input."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("source path must be a non-empty string")
    candidate = path.replace("\\", "/")
    if candidate.startswith("/") or _WINDOWS_DRIVE.match(candidate):
        raise ValueError("absolute source paths are not allowed")
    raw_parts = candidate.split("/")
    if ".." in raw_parts:
        raise ValueError("source path traversal is not allowed")
    normalized = str(PurePosixPath(candidate))
    if normalized in ("", ".") or normalized.startswith("../"):
        raise ValueError("invalid source path")
    return normalized.removeprefix("./")
