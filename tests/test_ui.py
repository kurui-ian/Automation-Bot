"""UI smoke tests for MainWindow."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from typing_assistant.gui import MainWindow


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        return QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_main_window_modes_presets_and_tree(tmp_path: Path) -> None:
    _ensure_qapp()
    win = MainWindow(data_dir=tmp_path / "appdata", check_session=False)

    assert win.windowTitle() == "Human-Like Typing Assistant"
    assert not win.start_button.isEnabled()

    # Presets update speed slider
    win.preset_combo.setCurrentText("Fast")
    assert win.speed_slider.value() == 600

    # Project mode scans folder and populates checkable tree
    proj = tmp_path / "myproj"
    proj.mkdir()
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / "util.js").write_text("export const a = 1;\n", encoding="utf-8")

    win.project_mode_radio.setChecked(True)
    win._load_project_folder(proj)
    win._update_controls_idle()

    assert win.start_button.isEnabled()
    assert len(win._selected_project_files()) == 2

    win._on_file_progress(5, 10)
    assert win.file_progress_bar.value() == 50
    win._on_project_progress(1, 2, "main.py")
    assert win.project_progress_bar.value() == 50

    win.close()


def test_main_window_custom_preset_and_session_resume_state(tmp_path: Path) -> None:
    _ensure_qapp()
    win = MainWindow(data_dir=tmp_path / "appdata", check_session=False)

    # Single-file mode disables project-only controls on startup
    assert not win.project_tree.isEnabled()
    assert not win.target_dir_btn.isEnabled()

    # Manual speed adjustment flips preset to Custom and preserves preset fields cleanly
    win.preset_combo.setCurrentText("Slow")
    t_slow, _, _ = win._collect_configs()
    assert t_slow.thinking_pause_chance == 0.04

    win.speed_slider.setValue(450)
    assert win.preset_combo.currentText() == "Custom"

    # Extensions without leading dot are normalized
    win.extensions_edit.setText("py, js")
    _, _, proj_cfg = win._collect_configs()
    assert proj_cfg.supported_extensions == [".py", ".js"]

    # Mode switching updates labels appropriately
    win.project_mode_radio.setChecked(True)
    assert win.project_tree.isEnabled()
    assert win.source_label.text() == "No folder selected"

    # Simulate resuming a project session in dry-run-safe UI state
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
    target = tmp_path / "target"
    target.mkdir()
    from typing_assistant.session_manager import SessionState

    state = SessionState(
        mode="project",
        source_path=str(proj),
        target_dir=str(target),
        selected_files=["a.py"],
        current_file_index=0,
        current_char_offset=0,
        completed_files=["init.py"],
        active=True,
    )
    # Prevent actual worker thread launch in UI state test
    launched = []
    win._launch_worker = lambda req: launched.append(req)  # type: ignore[method-assign]
    win._resume_from_session(state)

    assert len(launched) == 1
    assert launched[0].initial_completed_files == ["init.py"]
    assert win._scanned_files and win._target_dir == target
    assert win.target_dir_label.text() == target.name

    win.close()
