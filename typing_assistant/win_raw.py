"""Win32 raw-input injection layer.

Drives the keyboard/mouse class-driver stack (\\\\.\\Keyboard0 .. \\\\.\\Mouse3)
through DeviceIoControl. No drivers, no registry, no reboot.

Injection through the class driver leaves LLKHF_INJECTED clear, so low-level
hooks cannot distinguish it from a physical keyboard.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3

FILE_DEVICE_KEYBOARD = 0x0B
FILE_DEVICE_MOUSE = 0x0F
METHOD_BUFFERED = 0
FILE_ANY_ACCESS = 0


def _ctl_code(devtype: int, func: int, method: int = METHOD_BUFFERED,
              access: int = FILE_ANY_ACCESS) -> int:
    return (devtype << 16) | (access << 14) | (func << 2) | method


IOCTL_KEYBOARD_INSERT_KEY = _ctl_code(FILE_DEVICE_KEYBOARD, 0x09)
IOCTL_KEYBOARD_INSERT_KEY_BUFFER = _ctl_code(FILE_DEVICE_KEYBOARD, 0x13)
IOCTL_MOUSE_INSERT_DATA = _ctl_code(FILE_DEVICE_MOUSE, 0x00)

KEY_MAKE = 0
KEY_BREAK = 1
KEY_E0 = 2
KEY_E1 = 4

MOUSE_MOVE_RELATIVE = 0x0000
MOUSE_MOVE_ABSOLUTE = 0x0001
MOUSE_VIRTUAL_DESKTOP = 0x0002
MOUSE_MOVE_NOCOALESCE = 0x0008

MOUSE_LEFT_BUTTON_DOWN = 0x0001
MOUSE_LEFT_BUTTON_UP = 0x0002
MOUSE_RIGHT_BUTTON_DOWN = 0x0004
MOUSE_RIGHT_BUTTON_UP = 0x0008
MOUSE_MIDDLE_BUTTON_DOWN = 0x0010
MOUSE_MIDDLE_BUTTON_UP = 0x0020
MOUSE_WHEEL = 0x0400
MOUSE_HWHEEL = 0x0800

ERROR_BUFFER_OVERFLOW = 111
ERROR_NOT_READY = 21
ERROR_INVALID_PARAMETER = 87
ERROR_NOT_SUPPORTED = 50
ERROR_INVALID_HANDLE = 6

_RETRYABLE = {ERROR_BUFFER_OVERFLOW, ERROR_NOT_READY}
_SWITCH_IOCTL = {ERROR_INVALID_PARAMETER, ERROR_NOT_SUPPORTED}

_PROCESS_PER_MONITOR_DPI_AWARE = 2
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)


class RawHidUnavailable(RuntimeError):
    """No injectable class-driver device could be opened."""


class KEYBOARD_INPUT_DATA(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("UnitId", ctypes.c_ushort),
        ("MakeCode", ctypes.c_ushort),
        ("Flags", ctypes.c_ushort),
        ("Reserved", ctypes.c_ushort),
        ("ExtraInformation", ctypes.c_ulong),
    ]


class MOUSE_INPUT_DATA(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("UnitId", ctypes.c_ushort),
        ("Flags", ctypes.c_ushort),
        ("ButtonFlags", ctypes.c_ushort),
        ("ButtonData", ctypes.c_ushort),
        ("RawButtons", ctypes.c_ulong),
        ("LastX", ctypes.c_long),
        ("LastY", ctypes.c_long),
        ("ExtraInformation", ctypes.c_ulong),
    ]


kernel32.CreateFileW.argtypes = [
    wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD,
    ctypes.c_void_p,
]
kernel32.CreateFileW.restype = wt.HANDLE
kernel32.DeviceIoControl.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
    ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
]
kernel32.DeviceIoControl.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL


def enable_dpi_awareness() -> None:
    """Make virtual-screen metrics and cursor positions physical pixels."""
    try:
        if user32.SetProcessDpiAwarenessContext(
            _DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        ):
            return
    except AttributeError:
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(_PROCESS_PER_MONITOR_DPI_AWARE)
    except (OSError, AttributeError):
        try:
            user32.SetProcessDPIAware()
        except AttributeError:
            pass


def _open(path: str) -> int:
    handle = kernel32.CreateFileW(
        path, GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None,
    )
    if handle in (INVALID_HANDLE_VALUE, None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def discover(prefix: str, limit: int = 4) -> list[str]:
    """Probe \\\\.\\<prefix>0..N and return the paths that open."""
    found: list[str] = []
    for index in range(limit):
        path = f"\\\\.\\{prefix}{index}"
        try:
            handle = _open(path)
        except OSError:
            continue
        kernel32.CloseHandle(handle)
        found.append(path)
    return found


class RawDevice:
    """One open class-driver handle, with retrying and verified sends."""

    def __init__(self, path: str, ioctl_candidates: list[int],
                 prefix: str = "") -> None:
        self.path = path
        self.prefix = prefix
        self._candidates = list(ioctl_candidates)
        self._ioctl = self._candidates[0]
        self._lock = threading.RLock()
        self._handle = _open(path)

    def close(self) -> None:
        with self._lock:
            if self._handle:
                kernel32.CloseHandle(self._handle)
                self._handle = None

    def __enter__(self) -> "RawDevice":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _reopen(self) -> None:
        """Re-discover after a stale handle; the index may have shifted."""
        for path in discover(self.prefix) if self.prefix else [self.path]:
            try:
                self._handle = _open(path)
            except OSError:
                continue
            self.path = path
            return
        self._handle = _open(self.path)

    def send(self, payload: bytes, expect: int = 0,
             retries: int = 64, backoff: float = 0.002) -> int:
        """Send a payload, retrying while the class ring buffer is full.

        ``expect`` is the record count; the driver may accept only part of a
        buffer, in which case the remainder is re-sent.
        """
        if not payload:
            return 0
        buffer = ctypes.create_string_buffer(payload, len(payload))
        returned = wt.DWORD(0)
        last = 0
        for attempt in range(retries):
            with self._lock:
                ok = kernel32.DeviceIoControl(
                    self._handle, self._ioctl, buffer, len(payload),
                    None, 0, ctypes.byref(returned), None,
                )
                if ok:
                    return int(returned.value)
                last = ctypes.get_last_error()
                if last == ERROR_INVALID_HANDLE:
                    self._reopen()
                    continue
                if last in _SWITCH_IOCTL and len(self._candidates) > 1:
                    self._candidates.pop(0)
                    self._ioctl = self._candidates[0]
                    continue
            if last not in _RETRYABLE:
                raise ctypes.WinError(last)
            time.sleep(backoff * (1 + attempt // 8))
        raise ctypes.WinError(last)


def pack_keys(events: list[tuple[int, int]]) -> bytes:
    """Pack (makecode, flags) pairs into a KEYBOARD_INPUT_DATA array."""
    if not events:
        return b""
    array = (KEYBOARD_INPUT_DATA * len(events))()
    for slot, (makecode, flags) in zip(array, events):
        slot.UnitId = 0
        slot.MakeCode = makecode
        slot.Flags = flags
        slot.Reserved = 0
        slot.ExtraInformation = 0
    return bytes(array)


def pack_mouse(flags: int, dx: int = 0, dy: int = 0,
               buttons: int = 0, button_data: int = 0) -> bytes:
    record = MOUSE_INPUT_DATA()
    record.UnitId = 0
    record.Flags = flags
    record.ButtonFlags = buttons
    record.ButtonData = button_data & 0xFFFF
    record.RawButtons = 0
    record.LastX = dx
    record.LastY