"""File and project directory scanner."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from typing_assistant.config import (
    DEFAULT_EXCLUDED_FOLDERS,
    DEFAULT_SUPPORTED_EXTENSIONS,
)


@dataclass(frozen=True, slots=True)
class ScannedFile:
    """Represents a source file discovered in a project or selected individually."""

    absolute_path: Path
    relative_path: str
    size_bytes: int


def is_supported_file(
    path: Path,
    supported_extensions: Iterable[str] = DEFAULT_SUPPORTED_EXTENSIONS,
) -> bool:
    """Return True if path has a supported source/text extension."""
    allowed = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in supported_extensions}
    return path.suffix.lower() in allowed


def scan_project(
    root_dir: Path,
    excluded_folders: Iterable[str] = DEFAULT_EXCLUDED_FOLDERS,
    supported_extensions: Iterable[str] = DEFAULT_SUPPORTED_EXTENSIONS,
) -> list[ScannedFile]:
    """Scan root_dir recursively for supported files in a logical deterministic order."""
    if not root_dir.exists() or not root_dir.is_dir():
        raise FileNotFoundError(f"Project folder does not exist: {root_dir}")

    excluded_set = {name.strip() for name in excluded_folders if name.strip()}
    discovered: list[ScannedFile] = []

    for current_root, dir_names, file_names in os.walk(root_dir):
        # Prune excluded directories in-place and sort for logical traversal
        dir_names[:] = sorted(
            d for d in dir_names if d not in excluded_set
        )
        for fname in sorted(file_names):
            full_path = Path(current_root) / fname
            if is_supported_file(full_path, supported_extensions):
                rel = full_path.relative_to(root_dir).as_posix()
                try:
                    size = full_path.stat().st_size
                except OSError:
                    size = 0
                discovered.append(
                    ScannedFile(
                        absolute_path=full_path,
                        relative_path=rel,
                        size_bytes=size,
                    )
                )

    return discovered


def read_source_file(path: Path) -> str:
    """Read a source file as UTF-8 (stripping any optional BOM) without modifying it."""
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not path.is_file():
        raise IsADirectoryError(f"Path is not a file: {path}")
    return path.read_text(encoding="utf-8-sig")
