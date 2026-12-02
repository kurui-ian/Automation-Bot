"""PySide6 desktop interface for the Human-Like Typing Assistant."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import sys
from pathlib import Path

from pynput import keyboard as pynput_keyboard
from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from typing_assistant import win_raw
from typing_assistant.config import (
    DEFAULT_EXCLUDED_FOLDERS,
    DEFAULT_SUPPORTED_EXTENSIONS,
    SPEED_PRESETS,
    AppSettings,
    MouseConfig,
    ProjectConfig,
    TypingConfig,
)
from typing_assistant.mouse_engine import cursor_pos
from typing_assistant.processor import RunRequest, TypingAssistantWorker
from typing_assistant.scanner import ScannedFile, read_source_file, scan_project
from typing_assistant.session_manager import SessionManager, SessionState

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
WM_HOTKEY = 0x0312
HOTKEY_ID = 0xB001


def default_data_dir() -> Path:
    return Path.home() / ".human_typing_assistant"


class _HotkeyBridge(QObject):
    stop_requested = Signal()


class _HotkeyFilter(QAbstractNativeEventFilter):
    """Delivers WM_HOTKEY without installing a low-level keyboard hook."""

    def __init__(self, callback) -> None:
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, event_type, message):  # noqa: N802 - Qt name
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                msg = wt.MSG.from_address(int(message))
            except (TypeError, ValueError):
                return False, 0
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self._callback()
        return False, 0


class MainWindow(QMainWindow):
    """Compact, professional desktop window for single-file and project typing."""

    def __init__(self, data_dir: Path | None = None, check_session: bool = True) -> None:
        super().__init__()
        self.setWindowTitle("Human-Like Typing Assistant")
        self.setMinimumSize(860, 600)

        self._data_dir = data_dir if data_dir is not None else default_data_dir()
        self._settings_path = self._data_dir / "settings.json"
        self._session_mgr = SessionManager(self._data_dir / "session.json")
        self._settings = AppSettings.load(self._settings_path)

        self._single_file: Path | None = None
        self._project_root: Path | None = None
        self._target_dir: Path | None = None
        self._scanned_files: list[ScannedFile] = []
        self._worker: TypingAssistantWorker | None = None

        self._capture_remaining = 0
        self._capture_timer = QTimer(self)
        self._capture_timer.setInterval(1000)
        self._capture_timer.timeout.connect(self._on_capture_tick)
        self._applying_preset = False

        self._hotkey_bridge = _HotkeyBridge(self)
        self._hotkey_bridge.stop_requested.connect(self._on_emergency_stop)
        self._hotkey_filter: _HotkeyFilter | None = None
        self._hook_hotkeys: pynput_keyboard.GlobalHotKeys | None = None

        self._build_ui()
        self._apply_styles()
        self._load_settings_into_ui()
        self._setup_shortcuts()
        self._on_mode_changed()

        if check_session:
            QTimer.singleShot(250, self._check_pending_session)

    # ------------------------------------------------------------------ UI setup
    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # Header
        header = QHBoxLayout()
        title = QLabel("Human-Like Typing Assistant")
        title.setObjectName("appTitle")
        header.addWidget(title)
        header.addStretch(1)
        hotkey_hint = QLabel("Emergency Stop: Ctrl+Alt+X")
        hotkey_hint.setObjectName("hotkeyHint")
        header.addWidget(hotkey_hint)
        root.addLayout(header)

        # Main splitter: Left (Source & Project Tree) | Right (Tabs)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_right_tabs())
        splitter.setSizes([340, 500])
        root.addWidget(splitter, stretch=1)

        # Progress footer
        root.addWidget(self._build_progress_panel())

    def _build_left_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(8)

        # Mode selector
        mode_group = QGroupBox("Mode")
        mode_row = QHBoxLayout(mode_group)
        self.single_mode_radio = QRadioButton("Single File")
        self.project_mode_radio = QRadioButton("Entire Project")
        self.single_mode_radio.setChecked(True)
        self.single_mode_radio.toggled.connect(self._on_mode_changed)
        mode_row.addWidget(self.single_mode_radio)
        mode_row.addWidget(self.project_mode_radio)
        layout.addWidget(mode_group)

        # Source picker
        src_row = QHBoxLayout()
        self.browse_button = QPushButton("Browse File...")
        self.browse_button.clicked.connect(self._on_browse_source)
        self.source_label = QLabel("No file selected")
        self.source_label.setObjectName("pathLabel")
        src_row.addWidget(self.browse_button)
        src_row.addWidget(self.source_label, stretch=1)
        layout.addLayout(src_row)

        # Project tree
        tree_header = QHBoxLayout()
        tree_header.addWidget(QLabel("Project Files:"))
        tree_header.addStretch(1)
        self.select_all_btn = QPushButton("All")
        self.select_all_btn.clicked.connect(lambda: self._set_all_tree_checked(True))
        self.deselect_all_btn = QPushButton("None")
        self.deselect_all_btn.clicked.connect(lambda: self._set_all_tree_checked(False))
        tree_header.addWidget(self.select_all_btn)
        tree_header.addWidget(self.deselect_all_btn)
        layout.addLayout(tree_header)

        self.project_tree = QTreeWidget()
        self.project_tree.setHeaderHidden(True)
        self.project_tree.itemClicked.connect(self._on_tree_item_clicked)
        layout.addWidget(self.project_tree, stretch=1)

        # Optional target folder for project workflow
        target_group = QGroupBox("Target Workspace (Optional)")
        target_layout = QVBoxLayout(target_group)
        target_row = QHBoxLayout()
        self.target_dir_btn = QPushButton("Target Folder...")
        self.target_dir_btn.clicked.connect(self._on_browse_target_dir)
        self.target_dir_label = QLabel("Active editor tab only")
        self.target_dir_label.setObjectName("pathLabel")
        self.clear_target_btn = QPushButton("Clear")
        self.clear_target_btn.clicked.connect(self._on_clear_target_dir)
        target_row.addWidget(self.target_dir_btn)
        target_row.addWidget(self.target_dir_label, stretch=1)
        target_row.addWidget(self.clear_target_btn)
        target_layout.addLayout(target_row)

        self.create_missing_checkbox = QCheckBox("Create missing files in target folder")
        target_layout.addWidget(self.create_missing_checkbox)
        layout.addWidget(target_group)

        return panel

    def _build_right_tabs(self) -> QTabWidget:
        tabs = QTabWidget()
        tabs.addTab(self._build_run_tab(), "Controls")
        tabs.addTab(self._build_timing_mouse_tab(), "Timing && Mouse")
        tabs.addTab(self._build_preview_log_tab(), "Preview && Log")
        tabs.addTab(self._build_settings_tab(), "Settings")
        return tabs

    def _build_run_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(10)

        speed_group = QGroupBox("Typing Speed")
        speed_layout = QVBoxLayout(speed_group)

        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Preset:"))
        self.preset_combo = QComboBox()
        self.preset_combo.addItems(["Slow", "Normal", "Fast", "Custom"])
        self.preset_combo.currentTextChanged.connect(self._on_preset_changed)
        preset_row.addWidget(self.preset_combo)
        preset_row.addStretch(1)
        preset_row.addWidget(QLabel("Countdown:"))
        self.countdown_spin = QSpinBox()
        self.countdown_spin.setRange(0, 60)
        self.countdown_spin.setSuffix(" s")
        preset_row.addWidget(self.countdown_spin)
        speed_layout.addLayout(preset_row)

        slider_row = QHBoxLayout()
        slider_row.addWidget(QLabel("Speed:"))
        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setRange(60, 1000)
        self.speed_slider.valueChanged.connect(self._on_speed_slider_changed)
        self.speed_label = QLabel()
        slider_row.addWidget(self.speed_slider, stretch=1)
        slider_row.addWidget(self.speed_label)
        speed_layout.addLayout(slider_row)

        opts_row = QHBoxLayout()
        self.variation_checkbox = QCheckBox("Human-like variation")
        self.variation_checkbox.toggled.connect(self._mark_custom_preset)
        self.dry_run_checkbox = QCheckBox("Dry Run (no keyboard/mouse input)")
        opts_row.addWidget(self.variation_checkbox)
        opts_row.addWidget(self.dry_run_checkbox)
        speed_layout.addLayout(opts_row)

        layout.addWidget(speed_group)

        # Action buttons
        ctrl_group = QGroupBox("Execution Controls")
        ctrl_grid = QGridLayout(ctrl_group)
        ctrl_grid.setSpacing(8)

        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("startButton")
        self.start_button.clicked.connect(self._on_start)

        self.pause_resume_button = QPushButton("Pause")
        self.pause_resume_button.clicked.connect(self._on_pause_resume)

        self.skip_file_button = QPushButton("Skip File")
        self.skip_file_button.clicked.connect(self._on_skip_file)

        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self._on_stop)

        self.emergency_stop_button = QPushButton("Emergency Stop (Ctrl+Alt+X)")
        self.emergency_stop_button.setObjectName("stopButton")
        self.emergency_stop_button.clicked.connect(self._on_emergency_stop)

        ctrl_grid.addWidget(self.start_button, 0, 0)
        ctrl_grid.addWidget(self.pause_resume_button, 0, 1)
        ctrl_grid.addWidget(self.skip_file_button, 1, 0)
        ctrl_grid.addWidget(self.stop_button, 1, 1)
        ctrl_grid.addWidget(self.emergency_stop_button, 2, 0, 1, 2)
        layout.addWidget(ctrl_group)

        layout.addStretch(1)
        return tab

    def _build_timing_mouse_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(10)

        timing_group = QGroupBox("Human-Like Timing Ranges")
        grid = QGridLayout(timing_group)
        self.word_min_spin, self.word_max_spin = self._make_pair(40, 120, 2000)
        self.line_min_spin, self.line_max_spin = self._make_pair(120, 350, 5000)
        self.think_min_spin, self.think_max_spin = self._make_pair(350, 900, 5000)
        for spin in (
            self.word_min_spin,
            self.word_max_spin,
            self.line_min_spin,
            self.line_max_spin,
            self.think_min_spin,
            self.think_max_spin,
        ):
            spin.valueChanged.connect(self._mark_custom_preset)

        grid.addWidget(QLabel("Word pause (ms):"), 0, 0)
        grid.addWidget(self.word_min_spin, 0, 1)
        grid.addWidget(QLabel("to"), 0, 2)
        grid.addWidget(self.word_max_spin, 0, 3)

        grid.addWidget(QLabel("Line pause (ms):"), 1, 0)
        grid.addWidget(self.line_min_spin, 1, 1)
        grid.addWidget(QLabel("to"), 1, 2)
        grid.addWidget(self.line_max_spin, 1, 3)

        grid.addWidget(QLabel("Thinking pause (ms):"), 2, 0)
        grid.addWidget(self.think_min_spin, 2, 1)
        grid.addWidget(QLabel("to"), 2, 2)
        grid.addWidget(self.think_max_spin, 2, 3)
        layout.addWidget(timing_group)

        mouse_group = QGroupBox("Mouse & Editor Focus")
        mouse_layout = QVBoxLayout(mouse_group)

        top_row = QHBoxLayout()
        self.mouse_checkbox = QCheckBox("Enable mouse automation")
        self.mouse_checkbox.toggled.connect(self._on_mouse_toggled)
        self.capture_pos_button = QPushButton("Capture Pos (3s)")
        self.capture_pos_button.clicked.connect(self._on_capture_position)
        top_row.addWidget(self.mouse_checkbox)
        top_row.addStretch(1)
        top_row.addWidget(self.capture_pos_button)
        mouse_layout.addLayout(top_row)

        coords_row = QHBoxLayout()
        self.mouse_x_spin = QSpinBox()
        self.mouse_x_spin.setRange(0, 9999)
        self.mouse_y_spin = QSpinBox()
        self.mouse_y_spin.setRange(0, 9999)
        self.mouse_duration_spin = QSpinBox()
        self.mouse_duration_spin.setRange(0, 3000)
        self.mouse_duration_spin.setSuffix(" ms")
        coords_row.addWidget(QLabel("X:"))
        coords_row.addWidget(self.mouse_x_spin)
        coords_row.addWidget(QLabel("Y:"))
        coords_row.addWidget(self.mouse_y_spin)
        coords_row.addWidget(QLabel("Duration:"))
        coords_row.addWidget(self.mouse_duration_spin)
        mouse_layout.addLayout(coords_row)

        self.click_before_checkbox = QCheckBox("Click target editor before typing")
        self.move_between_checkbox = QCheckBox("Move mouse gently between sessions")
        mouse_layout.addWidget(self.click_before_checkbox)
        mouse_layout.addWidget(self.move_between_checkbox)

        focus_row = QHBoxLayout()
        self.verify_focus_checkbox = QCheckBox("Verify active editor:")
        self.target_editor_edit = QLineEdit("Visual Studio Code")
        focus_row.addWidget(self.verify_focus_checkbox)
        focus_row.addWidget(self.target_editor_edit, stretch=1)
        mouse_layout.addLayout(focus_row)

        layout.addWidget(mouse_group)
        layout.addStretch(1)
        return tab

    def _build_preview_log_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(6)

        layout.addWidget(QLabel("File Preview (Read-Only):"))
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setPlaceholderText("Select a file to preview its contents...")
        layout.addWidget(self.preview_edit, stretch=1)

        layout.addWidget(QLabel("Activity Log:"))
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        layout.addWidget(self.log_edit, stretch=1)
        return tab

    def _build_settings_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(10)

        form = QFormLayout()
        self.excluded_folders_edit = QLineEdit()
        self.extensions_edit = QLineEdit()
        self.file_switch_delay_spin = QSpinBox()
        self.file_switch_delay_spin.setRange(0, 5000)
        self.file_switch_delay_spin.setSuffix(" ms")
        self.pause_between_files_checkbox = QCheckBox("Pause between project files")

        form.addRow("Excluded folders:", self.excluded_folders_edit)
        form.addRow("Supported extensions:", self.extensions_edit)
        form.addRow("File switch delay:", self.file_switch_delay_spin)
        form.addRow("", self.pause_between_files_checkbox)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        save_btn = QPushButton("Save Settings")
        save_btn.clicked.connect(self._on_save_settings)
        reset_btn = QPushButton("Reset Defaults")
        reset_btn.clicked.connect(self._on_reset_settings)
        btn_row.addWidget(save_btn)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)
        layout.addStretch(1)
        return tab

    def _build_progress_panel(self) -> QGroupBox:
        box = QGroupBox("Progress")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)

        info_row = QHBoxLayout()
        self.current_project_label = QLabel("Project: -")
        self.current_file_label = QLabel("File: -")
        self.files_count_label = QLabel("Completed: 0 | Remaining: 0")
        info_row.addWidget(self.current_project_label, stretch=1)
        info_row.addWidget(self.current_file_label, stretch=1)
        info_row.addWidget(self.files_count_label)
        layout.addLayout(info_row)

        file_row = QHBoxLayout()
        file_row.addWidget(QLabel("Current File:"))
        self.file_progress_bar = QProgressBar()
        self.file_progress_bar.setValue(0)
        file_row.addWidget(self.file_progress_bar, stretch=1)
        layout.addLayout(file_row)

        proj_row = QHBoxLayout()
        proj_row.addWidget(QLabel("Overall Project:"))
        self.project_progress_bar = QProgressBar()
        self.project_progress_bar.setValue(0)
        proj_row.addWidget(self.project_progress_bar, stretch=1)
        layout.addLayout(proj_row)

        self.status_label = QLabel("Ready")
        layout.addWidget(self.status_label)
        return box

    @staticmethod
    def _make_pair(dmin: int, dmax: int, upper: int) -> tuple[QSpinBox, QSpinBox]:
        smin = QSpinBox()
        smin.setRange(0, upper)
        smin.setValue(dmin)
        smax = QSpinBox()
        smax.setRange(0, upper)
        smax.setValue(dmax)
        return smin, smax

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background-color: #f8fafc;
                color: #111827;
                font-size: 13px;
            }
            QLabel {
                color: #111827;
                background: transparent;
            }
            QLabel#appTitle {
                font-size: 16px;
                font-weight: 600;
                color: #0f172a;
            }
            QLabel#hotkeyHint {
                color: #475569;
                font-size: 12px;
            }
            QLabel#pathLabel {
                color: #1f2937;
                padding: 4px 8px;
                background: #e2e8f0;
                border-radius: 4px;
            }
            QGroupBox {
                font-weight: 600;
                color: #0f172a;
                background-color: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                margin-top: 10px;
                padding: 10px 8px 8px 8px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
                color: #0f172a;
                background-color: #f8fafc;
            }
            QTabWidget::pane {
                border: 1px solid #cbd5e1;
                background-color: #ffffff;
                border-radius: 4px;
            }
            QTabBar::tab {
                background-color: #e2e8f0;
                color: #334155;
                padding: 6px 12px;
                margin-right: 2px;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
            }
            QTabBar::tab:selected {
                background-color: #ffffff;
                color: #0f172a;
                font-weight: 600;
                border: 1px solid #cbd5e1;
                border-bottom: none;
            }
            QPushButton {
                padding: 6px 12px;
                border-radius: 5px;
                border: 1px solid #94a3b8;
                background-color: #ffffff;
                color: #0f172a;
                font-weight: 500;
            }
            QPushButton:hover:enabled {
                background-color: #f1f5f9;
                border-color: #64748b;
            }
            QPushButton:pressed:enabled {
                background-color: #e2e8f0;
            }
            QPushButton:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
                border-color: #e2e8f0;
            }
            QPushButton#startButton:enabled {
                background-color: #2563eb;
                color: #ffffff;
                border: none;
                font-weight: 600;
            }
            QPushButton#startButton:hover:enabled {
                background-color: #1d4ed8;
            }
            QPushButton#stopButton:enabled {
                background-color: #dc2626;
                color: #ffffff;
                border: none;
                font-weight: 600;
            }
            QPushButton#stopButton:hover:enabled {
                background-color: #b91c1c;
            }
            QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QTreeWidget {
                background-color: #ffffff;
                color: #111827;
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                padding: 3px 6px;
            }
            QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
                background-color: #f1f5f9;
                color: #94a3b8;
            }
            QCheckBox, QRadioButton {
                color: #111827;
                background: transparent;
                spacing: 6px;
            }
            QCheckBox:disabled, QRadioButton:disabled {
                color: #94a3b8;
            }
            QProgressBar {
                background-color: #e2e8f0;
                color: #0f172a;
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                text-align: center;
                height: 18px;
                font-weight: 600;
            }
            QProgressBar::chunk {
                background-color: #60a5fa;
                border-radius: 3px;
            }
            """
        )

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Esc"), self).activated.connect(self._on_emergency_stop)
        self._hotkey_filter = None
        self._hook_hotkeys = None
        if user32.RegisterHotKey(
            int(self.winId()), HOTKEY_ID, MOD_CONTROL | MOD_ALT, ord("X")
        ):
            self._hotkey_filter = _HotkeyFilter(self._on_emergency_stop)
            app = QApplication.instance()
            if app is not None:
                app.installNativeEventFilter(self._hotkey_filter)
        else:
            try:
                self._hook_hotkeys = pynput_keyboard.GlobalHotKeys(
                    {"<ctrl>+<alt>+x": self._hotkey_bridge.stop_requested.emit}
                )
                self._hook_hotkeys.start()
            except Exception:  # noqa: BLE001 - pynput global hotkey backend may be unavailable
                self._hook_hotkeys = None

    # ------------------------------------------------------------------ Settings
    def _load_settings_into_ui(self) -> None:
        t = self._settings.typing
        m = self._settings.mouse
        p = self._settings.project

        self._applying_preset = True
        try:
            self.preset_combo.blockSignals(True)
            idx = self.preset_combo.findText(t.preset)
            self.preset_combo.setCurrentIndex(idx if idx >= 0 else 3)
            self.preset_combo.blockSignals(False)

            self.speed_slider.setValue(t.cpm)
            self._on_speed_slider_changed(t.cpm)
            self.variation_checkbox.setChecked(t.human_variation)
            self.countdown_spin.setValue(t.countdown_seconds)
            self.word_min_spin.setValue(t.word_pause_min_ms)
            self.word_max_spin.setValue(t.word_pause_max_ms)
            self.line_min_spin.setValue(t.line_pause_min_ms)
            self.line_max_spin.setValue(t.line_pause_max_ms)
            self.think_min_spin.setValue(t.thinking_pause_min_ms)
            self.think_max_spin.setValue(t.thinking_pause_max_ms)
        finally:
            self._applying_preset = False

        self.mouse_checkbox.setChecked(m.enabled)
        self.mouse_x_spin.setValue(m.target_x)
        self.mouse_y_spin.setValue(m.target_y)
        self.mouse_duration_spin.setValue(m.move_duration_ms)
        self.click_before_checkbox.setChecked(m.click_before_typing)
        self.move_between_checkbox.setChecked(m.move_between_windows)

        self.verify_focus_checkbox.setChecked(p.verify_editor_focus)
        self.target_editor_edit.setText(p.target_editor_title)
        self.create_missing_checkbox.setChecked(p.create_missing_files)
        self.pause_between_files_checkbox.setChecked(p.pause_between_files)
        self.file_switch_delay_spin.setValue(p.file_switch_delay_ms)
        self.excluded_folders_edit.setText(", ".join(p.excluded_folders))
        self.extensions_edit.setText(", ".join(p.supported_extensions))

    def _collect_configs(self) -> tuple[TypingConfig, MouseConfig, ProjectConfig]:
        w_min = self.word_min_spin.value()
        w_max = max(w_min, self.word_max_spin.value())
        l_min = self.line_min_spin.value()
        l_max = max(l_min, self.line_max_spin.value())
        t_min = self.think_min_spin.value()
        t_max = max(t_min, self.think_max_spin.value())

        preset = self.preset_combo.currentText()
        preset_vals = SPEED_PRESETS.get(preset, {})
        jitter_ratio = float(
            preset_vals.get("jitter_ratio", self._settings.typing.jitter_ratio)
        )
        thinking_chance = float(
            preset_vals.get(
                "thinking_pause_chance", self._settings.typing.thinking_pause_chance
            )
        )

        typing_cfg = TypingConfig(
            preset=preset,
            cpm=self.speed_slider.value(),
            human_variation=self.variation_checkbox.isChecked(),
            jitter_ratio=jitter_ratio,
            word_pause_min_ms=w_min,
            word_pause_max_ms=w_max,
            line_pause_min_ms=l_min,
            line_pause_max_ms=l_max,
            thinking_pause_chance=thinking_chance,
            thinking_pause_min_ms=t_min,
            thinking_pause_max_ms=t_max,
            countdown_seconds=self.countdown_spin.value(),
        )
        mouse_cfg = MouseConfig(
            enabled=self.mouse_checkbox.isChecked(),
            target_x=self.mouse_x_spin.value(),
            target_y=self.mouse_y_spin.value(),
            move_duration_ms=self.mouse_duration_spin.value(),
            click_before_typing=self.click_before_checkbox.isChecked(),
            move_between_windows=self.move_between_checkbox.isChecked(),
        )
        excluded = [
            x.strip() for x in self.excluded_folders_edit.text().split(",") if x.strip()
        ]
        exts = [
            x.strip() if x.strip().startswith(".") else f".{x.strip()}"
            for x in self.extensions_edit.text().split(",")
            if x.strip()
        ]
        project_cfg = ProjectConfig(
            excluded_folders=excluded or list(DEFAULT_EXCLUDED_FOLDERS),
            supported_extensions=exts or list(DEFAULT_SUPPORTED_EXTENSIONS),
            pause_between_files=self.pause_between_files_checkbox.isChecked(),
            create_missing_files=self.create_missing_checkbox.isChecked(),
            verify_editor_focus=self.verify_focus_checkbox.isChecked(),
            target_editor_title=self.target_editor_edit.text().strip(),
            file_switch_delay_ms=self.file_switch_delay_spin.value(),
        )
        return typing_cfg, mouse_cfg, project_cfg

    def _on_save_settings(self) -> None:
        t, m, p = self._collect_configs()
        self._settings = AppSettings(typing=t, mouse=m, project=p)
        self._settings.save(self._settings_path)
        self._append_log("Settings saved.")

    def _on_reset_settings(self) -> None:
        self._settings = AppSettings()
        self._load_settings_into_ui()
        self._append_log("Settings reset to defaults.")

    # ------------------------------------------------------------------ UI handlers
    def _on_mode_changed(self) -> None:
        is_project = self.project_mode_radio.isChecked()
        self.browse_button.setText("Browse Project..." if is_project else "Browse File...")
        self.project_tree.setEnabled(is_project)
        self.select_all_btn.setEnabled(is_project)
        self.deselect_all_btn.setEnabled(is_project)
        self.target_dir_btn.setEnabled(is_project)
        self.clear_target_btn.setEnabled(is_project)
        self.create_missing_checkbox.setEnabled(is_project)

        if is_project:
            if self._project_root is not None:
                self.source_label.setText(self._project_root.name)
                self.source_label.setToolTip(str(self._project_root))
            else:
                self.source_label.setText("No folder selected")
                self.source_label.setToolTip("")
        else:
            if self._single_file is not None:
                self.source_label.setText(self._single_file.name)
                self.source_label.setToolTip(str(self._single_file))
            else:
                self.source_label.setText("No file selected")
                self.source_label.setToolTip("")

        self._update_controls_idle()

    def _mark_custom_preset(self) -> None:
        if self._applying_preset:
            return
        if self.preset_combo.currentText() != "Custom":
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentText("Custom")
            self.preset_combo.blockSignals(False)

    def _on_preset_changed(self, preset: str) -> None:
        if preset not in SPEED_PRESETS:
            return
        values = SPEED_PRESETS[preset]
        self._applying_preset = True
        try:
            self.speed_slider.setValue(int(values["cpm"]))
            self.variation_checkbox.setChecked(bool(values["human_variation"]))
            self.word_min_spin.setValue(int(values["word_pause_min_ms"]))
            self.word_max_spin.setValue(int(values["word_pause_max_ms"]))
            self.line_min_spin.setValue(int(values["line_pause_min_ms"]))
            self.line_max_spin.setValue(int(values["line_pause_max_ms"]))
            self.think_min_spin.setValue(int(values["thinking_pause_min_ms"]))
            self.think_max_spin.setValue(int(values["thinking_pause_max_ms"]))
        finally:
            self._applying_preset = False

    def _on_speed_slider_changed(self, cpm: int) -> None:
        self.speed_label.setText(f"{cpm} CPM ({cpm / 60.0:.1f}/s)")
        self._mark_custom_preset()

    def _on_mouse_toggled(self, enabled: bool) -> None:
        idle = self._worker is None or not self._worker.isRunning()
        for w in (
            self.capture_pos_button,
            self.mouse_x_spin,
            self.mouse_y_spin,
            self.mouse_duration_spin,
            self.click_before_checkbox,
            self.move_between_checkbox,
        ):
            w.setEnabled(enabled and idle)

    def _on_capture_position(self) -> None:
        if self._capture_timer.isActive():
            return
        self._capture_remaining = 3
        self.capture_pos_button.setText("Hover (3s)...")
        self.capture_pos_button.setEnabled(False)
        self._capture_timer.start()

    def _on_capture_tick(self) -> None:
        self._capture_remaining -= 1
        if self._capture_remaining > 0:
            self.capture_pos_button.setText(f"Hover ({self._capture_remaining}s)...")
            return
        self._capture_timer.stop()
        idle = self._worker is None or not self._worker.isRunning()
        self.capture_pos_button.setText("Capture Pos (3s)")
        self.capture_pos_button.setEnabled(self.mouse_checkbox.isChecked() and idle)
        try:
            pos = cursor_pos()
        except Exception as exc:  # noqa: BLE001 - platform mouse backend guard
            self._append_log(f"Failed to capture mouse position: {exc}")
            return
        self.mouse_x_spin.setValue(int(pos[0]))
        self.mouse_y_spin.setValue(int(pos[1]))
        self._append_log(f"Captured mouse position: ({int(pos[0])}, {int(pos[1])})")

    def _on_browse_source(self) -> None:
        if self.single_mode_radio.isChecked():
            exts = " ".join(f"*{e}" for e in self._collect_configs()[2].supported_extensions)
            path_str, _ = QFileDialog.getOpenFileName(
                self, "Select Source File", "", f"Source Files ({exts});;All Files (*)"
            )
            if not path_str:
                return
            self._single_file = Path(path_str)
            self.source_label.setText(self._single_file.name)
            self.source_label.setToolTip(str(self._single_file))
            self.current_project_label.setText("Project: Single File")
            self.current_file_label.setText(f"File: {self._single_file.name}")
            self._load_preview(self._single_file)
        else:
            folder_str = QFileDialog.getExistingDirectory(self, "Select Project Folder")
            if not folder_str:
                return
            self._load_project_folder(Path(folder_str))
        self._update_controls_idle()

    def _load_project_folder(self, root_dir: Path) -> None:
        _, _, proj_cfg = self._collect_configs()
        try:
            files = scan_project(
                root_dir,
                excluded_folders=proj_cfg.excluded_folders,
                supported_extensions=proj_cfg.supported_extensions,
            )
        except OSError as exc:
            QMessageBox.critical(self, "Scan Error", str(exc))
            return

        self._project_root = root_dir
        self._scanned_files = files
        self.source_label.setText(root_dir.name)
        self.source_label.setToolTip(str(root_dir))
        self.current_project_label.setText(f"Project: {root_dir.name}")
        self._populate_project_tree(files)
        self._append_log(f"Scanned '{root_dir.name}': {len(files)} supported file(s).")

    def _populate_project_tree(self, files: list[ScannedFile]) -> None:
        self.project_tree.clear()
        folder_nodes: dict[str, QTreeWidgetItem] = {}

        for scanned in files:
            parts = scanned.relative_path.split("/")
            parent_item: QTreeWidgetItem | None = None
            acc = ""
            for folder in parts[:-1]:
                acc = f"{acc}/{folder}" if acc else folder
                if acc not in folder_nodes:
                    node = QTreeWidgetItem([folder])
                    node.setFlags(
                        node.flags()
                        | Qt.ItemFlag.ItemIsAutoTristate
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    node.setCheckState(0, Qt.CheckState.Checked)
                    if parent_item is None:
                        self.project_tree.addTopLevelItem(node)
                    else:
                        parent_item.addChild(node)
                    folder_nodes[acc] = node
                parent_item = folder_nodes[acc]

            file_item = QTreeWidgetItem([parts[-1]])
            file_item.setFlags(file_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            file_item.setCheckState(0, Qt.CheckState.Checked)
            file_item.setData(0, Qt.ItemDataRole.UserRole, scanned)
            if parent_item is None:
                self.project_tree.addTopLevelItem(file_item)
            else:
                parent_item.addChild(file_item)

        self.project_tree.expandAll()

    def _set_all_tree_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked

        def walk(item: QTreeWidgetItem) -> None:
            if item.data(0, Qt.ItemDataRole.UserRole) is not None:
                item.setCheckState(0, state)
            for i in range(item.childCount()):
                child = item.child(i)
                if child is not None:
                    walk(child)

        for i in range(self.project_tree.topLevelItemCount()):
            top_item = self.project_tree.topLevelItem(i)
            if top_item is not None:
                walk(top_item)

    def _selected_project_files(self) -> list[ScannedFile]:
        selected: list[ScannedFile] = []

        def walk(item: QTreeWidgetItem) -> None:
            scanned = item.data(0, Qt.ItemDataRole.UserRole)
            if (
                isinstance(scanned, ScannedFile)
                and item.checkState(0) == Qt.CheckState.Checked
            ):
                selected.append(scanned)
            for i in range(item.childCount()):
                child = item.child(i)
                if child is not None:
                    walk(child)

        for i in range(self.project_tree.topLevelItemCount()):
            top_item = self.project_tree.topLevelItem(i)
            if top_item is not None:
                walk(top_item)
        return selected

    def _on_tree_item_clicked(self, item: QTreeWidgetItem) -> None:
        scanned = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(scanned, ScannedFile):
            self._load_preview(scanned.absolute_path)

    def _load_preview(self, path: Path) -> None:
        try:
            text = read_source_file(path)
            self.preview_edit.setPlainText(text)
        except (OSError, UnicodeDecodeError) as exc:
            self.preview_edit.setPlainText(f"[Unable to preview file: {exc}]")

    def _on_browse_target_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Target Workspace Folder")
        if folder:
            self._target_dir = Path(folder)
            self.target_dir_label.setText(self._target_dir.name)
            self.target_dir_label.setToolTip(str(self._target_dir))

    def _on_clear_target_dir(self) -> None:
        self._target_dir = None
        self.target_dir_label.setText("Active editor tab only")
        self.target_dir_label.setToolTip("")

    # ------------------------------------------------------------------ Execution
    def _on_start(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return

        if self.single_mode_radio.isChecked():
            if self._single_file is None:
                QMessageBox.warning(self, "No File", "Please select a source file.")
                return
            files = [
                ScannedFile(
                    absolute_path=self._single_file,
                    relative_path=self._single_file.name,
                    size_bytes=self._single_file.stat().st_size if self._single_file.exists() else 0,
                )
            ]
            mode = "single"
            source_path = str(self._single_file)
        else:
            files = self._selected_project_files()
            if not files:
                QMessageBox.warning(self, "No Files Selected", "Select at least one file in the project tree.")
                return
            mode = "project"
            source_path = str(self._project_root or "")

        typing_cfg, mouse_cfg, project_cfg = self._collect_configs()
        req = RunRequest(
            mode=mode,
            source_path=source_path,
            files=files,
            typing_config=typing_cfg,
            mouse_config=mouse_cfg,
            project_config=project_cfg,
            target_dir=self._target_dir if mode == "project" else None,
            dry_run=self.dry_run_checkbox.isChecked(),
        )
        self._launch_worker(req)

    def _launch_worker(self, req: RunRequest) -> None:
        self.file_progress_bar.setValue(0)
        self.project_progress_bar.setValue(0)
        self._update_controls_running()

        worker = TypingAssistantWorker(
            req,
            session_manager=self._session_mgr,
            parent=self,
        )
        worker.status_changed.connect(self.status_label.setText)
        worker.paused_changed.connect(
            lambda paused: self.pause_resume_button.setText(
                "Resume" if paused else "Pause"
            )
        )
        worker.log_message.connect(self._append_log)
        worker.file_progress.connect(self._on_file_progress)
        worker.project_progress.connect(self._on_project_progress)
        worker.interaction_requested.connect(self._on_interaction_requested)
        worker.finished_run.connect(self._on_finished)
        worker.finished.connect(worker.deleteLater)
        worker.error_occurred.connect(
            lambda msg: QMessageBox.critical(self, "Error", msg)
        )
        self._worker = worker
        worker.start()

    def _on_pause_resume(self) -> None:
        if self._worker is None or not self._worker.isRunning():
            return
        if self._worker.is_paused:
            self._worker.resume()
        else:
            self._worker.pause()

    def _on_skip_file(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.skip_current_file()

    def _on_stop(self) -> None:
        if self._worker is None or not self._worker.isRunning():
            return
        self._worker.stop()
        self.status_label.setText("Stopping...")

    def _on_emergency_stop(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._append_log("EMERGENCY STOP triggered.")
            self._on_stop()

    def _on_file_progress(self, current: int, total: int) -> None:
        if total <= 0:
            self.file_progress_bar.setValue(0)
            return
        pct = int((current / total) * 100)
        self.file_progress_bar.setValue(pct)
        self.file_progress_bar.setFormat(f"{pct}% ({current}/{total} chars)")

    def _on_project_progress(self, completed: int, total: int, current_rel: str) -> None:
        self.current_file_label.setText(f"File: {current_rel}")
        remaining = max(0, total - completed)
        self.files_count_label.setText(f"Completed: {completed} | Remaining: {remaining}")
        pct = int((completed / total) * 100) if total > 0 else 0
        self.project_progress_bar.setValue(pct)
        self.project_progress_bar.setFormat(f"{pct}% ({completed}/{total} files)")

    def _on_interaction_requested(self, kind: str, title: str, message: str) -> None:
        worker = self._worker
        if worker is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(message)
        worker.finished_run.connect(box.reject)
        if kind == "overwrite_confirm":
            overwrite_btn = box.addButton("Overwrite", QMessageBox.ButtonRole.AcceptRole)
            skip_btn = box.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
            box.addButton("Stop", QMessageBox.ButtonRole.DestructiveRole)
            box.exec()
            if self._worker is not worker:
                return
            clicked = box.clickedButton()
            if clicked == overwrite_btn:
                worker.provide_interaction_result("overwrite")
            elif clicked == skip_btn:
                worker.provide_interaction_result("skip")
            else:
                worker.provide_interaction_result("stop")
        else:
            retry_btn = box.addButton("Retry", QMessageBox.ButtonRole.AcceptRole)
            skip_btn = box.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
            box.addButton("Stop", QMessageBox.ButtonRole.DestructiveRole)
            box.exec()
            if self._worker is not worker:
                return
            clicked = box.clickedButton()
            if clicked == retry_btn:
                worker.provide_interaction_result("retry")
            elif clicked == skip_btn:
                worker.provide_interaction_result("skip")
            else:
                worker.provide_interaction_result("stop")

    def _on_finished(self, completed: bool, summary: str) -> None:
        self._append_log(summary)
        if self._worker is not None:
            self._worker.wait(1000)
            self._worker = None
        self._update_controls_idle()

    def _check_pending_session(self) -> None:
        state = self._session_mgr.load()
        if state is None:
            return
        reply = QMessageBox.question(
            self,
            "Resume Previous Session?",
            f"An interrupted {state.mode} session was found:\n"
            f"Source: {state.source_path}\n"
            f"File #{state.current_file_index + 1}, char offset {state.current_char_offset}.\n\n"
            "Would you like to resume it?",
        )
        if reply != QMessageBox.StandardButton.Yes:
            self._session_mgr.clear()
            return
        self._resume_from_session(state)

    def _resume_from_session(self, state: SessionState) -> None:
        typing_cfg, mouse_cfg, project_cfg = self._collect_configs()
        if state.mode == "single":
            p = Path(state.source_path)
            self.single_mode_radio.setChecked(True)
            self._single_file = p
            self.source_label.setText(p.name)
            self.source_label.setToolTip(str(p))
            self.current_project_label.setText("Project: Single File")
            self.current_file_label.setText(f"File: {p.name}")
            self._load_preview(p)
            files = [ScannedFile(p, p.name, p.stat().st_size if p.exists() else 0)]
        else:
            root = Path(state.source_path)
            self.project_mode_radio.setChecked(True)
            self._project_root = root
            self.source_label.setText(root.name)
            self.source_label.setToolTip(str(root))
            self.current_project_label.setText(f"Project: {root.name}")
            files = [
                ScannedFile(root / rel, rel, 0) for rel in state.selected_files
            ]
            self._scanned_files = files
            self._populate_project_tree(files)
            if state.target_dir:
                self._target_dir = Path(state.target_dir)
                self.target_dir_label.setText(self._target_dir.name)
                self.target_dir_label.setToolTip(str(self._target_dir))

        if not files or state.current_file_index >= len(files):
            self._append_log("Saved session has no valid remaining files; clearing session.")
            self._session_mgr.clear()
            self._update_controls_idle()
            return

        req = RunRequest(
            mode=state.mode,
            source_path=state.source_path,
            files=files,
            typing_config=typing_cfg,
            mouse_config=mouse_cfg,
            project_config=project_cfg,
            target_dir=Path(state.target_dir) if state.target_dir else None,
            start_file_index=state.current_file_index,
            start_char_offset=state.current_char_offset,
            initial_completed_files=list(state.completed_files),
            initial_skipped_files=list(state.skipped_files),
        )
        self._launch_worker(req)

    def _append_log(self, msg: str) -> None:
        self.log_edit.appendPlainText(msg)

    def _update_controls_idle(self) -> None:
        is_project = self.project_mode_radio.isChecked()
        can_start = (
            bool(self._scanned_files) if is_project else self._single_file is not None
        )
        self.browse_button.setEnabled(True)
        self.single_mode_radio.setEnabled(True)
        self.project_mode_radio.setEnabled(True)
        self.start_button.setEnabled(can_start)
        self.pause_resume_button.setEnabled(False)
        self.pause_resume_button.setText("Pause")
        self.skip_file_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.emergency_stop_button.setEnabled(False)
        self._on_mouse_toggled(self.mouse_checkbox.isChecked())

    def _update_controls_running(self) -> None:
        self.browse_button.setEnabled(False)
        self.single_mode_radio.setEnabled(False)
        self.project_mode_radio.setEnabled(False)
        self.start_button.setEnabled(False)
        self.pause_resume_button.setEnabled(True)
        self.pause_resume_button.setText("Pause")
        self.skip_file_button.setEnabled(self.project_mode_radio.isChecked())
        self.stop_button.setEnabled(True)
        self.emergency_stop_button.setEnabled(True)
        self._on_mouse_toggled(False)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._capture_timer.stop()
        if self._hotkey_filter is not None:
            app = QApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(self._hotkey_filter)
            user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            self._hotkey_filter = None
        if self._hook_hotkeys is not None:
            with contextlib.suppress(Exception):
                self._hook_hotkeys.stop()
            self._hook_hotkeys = None
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            self._worker.wait(1500)
        super().closeEvent(event)


def main() -> int:
    win_raw.enable_dpi_awareness()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    return app.exec()