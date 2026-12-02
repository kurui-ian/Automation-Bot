"""Comprehensive tests for Human-Like Typing Assistant."""

from __future__ import annotations

import os
import random
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pynput.keyboard import Key
from pynput.mouse import Button
from PySide6.QtWidgets import QApplication

from typing_assistant.config import (
    AppSettings,
    MouseConfig,
    ProjectConfig,
    TypingConfig,
)
from typing_assistant.keyboard_engine import (
    compute_boundary_pause_sec,
    compute_char_delay_sec,
    normalize_newlines,
)
from typing_assistant.mouse_engine import is_target_editor_active, smooth_move_mouse
from typing_assistant.processor import (
    RunRequest,
    TypingAssistantWorker,
    default_open_in_editor,
)
from typing_assistant.scanner import ScannedFile, read_source_file, scan_project
from typing_assistant.session_manager import SessionManager, SessionState


class FakeKeyboard:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.lock = threading.Lock()

    def press(self, key: object) -> None:
        with self.lock:
            if key == Key.enter:
                self.events.append("\n")
            elif key == Key.tab:
                self.events.append("\t")

    def release(self, key: object) -> None:
        pass

    def type(self, string: str) -> None:
        with self.lock:
            self.events.append(string)

    @property
    def text(self) -> str:
        with self.lock:
            return "".join(self.events)


class FakeMouse:
    def __init__(self, initial: tuple[int, int] = (0, 0)) -> None:
        self._pos = initial
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[object, int, tuple[int, int]]] = []

    @property
    def position(self) -> tuple[int, int]:
        return self._pos

    @position.setter
    def position(self, value: tuple[int, int]) -> None:
        self._pos = value
        self.moves.append(value)

    def click(self, button: object, count: int = 1) -> None:
        self.clicks.append((button, count, self._pos))


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        return QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_settings_persistence(tmp_path: Path) -> None:
    cfg_path = tmp_path / "settings.json"
    settings = AppSettings(
        typing=TypingConfig(preset="Fast", cpm=600),
        mouse=MouseConfig(enabled=True, target_x=123, target_y=456),
        project=ProjectConfig(excluded_folders=["node_modules", "tmp"]),
    )
    settings.save(cfg_path)
    loaded = AppSettings.load(cfg_path)
    assert loaded.typing.cpm == 600
    assert loaded.mouse.target_x == 123
    assert loaded.project.excluded_folders == ["node_modules", "tmp"]


def test_project_scanner_excludes_and_orders(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config.txt").write_text("x", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "src" / "styles.css").write_text("body {}\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")
    (tmp_path / "image.png").write_bytes(b"\x89PNG")

    files = scan_project(tmp_path)
    rels = [f.relative_path for f in files]
    assert rels == ["README.md", "src/app.py", "src/styles.css"]


def test_single_file_special_chars_and_indentation(tmp_path: Path) -> None:
    _ensure_qapp()
    src = tmp_path / "sample.py"
    code = "def fn(a, b=1):\r\n    return {'k': [a + b, \"ok!\"]}\r\n\t# done\n"
    src.write_bytes(code.encode("utf-8"))

    kb = FakeKeyboard()
    mouse = FakeMouse()
    req = RunRequest(
        mode="single",
        source_path=str(src),
        files=[ScannedFile(src, src.name, src.stat().st_size)],
        typing_config=TypingConfig(cpm=0, human_variation=False, line_pause_min_ms=0, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=True, target_x=200, target_y=300, move_duration_ms=0),
        project_config=ProjectConfig(verify_editor_focus=True, target_editor_title="Code"),
    )
    worker = TypingAssistantWorker(
        req,
        keyboard_controller=kb,
        mouse_controller=mouse,
        window_title_provider=lambda: "main.py - Visual Studio Code",
    )
    worker.run()

    assert kb.text == normalize_newlines(code)
    assert mouse.clicks == [(Button.left, 1, (200, 300))]


def test_multi_file_project_switching_and_dry_run(tmp_path: Path) -> None:
    _ensure_qapp()
    src_dir = tmp_path / "src_proj"
    dst_dir = tmp_path / "dst_proj"
    src_dir.mkdir()
    dst_dir.mkdir()
    (src_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
    (src_dir / "sub").mkdir()
    (src_dir / "sub" / "b.js").write_text("let y = 2;\n", encoding="utf-8")

    files = scan_project(src_dir)
    opened: list[Path] = []
    kb = FakeKeyboard()

    # Dry run emits no keystrokes
    dry_req = RunRequest(
        mode="project",
        source_path=str(src_dir),
        files=files,
        typing_config=TypingConfig(cpm=0, human_variation=False, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(verify_editor_focus=False),
        dry_run=True,
    )
    TypingAssistantWorker(dry_req, keyboard_controller=kb).run()
    assert kb.text == ""

    # Live project run creating missing files and switching
    live_req = RunRequest(
        mode="project",
        source_path=str(src_dir),
        files=files,
        typing_config=TypingConfig(cpm=0, human_variation=False, line_pause_min_ms=0, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(
            verify_editor_focus=False,
            create_missing_files=True,
            file_switch_delay_ms=0,
        ),
        target_dir=dst_dir,
    )
    TypingAssistantWorker(
        live_req,
        keyboard_controller=kb,
        open_in_editor_fn=lambda p: opened.append(p),
    ).run()

    assert (dst_dir / "a.py").exists()
    assert (dst_dir / "sub" / "b.js").exists()
    assert opened == [dst_dir / "a.py", dst_dir / "sub" / "b.js"]
    assert kb.text == "x = 1\nlet y = 2;\n"


def test_missing_file_error_skip_and_overwrite_guard(tmp_path: Path) -> None:
    _ensure_qapp()
    missing = tmp_path / "does_not_exist.py"
    existing = tmp_path / "ok.py"
    existing.write_text("ok = True\n", encoding="utf-8")

    kb = FakeKeyboard()
    req = RunRequest(
        mode="project",
        source_path=str(tmp_path),
        files=[
            ScannedFile(missing, "does_not_exist.py", 0),
            ScannedFile(existing, "ok.py", 10),
        ],
        typing_config=TypingConfig(cpm=0, human_variation=False, line_pause_min_ms=0, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(verify_editor_focus=False),
    )
    worker = TypingAssistantWorker(req, keyboard_controller=kb)
    worker.interaction_requested.connect(
        lambda kind, _t, _m: worker.provide_interaction_result("skip")
    )
    worker.run()
    assert kb.text == "ok = True\n"


def test_pause_resume_emergency_stop_and_session_recovery(tmp_path: Path) -> None:
    app = _ensure_qapp()
    src = tmp_path / "long.txt"
    content = "0123456789ABCDEF"
    src.write_text(content, encoding="utf-8")

    session_mgr = SessionManager(tmp_path / "session.json")
    kb = FakeKeyboard()
    req = RunRequest(
        mode="single",
        source_path=str(src),
        files=[ScannedFile(src, src.name, len(content))],
        typing_config=TypingConfig(cpm=1200, human_variation=False, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(verify_editor_focus=False),
    )
    worker = TypingAssistantWorker(req, session_manager=session_mgr, keyboard_controller=kb)

    t = threading.Thread(target=worker.run, daemon=True)
    t.start()

    deadline = time.monotonic() + 2.0
    while len(kb.text) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)

    worker.pause()
    time.sleep(0.08)
    paused_text = kb.text
    assert 3 <= len(paused_text) < len(content)

    worker.resume()
    time.sleep(0.05)
    worker.stop()
    t.join(timeout=1.5)
    app.processEvents()

    stopped_text = kb.text
    assert len(stopped_text) < len(content)

    # Session saved at exact offset; resume finishes the rest
    saved = session_mgr.load()
    assert saved is not None
    assert saved.current_char_offset == len(stopped_text)

    resumed_kb = FakeKeyboard()
    resume_req = RunRequest(
        mode="single",
        source_path=str(src),
        files=[ScannedFile(src, src.name, len(content))],
        typing_config=TypingConfig(cpm=0, human_variation=False, countdown_seconds=0),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(verify_editor_focus=False),
        start_file_index=saved.current_file_index,
        start_char_offset=saved.current_char_offset,
    )
    TypingAssistantWorker(
        resume_req, session_manager=session_mgr, keyboard_controller=resumed_kb
    ).run()
    assert stopped_text + resumed_kb.text == content
    assert session_mgr.load() is None


def test_editor_focus_and_human_timing_helpers() -> None:
    assert is_target_editor_active("Visual Studio Code", lambda: "app.py - Visual Studio Code")
    assert not is_target_editor_active("Visual Studio Code", lambda: "Google Chrome")

    rng = random.Random(1)
    cfg = TypingConfig(cpm=300, human_variation=True, thinking_pause_chance=1.0)
    assert compute_char_delay_sec(cfg, rng) > 0
    assert compute_boundary_pause_sec("\n", cfg, rng) > 0

    mouse = FakeMouse()
    assert smooth_move_mouse(mouse, 50, 80, 0.03, threading.Event())
    assert mouse.position == (50, 80)


def test_corrupt_settings_and_session_fallback(tmp_path: Path) -> None:
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text('["not", "a", "dict"]', encoding="utf-8")
    loaded = AppSettings.load(cfg_path)
    assert loaded.typing.preset == "Normal"

    cfg_path.write_text(
        '{"typing": {"cpm": "bad"}, "project": {"excluded_folders": "oops"}}',
        encoding="utf-8",
    )
    loaded = AppSettings.load(cfg_path)
    assert loaded.typing.cpm == 320
    assert "node_modules" in loaded.project.excluded_folders

    session_mgr = SessionManager(tmp_path / "session.json")
    session_mgr.session_file.write_text(
        '{"active": true, "current_file_index": -1}', encoding="utf-8"
    )
    assert session_mgr.load() is None

    session_mgr.save(SessionState(mode="single", source_path="a.py", active=True))
    reloaded = session_mgr.load()
    assert reloaded is not None
    assert reloaded.source_path == "a.py"


def test_read_source_file_strips_bom_and_high_cpm_delay(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.py"
    bom_file.write_bytes(b"\xef\xbb\xbfprint('ok')\n")
    assert read_source_file(bom_file) == "print('ok')\n"

    rng = random.Random(42)
    cfg = TypingConfig(cpm=30000, human_variation=True, jitter_ratio=0.35)
    delay = compute_char_delay_sec(cfg, rng)
    assert delay >= 0.005


def test_skip_advances_project_progress_and_editor_launch_error(
    tmp_path: Path, monkeypatch
) -> None:
    _ensure_qapp()
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    dst_dir.mkdir()
    f1 = src_dir / "a.py"
    f1.write_text("a = 1\n", encoding="utf-8")
    f2 = tmp_path / "missing.py"

    monkeypatch.setattr("typing_assistant.processor.shutil.which", lambda _name: None)
    try:
        default_open_in_editor(f1)
        raise AssertionError("Expected FileNotFoundError when 'code' is missing")
    except FileNotFoundError:
        pass

    progress_events: list[tuple[int, int, str]] = []
    kb = FakeKeyboard()

    def failing_open(_p: Path) -> None:
        raise FileNotFoundError("no code")

    req = RunRequest(
        mode="project",
        source_path=str(src_dir),
        files=[
            ScannedFile(f1, "a.py", 6),
            ScannedFile(f2, "missing.py", 0),
        ],
        typing_config=TypingConfig(
            cpm=0, human_variation=False, line_pause_min_ms=0, countdown_seconds=0
        ),
        mouse_config=MouseConfig(enabled=False),
        project_config=ProjectConfig(
            verify_editor_focus=False,
            create_missing_files=True,
            file_switch_delay_ms=0,
        ),
        target_dir=dst_dir,
        initial_completed_files=["prev.py"],
    )
    worker = TypingAssistantWorker(
        req,
        keyboard_controller=kb,
        open_in_editor_fn=failing_open,
    )
    worker.interaction_requested.connect(
        lambda _k, _t, _m: worker.provide_interaction_result("skip")
    )
    worker.project_progress.connect(
        lambda done, total, rel: progress_events.append((done, total, rel))
    )
    worker.run()

    assert kb.text == ""
    assert (2, 2, "missing.py") in progress_events
    assert worker._completed_files == ["prev.py"]
    assert worker._skipped_files == ["a.py", "missing.py"]
