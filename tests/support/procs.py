"""Cross-platform process cleanup and polling helpers for smoke tests."""

from __future__ import annotations

import ctypes
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")


def pid_alive(pid: int) -> bool:
    """Return whether a pid is running, treating POSIX zombies as dead."""
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle_type = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = handle_type
        kernel32.GetExitCodeProcess.argtypes = [handle_type, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [handle_type]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_uint32()
            return (
                bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            )
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            return stat_path.read_text(encoding="ascii").split()[2] != "Z"
        except (OSError, IndexError):
            return True
    return True


def cleanup_pids(pids: list[int]) -> None:
    """Kill leftover synthetic processes recorded by a smoke test."""
    for pid in pids:
        if not pid_alive(pid):
            continue
        if os.name == "nt":
            subprocess.run(  # noqa: S603 - fixed utility, literal argv, no shell.
                ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
                check=False,
                capture_output=True,
                timeout=5,
            )
        else:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                continue


def wait_until(predicate: Callable[[], T], timeout: float) -> T | None:
    """Poll until a predicate returns a truthy value or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.02)
    return None
