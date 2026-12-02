"""Configuration models, presets, and local JSON persistence."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


_UNSET = object()


def _coerce_value(default_val: object, val: object) -> object:
    """Return val if its runtime type matches default_val, else _UNSET."""
    if isinstance(default_val, bool):
        return val if isinstance(val, bool) else _UNSET
    if isinstance(default_val, int):
        return val if isinstance(val, int) and not isinstance(val, bool) else _UNSET
    if isinstance(default_val, float):
        return (
            float(val)
            if isinstance(val, (int, float)) and not isinstance(val, bool)
            else _UNSET
        )
    if isinstance(default_val, str):
        return val if isinstance(val, str) else _UNSET
    if (
        isinstance(default_val, list)
        and isinstance(val, list)
        and all(isinstance(item, str) for item in val)
    ):
        return list(val)
    return _UNSET


def load_dataclass(cls: type[T], raw: object) -> T:
    """Instantiate dataclass cls from raw dict, ignoring invalid field types."""
    defaults = cls()
    if not isinstance(raw, dict):
        return defaults
    kwargs: dict[str, Any] = {}
    for name in getattr(cls, "__dataclass_fields__", ()):
        if name not in raw:
            continue
        coerced = _coerce_value(getattr(defaults, name), raw[name])
        if coerced is not _UNSET:
            kwargs[name] = coerced
    return cls(**kwargs)

DEFAULT_SUPPORTED_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".html",
    ".css",
    ".json",
    ".java",
    ".cpp",
    ".c",
    ".cs",
    ".php",
    ".sql",
    ".md",
    ".txt",
)

DEFAULT_EXCLUDED_FOLDERS: tuple[str, ...] = (
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".idea",
)

SPEED_PRESETS: dict[str, dict[str, int | float | bool]] = {
    "Slow": {
        "cpm": 180,
        "human_variation": True,
        "jitter_ratio": 0.35,
        "word_pause_min_ms": 60,
        "word_pause_max_ms": 180,
        "line_pause_min_ms": 200,
        "line_pause_max_ms": 500,
        "thinking_pause_chance": 0.04,
        "thinking_pause_min_ms": 500,
        "thinking_pause_max_ms": 1200,
    },
    "Normal": {
        "cpm": 320,
        "human_variation": True,
        "jitter_ratio": 0.35,
        "word_pause_min_ms": 40,
        "word_pause_max_ms": 120,
        "line_pause_min_ms": 120,
        "line_pause_max_ms": 350,
        "thinking_pause_chance": 0.025,
        "thinking_pause_min_ms": 350,
        "thinking_pause_max_ms": 900,
    },
    "Fast": {
        "cpm": 600,
        "human_variation": True,
        "jitter_ratio": 0.25,
        "word_pause_min_ms": 15,
        "word_pause_max_ms": 60,
        "line_pause_min_ms": 60,
        "line_pause_max_ms": 160,
        "thinking_pause_chance": 0.01,
        "thinking_pause_min_ms": 200,
        "thinking_pause_max_ms": 450,
    },
}


@dataclass(slots=True)
class TypingConfig:
    """Configuration for human-like typing speed and pauses."""

    preset: str = "Normal"
    cpm: int = 320
    human_variation: bool = True
    jitter_ratio: float = 0.35
    word_pause_min_ms: int = 40
    word_pause_max_ms: int = 120
    line_pause_min_ms: int = 120
    line_pause_max_ms: int = 350
    thinking_pause_chance: float = 0.025
    thinking_pause_min_ms: int = 350
    thinking_pause_max_ms: int = 900
    countdown_seconds: int = 5


@dataclass(slots=True)
class MouseConfig:
    """Configuration for optional mouse automation."""

    enabled: bool = False
    target_x: int = 500
    target_y: int = 500
    move_duration_ms: int = 400
    click_before_typing: bool = True
    move_between_windows: bool = False


@dataclass(slots=True)
class ProjectConfig:
    """Configuration for project scanning and workflow."""

    excluded_folders: list[str] = field(
        default_factory=lambda: list(DEFAULT_EXCLUDED_FOLDERS)
    )
    supported_extensions: list[str] = field(
        default_factory=lambda: list(DEFAULT_SUPPORTED_EXTENSIONS)
    )
    pause_between_files: bool = False
    create_missing_files: bool = False
    verify_editor_focus: bool = True
    target_editor_title: str = "Visual Studio Code"
    file_switch_delay_ms: int = 600


@dataclass(slots=True)
class AppSettings:
    """Top-level persistent application settings."""

    typing: TypingConfig = field(default_factory=TypingConfig)
    mouse: MouseConfig = field(default_factory=MouseConfig)
    project: ProjectConfig = field(default_factory=ProjectConfig)

    def save(self, path: Path) -> None:
        """Persist settings to a local JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "typing": asdict(self.typing),
            "mouse": asdict(self.mouse),
            "project": asdict(self.project),
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> AppSettings:
        """Load settings from JSON, falling back to defaults on missing/invalid data."""
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()

        if not isinstance(data, dict):
            return cls()

        return cls(
            typing=load_dataclass(TypingConfig, data.get("typing")),
            mouse=load_dataclass(MouseConfig, data.get("mouse")),
            project=load_dataclass(ProjectConfig, data.get("project")),
        )
