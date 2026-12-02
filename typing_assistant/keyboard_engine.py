"""Layout-aware, timing-realistic keyboard injection.

The controller mirrors pynput's ``Controller`` surface (``press`` /
``release`` / ``type``) so it is a drop-in for anything written against it.

Realism notes:
- Scancodes are derived from the *active layout* via VkKeyScanExW, so AZERTY,
  Dvorak and QWERTZ produce the correct characters.
- Caps Lock is compensated for, so caps-on does not invert case.
- Make and break are separate IOCTLs with a jittered hold, because a 0 ms hold
  is the most obvious timing tell.
- ASCII goes through the class driver (no LLKHF_INJECTED); anything the layout
  cannot address goes through SendInput unicode.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import random
import threading
import time

from pynput.keyboard import Key

from . import humanize, win_raw

user32 = ctypes.WinDLL("user32", use_last_error=True)

SHIFT_LEFT = 0x2A
CTRL_LEFT = 0x1D
ALT_RIGHT = 0x38
VK_CAPITAL = 0x14
MAPVK_VK_TO_VSC_EX = 4

user32.VkKeyScanExW.argtypes = [ctypes.wintypes.WCHAR, ctypes.c_void_p]
user32.VkKeyScanExW.restype = ctypes.c_short
user32.MapVirtualKeyExW.argtypes = [ctypes.wintypes.UINT, ctypes.wintypes.UINT,
                                    ctypes.c_void_p]
user32.MapVirtualKeyExW.restype = ctypes.wintypes.UINT
user32.GetKeyboardLayout.argtypes = [ctypes.wintypes.DWORD]
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND,
                                            ctypes.POINTER(ctypes.wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
user32.GetKeyState.argtypes = [ctypes.c_int]
user32.GetKeyState.restype = ctypes.c_short

_NAMED = {
    "up": 0x48, "down": 0x50, "left": 0x4B, "right": 0x4D,
    "home": 0x47, "end": 0x4F, "pageup": 0x49, "pagedown": 0x51,
    "insert": 0x52, "delete": 0x53, "numlock": 0x45, "enter": 0x1C,
    "esc": 0x01, "tab": 0x0F, "backspace": 0x0E, "space": 0x39,
}
_NAMED_EXTENDED = {"up", "down", "left", "right", "home", "end", "pageup",
                   "pagedown", "insert", "delete", "numlock"}

_KEY_TABLE: dict[object, tuple[int, bool]] = {}


def _register(key, code: int, extended: bool = False) -> None:
    if key is not None:
        _KEY_TABLE[key] = (code, extended)


_register(Key.enter, 0x1C)
_register(Key.tab, 0x0F)
_register(Key.space, 0x39)
_register(Key.backspace, 0x0E)
_register(Key.esc, 0x01)
_register(Key.delete, 0x53, True)
_register(Key.insert, 0x52, True)
_register(Key.home, 0x47, True)
_register(Key.end, 0x4F, True)
_register(Key.page_up, 0x49, True)
_register(Key.page_down, 0x51, True)
_register(Key.up, 0x48, True)
_register(Key.down, 0x50, True)
_register(Key.left, 0x4B, True)
_register(Key.right, 0x4D, True)
_register(Key.shift, 0x2A)
_register(Key.shift_l, 0x2A)
_register(Key.shift_r, 0x36)
_register(Key.ctrl, 0x1D)
_register(Key.ctrl_l, 0x1D)
_register(Key.ctrl_r, 0x1D, True)
_register(Key.alt, 0x38)
_register(Key.alt_l, 0x38)
_register(Key.alt_r, 0x38, True)
_register(Key.cmd, 0x5B, True)
_register(Key.caps_lock, 0x3A)
for _index, _name in enumerate([f"f{n}" for n in range(1, 11)], start=0):
    _register(getattr(Key, _name, None), 0x3B + _index)
_register(getattr(Key, "f11", None), 0x57)
_register(getattr(Key, "f12", None), 0x58)


class KeyboardError(RuntimeError):
    pass


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def _ms(config, name: str, default: float) -> float:
    return max(0.0, float(getattr(config, name, default))) / 1000.0


def normalize_newlines(text: str) -> str:
    """Collapse CRLF and lone CR to LF so offsets match what is typed."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compute_char_delay_sec(config, rng: random.Random | None = None) -> float:
    """Per-character delay; ``cpm <= 0`` means no delay."""
    cpm = float(getattr(config, "cpm", 300))
    if cpm <= 0:
        return 0.0
    source = rng or random
    base = 60.0 / cpm
    if getattr(config, "human_variation", False):
        jitter = max(0.0, float(getattr(config, "jitter_ratio", 0.0)))
        if jitter:
            base *= 1.0 + source.uniform(-jitter, jitter)
    return _clamp(base, 0.005, 2.0)


def compute_boundary_pause_sec(ch: str, config,
                               rng: random.Random | None = None) -> float:
    """Extra pause after a boundary character, or a thinking pause."""
    if not getattr(config, "human_variation", False):
        return 0.0
    source = rng or random
    pause = 0.0

    if ch == "\n":
        pause += source.uniform(_ms(config, "line_pause_min_ms", 120),
                                _ms(config, "line_pause_max_ms", 350))
    elif ch == " ":
        pause += source.uniform(_ms(config, "word_pause_min_ms", 40),
                                _ms(config, "word_pause_max_ms", 120))

    chance = float(getattr(config, "thinking_pause_chance", 0.0))
    if chance > 0 and source.random() < chance:
        pause += source.uniform(_ms(config, "thinking_pause_min_ms", 350),
                                _ms(config, "thinking_pause_max_ms", 900))
    if pause > 0:
        humanize.relax_boundary()
    return pause


class KeyboardController:
    """Injects through the keyboard class driver.

    backend: "auto" (raw, else SendInput), "raw", "sendinput".
    """

    def __init__(self, backend: str | None = None, device_limit: int = 4) -> None:
        backend = backend or os.environ.get("TYPA_BACKEND") or "auto"
        if backend not in ("auto", "raw", "sendinput"):
            raise ValueError(f"unknown backend {backend!r}")

        self._lock = threading.RLock()
        self._device: win_raw.RawDevice | None = None
        self._fallback: _SendInputKeyboard | None = None
        self.backend = "none"
        self.device_path: str | None = None
        self.last_error: str | None = None

        self._config = None
        self._rng: random.Random = random.Random()
        self._layout: int = user32.GetKeyboardLayout(0)
        self._window = 0

        if backend in ("auto", "raw"):
            self._try_raw(device_limit)
        if self._device is None:
            if backend == "raw":
                raise KeyboardError(self.last_error or "no keyboard device")
            self._fallback = _SendInputKeyboard()
            self.backend = "sendinput"

    def _try_raw(self, limit: int) -> None:
        candidates = [win_raw.IOCTL_KEYBOARD_INSERT_KEY_BUFFER,
                      win_raw.IOCTL_KEYBOARD_INSERT_KEY]
        for path in win_raw.discover("Keyboard", limit):
            try:
                self._device = win_raw.RawDevice(path, candidates, "Keyboard")
            except OSError as exc:
                self.last_error = f"{path}: {exc}"
                continue
            self.device_path = path
            self.backend = "raw"
            return

    def configure(self, config=None, rng: random.Random | None = None) -> None:
        """Attach the run's typing config and RNG."""
        self._config = config
        if rng is not None:
            self._rng = rng
        humanize.reset()
        self._refresh_layout()

    def _refresh_layout(self) -> None:
        hwnd = user32.GetForegroundWindow()
        if hwnd and hwnd != self._window:
            self._window = hwnd
            tid = user32.GetWindowThreadProcessId(hwnd, None)
            if tid:
                self._layout = user32.GetKeyboardLayout(tid)
                return
        if not hwnd:
            self._layout = user32.GetKeyboardLayout(0)

    @property
    def available(self) -> bool:
        return self._device is not None or self._fallback is not None

    def close(self) -> None:
        with self._lock:
            if self._device is not None:
                self._device.close()
                self._device = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown
            pass

    def __enter__(self) -> "KeyboardController":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _send(self, events: list[tuple[int, int]]) -> None:
        if not events:
            return
        with self._lock:
            if self._device is not None:
                self._device.send(win_raw.pack_keys(events), expect=len(events))
                return
            if self._fallback is not None:
                self._fallback.send(events)
                return
        raise KeyboardError("controller closed")

    def _send_unicode(self, char: str) -> None:
        with self._lock:
            if self._fallback is None:
                self._fallback = _SendInputKeyboard()
            self._fallback.send_unicode(char)

    # -- pynput-compatible surface -------------------------------------------
    def type(self, string: str) -> None:
        for char in string:
            self.type_char(char)

    def press(self, key: object) -> None:
        code, extended = _KEY_TABLE.get(key, (None, False))
        if code is None:
            raise KeyboardError(f"unmapped key {key!r}")
        self._send([(code, win_raw.KEY_MAKE | (win_raw.KEY_E0 if extended else 0))])

    def release(self, key: object) -> None:
        code, extended = _KEY_TABLE.get(key, (None, False))
        if code is None:
            raise KeyboardError(f"unmapped key {key!r}")
        self._send([(code, win_raw.KEY_BREAK | (win_raw.KEY_E0 if extended else 0))])

    def tap(self, key: object) -> None:
        self.press(key)
        self.release(key)

    # -- injection -----------------------------------------------------------
    def _hold_sec(self) -> float:
        """Plausible key-down duration, bounded by the current tempo."""
        low, high = 0.045, 0.115
        cpm = float(getattr(self._config, "cpm", 300)) if self._config else 300
        if cpm > 0:
            high = min(high, max(0.012, (60.0 / cpm) * 0.55))
            low = min(low, high)
        return self._rng.uniform(low, high)

    def _plan(self, char: str) -> tuple[int, int, bool, bool, bool] | None:
        """Resolve char to (makecode, extended, shift, ctrl, alt) for the layout."""
        shifted = user32.VkKeyScanExW(char, self._layout)
        if shifted == -1:
            return None
        vk = shifted & 0xFF
        state = (shifted >> 8) & 0xFF
        scan = user32.MapVirtualKeyExW(vk, MAPVK_VK_TO_VSC_EX, self._layout)
        if scan == 0:
            return None
        extended = (scan >> 8) in (0xE0, 0xE1)
        code = scan & 0xFF

        caps = bool(user32.GetKeyState(VK_CAPITAL) & 1)
        shift = bool(state & 0x01)
        if caps and char.isalpha():
            shift = not shift
        return code, extended, shift, bool(state & 0x02), bool(state & 0x04)

    def type_char(self, char: str, delay: float | None = None) -> None:
        self._refresh_layout()
        plan = self._plan(char) if char >= " " and ord(char) <= 0x7E else None
        if plan is None:
            if char >= " " or char == "\x00":
                self._send_unicode(char)
        else:
            code, extended, shift, ctrl, alt = plan
            prefix = win_raw.KEY_E0 if extended else 0
            if ctrl:
                self._send([(CTRL_LEFT, win_raw.KEY_MAKE)])
            if alt:
                self._send([(ALT_RIGHT, win_raw.KEY_MAKE | win_raw.KEY_E0)])
            if shift:
                self._send([(SHIFT_LEFT, win_raw.KEY_MAKE)])
            self._send([(code, win_raw.KEY_MAKE | prefix)])
            time.sleep(self._hold_sec())
            self._send([(code, win_raw.KEY_BREAK | prefix)])
            if shift:
                self._send([(SHIFT_LEFT, win_raw.KEY_BREAK)])
            if alt:
                self._send([(ALT_RIGHT, win_raw.KEY_BREAK | win_raw.KEY_E0)])
            if ctrl:
                self._send([(CTRL_LEFT, win_raw.KEY_BREAK)])
        if delay:
            time.sleep(delay)

    def before_char(self, char: str) -> None:
        """Emit a mistyped key plus its correction before ``char``."""
        if not getattr(self._config, "human_variation", False):
            return
        typo = humanize.maybe_typo(char, self._rng)
        if typo is None:
            return
        self.type_char(typo)
        time.sleep(self._rng.uniform(0.07, 0.19))
        self.press(Key.backspace)
        self.release(Key.backspace)
        time.sleep(self._rng.uniform(0.03, 0.07))

    def type_text(self, text: str, config=None,
                  rng: random.Random | None = None) -> None:
        if config is not None:
            self.configure(config, rng)
        source = self._rng
        for char in normalize_newlines(text):
            self.before_char(char)
            self.type_char(char)
            if config is not None:
                time.sleep(compute_char_delay_sec(config, source)
                           + compute_boundary_pause_sec(char, config, source))

    def hotkey(self, *keys: object) -> None:
        for key in keys:
            self.press(key)
        for key in reversed(keys):
            self.release(key)


class _SendInputKeyboard:
    """Fallback: SendInput scancodes; unicode for everything else."""

    INPUT_KEYBOARD = 1
    KEYEVENTF_EXTENDEDKEY = 0x0001
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [ctypes.wintypes.UINT, ctypes.c_void_p,
                                           ctypes.c_int]
        self._user32.SendInput.restype = ctypes.wintypes.UINT
        self.INPUT = _build_input_type()

    def _emit(self, inputs) -> None:
        array = (self.INPUT * len(inputs))(*inputs)
        self._user32.SendInput(len(inputs), array, ctypes.sizeof(self.INPUT))

    def send(self, events) -> None:
        inputs = []
        for makecode, flags in events:
            record = self.INPUT()
            record.type = self.INPUT_KEYBOARD
            record.u.ki.wScan = makecode
            record.u.ki.dwFlags = (
                (self.KEYEVENTF_KEYUP if flags & win_raw.KEY_BREAK else 0)
                | (self.KEYEVENTF_EXTENDEDKEY if flags & win_raw.KEY_E0 else 0)
            )
            inputs.append(record)
        self._emit(inputs)

    def send_unicode(self, char: str) -> None:
        units = char.encode("utf-16-le")
        records = []
        for offset in range(0, len(units), 2):
            unit = int.from_bytes(units[offset:offset + 2], "little")
            down = self.INPUT()
            down.type = self.INPUT_KEYBOARD
            down.u.ki.wScan = unit
            down.u.ki.dwFlags = self.KEYEVENTF_UNICODE
            up = self.INPUT()
            up.type = self.INPUT_KEYBOARD
            up.u.ki.wScan = unit
            up.u.ki.dwFlags = self.KEYEVENTF_UNICODE | self.KEYEVENTF_KEYUP
            records.extend((down, up))
        self._emit(records)


_INPUT_TYPE = None


def _build_input_type():
    """Build the shared INPUT struct once for both fallbacks."""
    global _INPUT_TYPE
    if _INPUT_TYPE is not None:
        return _INPUT_TYPE

    wt = ctypes.wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                    ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD),
                    ("wParamH", wt.WORD)]

    class UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wt.DWORD), ("u", UNION)]

    _INPUT_TYPE = INPUT
    return INPUT


def type_character(controller, char: str) -> None:
    """Type one character using the pynput-compatible controller surface."""
    hook = getattr(controller, "before_char", None)
    if hook is not None:
        hook(char)
    if char == "\n":
        controller.press(Key.enter)
        controller.release(Key.enter)
    elif char == "\t":
        controller.press(Key.tab)
        controller.release(Key.tab)
    else:
        controller.type(char)


def create_default_keyboard_controller() -> KeyboardController:
    return KeyboardController()