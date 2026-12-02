"""Background processor for single-file and multi-file project typing."""

from __future__ import annotations

import random
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from typing_assistant.config import MouseConfig, ProjectConfig, TypingConfig
from typing_assistant.keyboard_engine import (
    KeyboardController,
    compute_boundary_pause_sec,
    compute_char_delay_sec,
    create_default_keyboard_controller,
    normalize_newlines,
    type_character,
)
from typing_assistant.mouse_engine import (
    MouseController,
    click_left,
    create_default_mouse_controller,
    get_active_window_title,
    is_target_editor_active,
    smooth_move_mouse,
)
from typing_assistant.scanner import ScannedFile, read_source_file
from typing_assistant.session_manager import SessionManager, SessionState


def default_open_in_editor(file_path: Path) -> None:
    """Open a file in VS Code without blocking."""
    code_bin = shutil.which("code")
    if code_bin is None:
        raise FileNotFoundError("VS Code CLI ('code') was not found on PATH.")
    subprocess.Popen(
        [code_bin, str(file_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@dataclass(slots=True)
class RunRequest:
    """Parameters for a single-file or project typing run."""

    mode: str  # "single" or "project"
    source_path: str
    files: list[ScannedFile]
    typing_config: TypingConfig
    mouse_config: MouseConfig
    project_config: ProjectConfig
    target_dir: Path | None = None
    dry_run: bool = False
    start_file_index: int = 0
    start_char_offset: int = 0
    initial_completed_files: list[str] = field(default_factory=list)
    initial_skipped_files: list[str] = field(default_factory=list)


class TypingAssistantWorker(QThread):
    """Background worker executing single-file or project typing workflows."""

    countdown_tick = Signal(int)
    status_changed = Signal(str)
    paused_changed = Signal(bool)
    log_message = Signal(str)
    file_progress = Signal(int, int)  # typed_chars, total_chars
    project_progress = Signal(int, int, str)  # completed_files, total_files, current_rel
    finished_run = Signal(bool, str)  # completed_all, summary
    error_occurred = Signal(str)
    # kind ("file_error" | "overwrite_confirm" | "missing_target" | "focus_error"), title, message
    interaction_requested = Signal(str, str, str)

    def __init__(
        self,
        request: RunRequest,
        session_manager: SessionManager | None = None,
        keyboard_controller: KeyboardController | None = None,
        mouse_controller: MouseController | None = None,
        window_title_provider: Callable[[], str] = get_active_window_title,
        open_in_editor_fn: Callable[[Path], None] = default_open_in_editor,
        rng: random.Random | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._req = request
        self._session_mgr = session_manager
        self._keyboard = keyboard_controller
        self._mouse = mouse_controller
        self._window_title_provider = window_title_provider
        self._open_in_editor = open_in_editor_fn
        self._rng = rng if rng is not None else random.Random()

        self._stop_event = threading.Event()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._skip_file_event = threading.Event()

        self._interaction_event = threading.Event()
        self._interaction_result = "stop"

        self._completed_files: list[str] = list(request.initial_completed_files)
        self._skipped_files: list[str] = list(request.initial_skipped_files)

    def _get_keyboard(self) -> KeyboardController:
        if self._keyboard is None:
            self._keyboard = create_default_keyboard_controller()
            configure = getattr(self._keyboard, "configure", None)
            if configure is not None:
                configure(self._req.typing_config, self._rng)
        return self._keyboard

    def _get_mouse(self) -> MouseController:
        if self._mouse is None:
            self._mouse = create_default_mouse_controller()
        return self._mouse

    def pause(self) -> None:
        self._resume_event.clear()
        self.paused_changed.emit(True)
        self.status_changed.emit("Paused")
        self.log_message.emit("Paused by user.")

    def resume(self) -> None:
        self._resume_event.set()
        self.paused_changed.emit(False)
        self.status_changed.emit("Typing...")
        self.log_message.emit("Resumed.")

    def skip_current_file(self) -> None:
        self._skip_file_event.set()
        self._resume_event.set()
        self.paused_changed.emit(False)
        self.log_message.emit("Skipping current file...")

    def stop(self) -> None:
        self._stop_event.set()
        self._resume_event.set()
        self._interaction_result = "stop"
        self._interaction_event.set()

    def provide_interaction_result(self, result: str) -> None:
        """Called by GUI thread in response to interaction_requested."""
        self._interaction_result = result
        self._interaction_event.set()

    @property
    def is_paused(self) -> bool:
        return not self._resume_event.is_set()

    def _ask_user(self, kind: str, title: str, message: str) -> str:
        self._interaction_event.clear()
        self.interaction_requested.emit(kind, title, message)
        while not self._interaction_event.is_set():
            if self._stop_event.is_set():
                return "stop"
            self._interaction_event.wait(timeout=0.05)
        return self._interaction_result

    def _wait_if_paused_or_stopped(self) -> bool:
        while not self._resume_event.is_set():
            if self._stop_event.is_set():
                return False
            self._resume_event.wait(timeout=0.05)
        return not self._stop_event.is_set()

    def _sleep_interruptible(self, duration_sec: float) -> bool:
        if duration_sec <= 0:
            return self._wait_if_paused_or_stopped()
        remaining = duration_sec
        while remaining > 0:
            if not self._wait_if_paused_or_stopped():
                return False
            step = min(0.05, remaining)
            start = time.monotonic()
            if self._stop_event.wait(timeout=step):
                return False
            remaining -= time.monotonic() - start
        return self._wait_if_paused_or_stopped()

    def _save_session(self, file_index: int, char_offset: int, active: bool = True) -> None:
        if self._session_mgr is None or self._req.dry_run:
            return
        state = SessionState(
            mode=self._req.mode,
            source_path=self._req.source_path,
            target_dir=str(self._req.target_dir) if self._req.target_dir else "",
            selected_files=[f.relative_path for f in self._req.files],
            current_file_index=file_index,
            current_char_offset=char_offset,
            completed_files=list(self._completed_files),
            skipped_files=list(self._skipped_files),
            active=active,
        )
        self._session_mgr.save(state)

    def _run_countdown(self) -> bool:
        if self._req.dry_run:
            return True
        seconds = max(0, self._req.typing_config.countdown_seconds)
        for remaining in range(seconds, 0, -1):
            if not self._wait_if_paused_or_stopped():
                return False
            self.countdown_tick.emit(remaining)
            self.status_changed.emit(
                f"Switch to target editor... starting in {remaining}s"
            )
            if not self._sleep_interruptible(1.0):
                return False
        self.countdown_tick.emit(0)
        return True

    def _run_mouse_pre_typing(self) -> bool:
        if self._req.dry_run or not self._req.mouse_config.enabled:
            return True
        if not self._wait_if_paused_or_stopped():
            return False
        self.status_changed.emit("Moving mouse to target editor...")
        mouse = self._get_mouse()
        ok = smooth_move_mouse(
            mouse,
            self._req.mouse_config.target_x,
            self._req.mouse_config.target_y,
            max(0.0, self._req.mouse_config.move_duration_ms / 1000.0),
            self._stop_event,
        )
        if not ok or not self._wait_if_paused_or_stopped():
            return False
        if self._req.mouse_config.click_before_typing:
            click_left(mouse)
            if not self._sleep_interruptible(0.1):
                return False
        return True

    def _ensure_editor_focused(self) -> bool:
        if self._req.dry_run or not self._req.project_config.verify_editor_focus:
            return True
        expected = self._req.project_config.target_editor_title
        while not is_target_editor_active(expected, self._window_title_provider):
            active_title = self._window_title_provider() or "<unknown>"
            choice = self._ask_user(
                "focus_error",
                "Target Editor Not Active",
                f"Expected window containing '{expected}', but active window is '{active_title}'.\n"
                "Focus the target editor and click Retry, or Skip/Stop.",
            )
            if choice == "retry":
                continue
            if choice == "skip":
                self._skip_file_event.set()
                return True
            return False
        return True

    def _prepare_target_file(self, scanned: ScannedFile) -> str:
        """Prepare target file in target_dir if configured. Returns 'ok', 'skip', or 'stop'."""
        target_dir = self._req.target_dir
        if target_dir is None or self._req.dry_run:
            return "ok"

        resolved_root = target_dir.resolve()
        target_file = (target_dir / scanned.relative_path).resolve()
        if not target_file.is_relative_to(resolved_root):
            choice = self._ask_user(
                "file_error",
                "Invalid Target Path",
                f"Target path escapes target directory:\n{scanned.relative_path}",
            )
            return "skip" if choice == "skip" else "stop"

        if target_file.exists():
            choice = self._ask_user(
                "overwrite_confirm",
                "Confirm Overwrite",
                f"Target file already exists:\n{target_file}\n\nOverwrite it?",
            )
            if choice != "overwrite":
                return "skip" if choice == "skip" else "stop"
            target_file.write_text("", encoding="utf-8")
        else:
            if not self._req.project_config.create_missing_files:
                choice = self._ask_user(
                    "missing_target",
                    "Target File Missing",
                    f"Target file does not exist:\n{target_file}\n\nEnable 'Create missing files' or Skip/Stop.",
                )
                return "skip" if choice == "skip" else "stop"
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text("", encoding="utf-8")

        while True:
            try:
                self._open_in_editor(target_file)
                break
            except OSError as exc:
                choice = self._ask_user(
                    "file_error",
                    "Editor Launch Error",
                    f"Failed to open '{target_file}' in editor:\n{exc}",
                )
                if choice == "retry":
                    continue
                if choice == "skip":
                    return "skip"
                return "stop"

        delay_sec = max(0.0, self._req.project_config.file_switch_delay_ms / 1000.0)
        if not self._sleep_interruptible(delay_sec):
            return "stop"
        return "ok"

    def _read_with_retry(self, path: Path) -> tuple[str | None, str]:
        """Read source file with user retry/skip/stop on error."""
        while True:
            try:
                return normalize_newlines(read_source_file(path)), "ok"
            except (OSError, UnicodeDecodeError) as exc:
                choice = self._ask_user(
                    "file_error",
                    "File Read Error",
                    f"Failed to read '{path}':\n{exc}",
                )
                if choice == "retry":
                    continue
                if choice == "skip":
                    return None, "skip"
                return None, "stop"

    def run(self) -> None:
        """Execute single-file or project typing workflow."""
        try:
            files = self._req.files
            total_files = len(files)
            if total_files == 0:
                self.finished_run.emit(False, "No files selected.")
                return

            if not self._run_countdown():
                self.status_changed.emit("Stopped")
                self.finished_run.emit(False, "Stopped during countdown.")
                return

            if not self._run_mouse_pre_typing():
                self.status_changed.emit("Stopped")
                self.finished_run.emit(False, "Stopped during mouse move.")
                return

            for file_idx in range(self._req.start_file_index, total_files):
                if self._stop_event.is_set():
                    self._save_session(file_idx, 0, active=True)
                    self.status_changed.emit("Stopped")
                    self.finished_run.emit(False, "Stopped by user.")
                    return

                self._skip_file_event.clear()
                scanned = files[file_idx]
                self.project_progress.emit(file_idx, total_files, scanned.relative_path)
                self.log_message.emit(f"Processing [{file_idx + 1}/{total_files}]: {scanned.relative_path}")

                content, read_status = self._read_with_retry(scanned.absolute_path)
                if read_status == "stop":
                    self._save_session(file_idx, 0, active=True)
                    self.status_changed.emit("Stopped")
                    self.finished_run.emit(False, "Stopped on file read error.")
                    return
                if read_status == "skip" or content is None:
                    self._skipped_files.append(scanned.relative_path)
                    self.project_progress.emit(
                        file_idx + 1, total_files, scanned.relative_path
                    )
                    self.log_message.emit(f"Skipped: {scanned.relative_path}")
                    continue

                if self._req.dry_run:
                    total_chars = len(content)
                    self.file_progress.emit(total_chars, total_chars)
                    self.log_message.emit(
                        f"[DRY RUN] Would type {total_chars} chars from {scanned.relative_path}"
                    )
                    self._completed_files.append(scanned.relative_path)
                    self.project_progress.emit(
                        file_idx + 1, total_files, scanned.relative_path
                    )
                    continue

                prep = self._prepare_target_file(scanned)
                if prep == "stop":
                    self._save_session(file_idx, 0, active=True)
                    self.status_changed.emit("Stopped")
                    self.finished_run.emit(False, "Stopped.")
                    return
                if prep == "skip":
                    self._skipped_files.append(scanned.relative_path)
                    self.project_progress.emit(
                        file_idx + 1, total_files, scanned.relative_path
                    )
                    self.log_message.emit(f"Skipped: {scanned.relative_path}")
                    continue

                if not self._ensure_editor_focused():
                    self._save_session(file_idx, 0, active=True)
                    self.status_changed.emit("Stopped")
                    self.finished_run.emit(False, "Target editor not focused.")
                    return

                if self._skip_file_event.is_set():
                    self._skipped_files.append(scanned.relative_path)
                    self.project_progress.emit(
                        file_idx + 1, total_files, scanned.relative_path
                    )
                    self.log_message.emit(f"Skipped: {scanned.relative_path}")
                    continue

                keyboard = self._get_keyboard()
                total_chars = len(content)
                start_offset = (
                    min(max(0, self._req.start_char_offset), total_chars)
                    if file_idx == self._req.start_file_index
                    else 0
                )
                self.file_progress.emit(start_offset, total_chars)
                self.status_changed.emit(f"Typing: {scanned.relative_path}")

                skipped_mid_file = False
                for char_idx in range(start_offset, total_chars):
                    if self._skip_file_event.is_set():
                        self._skipped_files.append(scanned.relative_path)
                        self.project_progress.emit(
                            file_idx + 1, total_files, scanned.relative_path
                        )
                        self.log_message.emit(f"Skipped mid-file: {scanned.relative_path}")
                        skipped_mid_file = True
                        break

                    if not self._wait_if_paused_or_stopped():
                        self._save_session(file_idx, char_idx, active=True)
                        self.status_changed.emit("Stopped")
                        self.finished_run.emit(False, "Stopped by user.")
                        return

                    ch = content[char_idx]
                    type_character(keyboard, ch)
                    typed_count = char_idx + 1
                    self.file_progress.emit(typed_count, total_chars)

                    if typed_count % 25 == 0:
                        self._save_session(file_idx, typed_count, active=True)

                    if typed_count < total_chars:
                        delay = compute_char_delay_sec(
                            self._req.typing_config, self._rng
                        )
                        delay += compute_boundary_pause_sec(
                            ch, self._req.typing_config, self._rng
                        )
                        if not self._sleep_interruptible(delay):
                            self._save_session(file_idx, typed_count, active=True)
                            self.status_changed.emit("Stopped")
                            self.finished_run.emit(False, "Stopped by user.")
                            return
                else:
                    self._completed_files.append(scanned.relative_path)
                    self.project_progress.emit(
                        file_idx + 1, total_files, scanned.relative_path
                    )
                    self.log_message.emit(f"Completed: {scanned.relative_path}")

                if (
                    not skipped_mid_file
                    and self._req.project_config.pause_between_files
                    and file_idx + 1 < total_files
                ):
                    self._save_session(file_idx + 1, 0, active=True)
                    self._resume_event.clear()
                    self.paused_changed.emit(True)
                    self.status_changed.emit(
                        "Paused between files — click Resume for next file"
                    )
                    if not self._wait_if_paused_or_stopped():
                        self.status_changed.emit("Stopped")
                        self.finished_run.emit(False, "Stopped between files.")
                        return
                    self.paused_changed.emit(False)

            if (
                not self._req.dry_run
                and self._req.mouse_config.enabled
                and self._req.mouse_config.move_between_windows
            ):
                smooth_move_mouse(
                    self._get_mouse(),
                    self._req.mouse_config.target_x + 25,
                    self._req.mouse_config.target_y + 15,
                    max(0.0, self._req.mouse_config.move_duration_ms / 1000.0),
                    self._stop_event,
                )

            if self._session_mgr is not None and not self._req.dry_run:
                self._session_mgr.clear()

            summary = (
                f"Done ({len(self._completed_files)} completed, "
                f"{len(self._skipped_files)} skipped)"
            )
            self.status_changed.emit(summary)
            self.finished_run.emit(True, summary)
        except Exception as exc:  # noqa: BLE001 pragma: no cover - defensive guard
            self.error_occurred.emit(str(exc))
            self.status_changed.emit("Error")
            self.finished_run.emit(False, f"Error: {exc}")