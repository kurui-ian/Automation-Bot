"""Entry point: GUI by default, plus --check and --demo."""
from __future__ import annotations

import argparse
import sys
import time

from typing_assistant import win_raw
from typing_assistant.config import TypingConfig
from typing_assistant.keyboard_engine import (
    KeyboardController,
    compute_char_delay_sec,
)
from typing_assistant.mouse_engine import (
    MouseController,
    get_active_window_title,
    is_target_editor_active,
)


def check() -> int:
    print(f"active window    : {get_active_window_title() or '<none>'}")
    print(f"editor match     : {is_target_editor_active('Visual Studio Code')}")

    keyboard = None
    try:
        keyboard = KeyboardController(backend="raw")
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        print(f"keyboard raw     : FAILED ({exc})")
    else:
        print(f"keyboard raw     : {keyboard.device_path}")

    mouse = MouseController()
    print(f"mouse backend    : {mouse.backend}")
    print(f"char delay @300  : {compute_char_delay_sec(TypingConfig(cpm=300)):.4f}s")
    mouse.close()
    if keyboard is not None:
        keyboard.close()
    return 0 if keyboard is not None and mouse.backend == "raw" else 1


def demo(text: str, cpm: float, countdown: int) -> int:
    keyboard = KeyboardController()
    print(f"backend: {keyboard.backend}")
    for remaining in range(countdown, 0, -1):
        print(f"typing in {remaining}...", end="\r", flush=True)
        time.sleep(1)
    print(" " * 24, end="\r")
    started = time.perf_counter()
    keyboard.type_text(text, TypingConfig(cpm=cpm))
    elapsed = max(time.perf_counter() - started, 1e-6)
    keyboard.close()
    print(f"typed {len(text)} chars in {elapsed:.2f}s "
          f"({len(text) / elapsed * 60:.0f} cpm)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="typing-assistant")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--demo", metavar="TEXT")
    parser.add_argument("--cpm", type=float, default=300.0)
    parser.add_argument("--countdown", type=int, default=3)
    args = parser.parse_args(argv)

    if args.check:
        win_raw.enable_dpi_awareness()
        return check()
    if args.demo is not None:
        win_raw.enable_dpi_awareness()
        return demo(args.demo, args.cpm, args.countdown)

    from typing_assistant.gui import main as gui_main

    return gui_main()


if __name__ == "__main__":
    raise SystemExit(main())