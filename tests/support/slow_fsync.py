"""Test-only helper that injects a per-fsync sleep across all threads."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_REAL_FSYNC = os.fsync
_STACK_LOCK = threading.Lock()
_DELAY_STACK: list[Callable[[int], None]] = []
_ENV_VAR = "MARGINALIA_TEST_SLOW_FSYNC_S"


def _make_wrapper(delay_s: float) -> Callable[[int], None]:
    if delay_s == 0:
        return _REAL_FSYNC

    def delayed_fsync(fd: int) -> None:
        time.sleep(delay_s)
        _REAL_FSYNC(fd)

    return delayed_fsync


def _apply_top() -> None:
    os.fsync = _DELAY_STACK[-1] if _DELAY_STACK else _REAL_FSYNC


@contextmanager
def slow_fsync(delay_s: float) -> Iterator[None]:
    """Monkeypatch ``os.fsync`` to sleep ``delay_s`` first, thread-safely."""
    if not math.isfinite(delay_s) or delay_s < 0:
        raise ValueError("delay_s must be finite and non-negative")
    wrapper = _make_wrapper(float(delay_s))
    with _STACK_LOCK:
        _DELAY_STACK.append(wrapper)
        _apply_top()
    try:
        yield
    finally:
        with _STACK_LOCK:
            _DELAY_STACK.pop()
            _apply_top()


def configured_slow_fsync_delay() -> float:
    """Read the test-only fsync delay environment variable (defaults to 0.0)."""
    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        return 0.0
    delay_s = float(raw)
    if not math.isfinite(delay_s) or delay_s < 0:
        raise ValueError(f"{_ENV_VAR} must be finite and non-negative")
    return delay_s
