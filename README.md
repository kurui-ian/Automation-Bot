# Human-Like Typing Assistant

A Windows desktop application that types an individual source file or an entire
project into VS Code (or any other editor) with human-like pacing, built on
**Python 3**, **PySide6**, and a raw-input injection engine.

Injection talks to the Windows keyboard and mouse class drivers directly
(`\\.\Keyboard0`, `\\.\Mouse0`) through `DeviceIoControl`, so keystrokes enter the
input stack below the message queue and are seen by every application the same
way physical hardware is. **No drivers are installed, no registry keys are
written, and no reboot or elevation is required.**

The keyboard and mouse controllers deliberately mirror pynput's `Controller`
surface (`press` / `release` / `type`, `position` / `click`) so they are
drop-in replacements. `pynput` itself is still used for the global hotkey and
the mouse-position capture helper.

## Requirements

- Windows 10 or 11, x64.
- Python 3.10 or newer.
- VS Code on `PATH` if you use the target-workspace workflow (`code` CLI).

Linux/X11 is not supported by the injection engine; the global hotkey and
position capture come from `pynput` and are cross-platform, but the engine
itself calls Win32.

## Injection backends

The engine resolves a backend at startup and reports it in the Activity Log:

| Backend | Mechanism | Used when |
|---|---|---|
| `raw` | `\\.\Keyboard0` / `\\.\Mouse0` + `DeviceIoControl` | default |
| `sendinput` | `user32.SendInput` with scancodes | class-driver device missing or denied |

`raw` is preferred because it is indistinguishable from hardware. If no
class-driver device opens, the engine degrades to `sendinput` automatically and
the run continues — it never fails outright. Force a backend with the
`TYPA_BACKEND` environment variable (`raw` or `sendinput`) or
`KeyboardController(backend=...)` in code.

Run `python main.py --check` to print the active backend, the bound device path,
the current foreground window title, and whether the editor title matches. It
exits non-zero if the raw backend could not be reached.

Characters outside the scancode table are delivered as Unicode, so non-ASCII
source text still types correctly. Shifted symbols are sent as explicit
shift-plus-key sequences rather than a shifted scan code.

## Features

- **Two Modes**:
  - **Single File**: browse and type one source file.
  - **Entire Project**: scan a folder, review the tree, select/deselect files,
    and process them sequentially while preserving directory structure.
- **Supported Extensions**: `.py`, `.js`, `.ts`, `.jsx`, `.tsx`, `.html`, `.css`,
  `.json`, `.java`, `.cpp`, `.c`, `.cs`, `.php`, `.sql`, `.md`, `.txt`.
- **Excluded Folders (Configurable)**: `node_modules`, `.git`, `__pycache__`,
  `.venv`, `venv`, `dist`, `build`, `.idea`.
- **Human-Like Typing Engine**:
  - Speed presets (**Slow**, **Normal**, **Fast**, **Custom**) and a CPM slider.
  - Variable per-keystroke intervals, word/line pause ranges, and occasional
    thinking pauses, all drawn from configurable ranges.
  - Character-by-character typing that preserves indentation, tabs, spaces,
    symbols, and line breaks. Newlines are normalised to LF before typing so
    saved offsets always match what was actually sent.
  - A CPM of `0` means no artificial delay at all.
- **Mouse & Editor Focus Control**:
  - Optional eased mouse movement with cubic easing, optional jitter and
    overshoot, a **Capture Pos (3s)** helper, a pre-typing click, and a gentle
    settle move after the run.
  - Verifies the foreground window title before typing so it never types into
    the wrong application.
- **Controls & Recovery**:
  - **Start**, **Pause / Resume**, **Skip File**, **Stop**, and global
    **Emergency Stop (`Ctrl+Alt+X`)**, also bound to `Esc` in the window.
  - **Dry Run** mode, **File Preview**, **Activity Log**, **Retry / Skip / Stop**
    error prompts, atomic JSON **Session Recovery**, and persisted **Settings**.
  - Settings and session JSON are written atomically and validated on load;
    corrupt or partial files fall back to defaults instead of raising.

## Project Structure

```text
├── main.py                         # Entry point: GUI, --check, --demo
├── launch.bat                      # Windows launcher
├── requirements.txt                # Runtime dependencies (PySide6, pynput)
├── pyproject.toml                  # Packaging and pytest configuration
├── typing_assistant/
│   ├── win_raw.py                  # DeviceIoControl layer, structs, discovery
│   ├── config.py                   # Settings, presets, JSON persistence
│   ├── scanner.py                  # File and project directory scanner
│   ├── keyboard_engine.py          # Scancode injection and pacing
│   ├── mouse_engine.py             # Cursor control and focus verification
│   ├── session_manager.py          # Atomic JSON session recovery
│   ├── processor.py                # Background single/project worker thread
│   └── gui.py                      # PySide6 desktop interface
└── tests/
    ├── test_assistant.py           # Core engine, project, and session tests
    └── test_ui.py                  # UI smoke tests


