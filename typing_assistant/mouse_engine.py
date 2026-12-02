"""Cursor positioning, clicks, and editor-focus checks.

The controller mirrors pynput's ``Controller`` (``position`` / ``click``).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import random
import threading
import time

from pynput.mouse import Button

from . import win_raw
from .keyboard_engine import _build_input_type

user32 = ctypes.WinDLL("user32", use_last_error=True)

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

_BUTTONS = {
    Button.left: (win_raw.MOUSE_LEFT_BUTTON_DOWN, win_raw.MOUSE_LEFT_BUTTON_UP),
    Button.right: (win_raw.MOUSE_RIGHT_BUTTON_DOWN, win_raw.MOUSE_RIGHT_BUTTON_UP),
    Button.middle: (win_raw.MOUSE_MIDDLE_BUTTON_DOWN, win_raw.MOUSE_MIDDLE_BUTTON_UP),
}


def virtual_bounds() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def cursor_pos() -> tuple[int, int]:
    point = wt.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def _normalize(x: int, y: int) -> tuple[int, int]:
    origin_x, origin_y, width, height = virtual_bounds()
    nx = int(round((x - origin_x) * 65535 / max(width - 1, 1)))
    ny = int(round((y - origin_y) * 65535 / max(height - 1, 1)))
    return max(0, min(nx, 65535)), max(0, min(ny, 65535))


def _ease_out(t: float) -> float:
    return 1.0 - (1.0 - t) ** 3


def _ease_in_out(t: float) -> float:
    return 4 * t ** 3 if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


_EASINGS = {"linear": lambda t: t, "ease_out": _ease_out,
            "ease_in_out": _ease_in_out}


def get_active_window_title() -> str:
    """Title of the foreground window, or '' if none."""
    handle = user32.GetForegroundWindow()
    if not handle:
        return ""
    length = user32.GetWindowTextLengthW(handle)
    buffer = ctypes.create_unicode_buffer(max(length, 1) + 1)
    user32.GetWindowTextW(handle, buffer, len(buffer))
    return buffer.value


def is_target_editor_active(expected: str,
                            provider=get_active_window_title) -> bool:
    """True when ``expected`` appears in the active window title."""
    if not expected:
        return True
    return expected.lower() in (provider() or "").lower()


class MouseController:
    def __init__(self, device_limit: int = 4) -> None:
        self._lock = threading.RLock()
        self._device: win_raw.RawDevice | None = None
        self._fallback: _SendInputMouse | None = None
        self.backend = "none"
        for path in win_raw.discover("Mouse", device_limit):
            try:
                self._device = win_raw.RawDevice(
                    path, [win_raw.IOCTL_MOUSE_INSERT_DATA], "Mouse")
            except OSError:
                continue
            self.backend = "raw"
            return
        self._fallback = _SendInputMouse()
        self.backend = "sendinput"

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

    def __enter__(self) -> "MouseController":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _send(self, flags: int, dx: int = 0, dy: int = 0,
              buttons: int = 0, data: int = 0) -> None:
        with self._lock:
            if self._device is not None:
                self._device.send(win_raw.pack_mouse(flags, dx, dy, buttons, data),
                                  expect=1)
            elif self._fallback is not None:
                self._fallback.send(flags, dx, dy, buttons, data)
            else:
                raise RuntimeError("mouse backend unavailable")

    @property
    def position(self) -> tuple[int, int]:
        return cursor_pos()

    @position.setter
    def position(self, value: tuple[int, int]) -> None:
        self.move_to(int(value[0]), int(value[1]))

    def click(self, button: Button = Button.left, count: int = 1) -> None:
        down, up = _BUTTONS.get(button, _BUTTONS[Button.left])
        for index in range(max(count, 1)):
            self._send(win_raw.MOUSE_MOVE_RELATIVE, buttons=down)
            time.sleep(0.055)
            self._send(win_raw.MOUSE_MOVE_RELATIVE, buttons=up)
            if index < count - 1:
                time.sleep(0.06)

    def move_to(self, x: int, y: int) -> None:
        nx, ny = _normalize(x, y)
        self._send(win_raw.MOUSE_MOVE_ABSOLUTE | win_raw.MOUSE_VIRTUAL_DESKTOP
                   | win_raw.MOUSE_MOVE_NOCOALESCE, nx, ny)

    def move_by(self, dx: int, dy: int) -> None:
        self._send(win_raw.MOUSE_MOVE_RELATIVE, dx, dy)

    def click_at(self, x: int, y: int, button: Button = Button.left) -> None:
        self.move_to(x, y)
        time.sleep(0.02)
        self.click(button)

    def scroll(self, notches: int) -> None:
        self._send(win_raw.MOUSE_MOVE_RELATIVE,
                   buttons=win_raw.MOUSE_WHEEL, data=int(notches * 120))


class _SendInputMouse:
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_ABSOLUTE = 0x8000
    MOUSEEVENTF_VIRTUALDESK = 0x4000
    MOUSEEVENTF_WHEEL = 0x0800
    INPUT_MOUSE = 0

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [ctypes.wintypes.UINT, ctypes.c_void_p,
                                           ctypes.c_int]
        self._user32.SendInput.restype = ctypes.wintypes.UINT
        self.INPUT = _build_input_type()

    def send(self, flags: int, dx: int = 0, dy: int = 0,
             buttons: int = 0, data: int = 0) -> None:
        record = self.INPUT()
        record.type = self.INPUT_MOUSE
        if buttons & win_raw.MOUSE_WHEEL:
            record.u.mi.mouseData = data & 0xFFFF
            record.u.mi.dwFlags = self.MOUSEEVENTF_WHEEL
        elif flags & win_raw.MOUSE_MOVE_ABSOLUTE:
            record.u.mi.dx = dx
            record.u.mi.dy = dy
            record.u.mi.dwFlags = (self.MOUSEEVENTF_MOVE
                                   | self.MOUSEEVENTF_ABSOLUTE
                                   | self.MOUSEEVENTF_VIRTUALDESK)
        elif buttons:
            record.u.mi.dwFlags = {
                win_raw.MOUSE_LEFT_BUTTON_DOWN: 0x0002,
                win_raw.MOUSE_LEFT_BUTTON_UP: 0x0004,
                win_raw.MOUSE_RIGHT_BUTTON_DOWN: 0x0008,
                win_raw.MOUSE_RIGHT_BUTTON_UP: 0x0010,
                win_raw.MOUSE_MIDDLE_BUTTON_DOWN: 0x0020,
                win_raw.MOUSE_MIDDLE_BUTTON_UP: 0x0040,
            }.get(buttons, 0)
        else:
            record.u.mi.dx = dx
            record.u.mi.dy = dy
            record.u.mi.dwFlags = self.MOUSEEVENTF_MOVE
        array = (self.INPUT * 1)(record)
        self._user32.SendInput(1, array, ctypes.sizeof(self.INPUT))


def click_left(controller) -> None:
    """Left-click once at the current cursor position."""
    controller.click(Button.left, 1)


def create_default_mouse_controller() -> MouseController:
    return MouseController()


def smooth_move_mouse(controller, x: int, y: int, duration_sec: float = 0.35,
                      stop_event=None, steps: int | None = None,
                      easing: str = "ease_out", jitter: float = 0.0,
                      overshoot: float = 0.0,
                      rng: random.Random | None = None) -> bool:
    """Glide the cursor to (x, y). Returns False if ``stop_event`` fired."""
    def stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    if easing not in _EASINGS:
        raise ValueError(f"unknown easing {easing!r}")
    source = rng or random
    start_x, start_y = controller.position
    distance = math.hypot(x - start_x, y - start_y)

    if distance < 1 or duration_sec <= 0:
        controller.position = (x, y)
        return not stopped()

    if steps is None:
        steps = max(8, min(int(distance / 6), 120))
    frame = max(duration_sec / steps, 0.001)
    curve = _EASINGS[easing]
    peak_x = x + (x - start_x) * overshoot
    peak_y = y + (y - start_y) * overshoot

    for step in range(1, steps + 1):
        if stopped():
            return False
        progress = curve(step / steps)
        nx = start_x + (peak_x - start_x) * progress
        ny = start_y + (peak_y - start_y) * progress
        if jitter > 0:
            nx += source.uniform(-jitter, jitter) * distance
            ny += source.uniform(-jitter, jitter) * distance
        controller.position = (int(round(nx)), int(round(ny)))
        time.sleep(frame)

    if overshoot > 0 and not stopped():
        for step in range(1, 5):
            if stopped():
                return False
            progress = step / 4
            controller.position = (int(round(peak_x + (x - peak_x) * progress)),
                                   int(round(peak_y + (y - peak_y) * progress)))
            time.sleep(0.012)

    if stopped():
        return False
    controller.position = (x, y)
    return True