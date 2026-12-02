"""Crash-safe JSON session recovery."""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass(slots=True)
class SessionState:
    """Serialisable snapshot of an in-progress run."""

    mode: str
    source_path: str
    target_dir: str = ""
    selected_files: list[str] = field(default_factory=list)
    current_file_index: int = 0
    current_char_offset: int = 0
    completed_files: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    active: bool = True
    saved_at: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, data: dict) -> "SessionState":
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data}
        known.setdefault("mode", "single")
        known.setdefault("source_path", "")
        return cls(**known)


class SessionManager:
    """Reads and writes the session file atomically."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.session_file = Path(path)
        self._lock = threading.RLock()

    def save(self, state: SessionState) -> None:
        state.saved_at = time.time()
        payload = json.dumps(asdict(state), indent=2)
        with self._lock:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            temp = self.session_file.with_suffix(".tmp")
            temp.write_text(payload, encoding="utf-8")
            temp.replace(self.session_file)

    def load(self) -> SessionState | None:
        with self._lock:
            if not self.session_file.exists():
                return None
            try:
                data = json.loads(self.session_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        if not isinstance(data, dict) or not data.get("source_path"):
            return None
        try:
            return SessionState.from_dict(data)
        except TypeError:
            return None

    def clear(self) -> None:
        with self._lock:
            try:
                self.session_file.unlink()
            except FileNotFoundError:
                pass