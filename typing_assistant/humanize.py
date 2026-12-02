"""Timing, digraph, burst, and typo model.

Module-level state, reset per run via reset(). A single worker thread owns it,
which matches how the processor drives typing.
"""
from __future__ import annotations

import random
import threading

_FAST = {
    "th", "he", "in", "er", "an", "re", "on", "at", "en", "nd", "ti", "es",
    "or", "te", "of", "ed", "is", "it", "al", "ar", "st", "to", "nt", "ng",
    "se", "ha", "as", "ou", "io", "le", "ve", "co", "me", "de", "hi", "ri",
    "ro", "ic", "ne", "ea", "ra", "ce", "li", "ch", "ll", "be", "ma", "si",
    "om", "ur", "ca", "el", "ta", "la", "ns", "di", "fo", "ho", "pe", "ec",
}
_SLOW = {"  ", ", ", ". ", ";;", "..", "()", "[]", "{}", "::", "->", "=>"}

_ROWS = {
    frozenset("qwertyuiop"): 0,
    frozenset("asdfghjkl"): 1,
    frozenset("zxcvbnm"): 2,
    frozenset("1234567890"): 3,
}

_NEIGHBORS = {
    "a": "sqzw", "b": "vgnh", "c": "xvdv", "d": "sfce", "e": "wrdr",
    "f": "dgvr", "g": "fhtb", "h": "gjyn", "i": "uokj", "j": "hkum",
    "k": "jlim", "l": "ko", "m": "nj", "n": "bmhj", "o": "ipkl",
    "p": "ol", "q": "wa", "r": "etdf", "s": "adwx", "t": "ryfg",
    "u": "yihj", "v": "cbfg", "w": "qesa", "x": "zcsd", "y": "tuhg",
    "z": "axsd",
}

_BURST_CHANCE = 0.045
_BURST_LEN = (3, 6)
_TYPO_CHANCE = 0.018
_FATIGUE_STEP = 400
_FATIGUE_MAX = 0.15

_LOCK = threading.Lock()
_STATE = {"prev": "", "burst": 0, "chars": 0, "fatigue": 0.0}


def reset() -> None:
    with _LOCK:
        _STATE.update(prev="", burst=0, chars=0, fatigue=0.0)


def _row(char: str) -> int | None:
    for keys, index in _ROWS.items():
        if char in keys:
            return index
    return None


def relax_boundary() -> None:
    """Called after a long pause; a human starts fresh."""
    with _LOCK:
        _STATE["fatigue"] = 0.0
        _STATE["burst"] = 0


def shape(char: str, base: float, rng: random.Random) -> float:
    """Apply digraph, row-jump, burst, and fatigue shaping to ``base``."""
    with _LOCK:
        prev = _STATE["prev"]
        _STATE["prev"] = char
        _STATE["chars"] += 1

        pair = prev + char
        if pair in _FAST:
            base *= 0.82
        elif pair in _SLOW:
            base *= 1.30
        elif prev and _row(prev) is not None and _row(char) is not None:
            if _row(prev) != _row(char):
                base *= 1.16

        if _STATE["burst"] > 0:
            _STATE["burst"] -= 1
            base *= 0.62
        elif rng.random() < _BURST_CHANCE:
            _STATE["burst"] = rng.randint(*_BURST_LEN)

        if _STATE["chars"] % _FATIGUE_STEP == 0:
            _STATE["fatigue"] = min(_STATE["fatigue"] + 0.02, _FATIGUE_MAX)
        base *= 1.0 + _STATE["fatigue"]

    return base


def maybe_typo(char: str, rng: random.Random) -> str | None:
    """Return a plausible mistyped character, or None."""
    if not char.isalnum() or char.isupper():
        return None
    if rng.random() >= _TYPO_CHANCE:
        return None
    options = _NEIGHBORS.get(char.lower())
    if not options:
        return None
    return rng.choice(options)