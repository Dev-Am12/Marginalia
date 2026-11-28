"""Small platform-specific process-tree helpers for the supervisor."""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
from ctypes import wintypes

if sys.platform == "win32":
    _DWORD = wintypes.DWORD
    _HANDLE = wintypes.HANDLE
    _ULONGLONG = ctypes.c_ulonglong
    _SIZE_T = ctypes.c_size_t

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", _DWORD),
            ("MinimumWorkingSetSize", _SIZE_T),
            ("MaximumWorkingSetSize", _SIZE_T),
            ("ActiveProcessLimit", _DWORD),
            ("Affinity", _SIZE_T),
            ("PriorityClass", _DWORD),
            ("SchedulingClass", _DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", _ULONGLONG),
            ("WriteOperationCount", _ULONGLONG),
            ("OtherOperationCount", _ULONGLONG),
            ("ReadTransferCount", _ULONGLONG),
            ("WriteTransferCount", _ULONGLONG),
            ("OtherTransferCount", _ULONGLONG),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", _SIZE_T),
            ("JobMemoryLimit", _SIZE_T),
            ("PeakProcessMemoryUsed", _SIZE_T),
            ("PeakJobMemoryUsed", _SIZE_T),
        ]

    class _BasicAccountingInformation(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", _DWORD),
            ("TotalProcesses", _DWORD),
            ("ActiveProcesses", _DWORD),
            ("TotalTerminatedProcesses", _DWORD),
        ]


class JobObject:
    """Own a Windows kill-on-close Job Object, or report setup failure."""

    def __init__(self, pid: int) -> None:
        self.handle: int | None = None
        self.error: str | None = None
        if sys.platform != "win32":
            return
        try:
            self._assign(pid)
        except (OSError, AttributeError, ctypes.ArgumentError) as error:
            self.error = type(error).__name__
            self.close()

    def _assign(self, pid: int) -> None:
        if sys.platform != "win32":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = _HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            _HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            _DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [_DWORD, wintypes.BOOL, _DWORD]
        kernel32.OpenProcess.restype = _HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [_HANDLE, _HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [_HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = int(job)
        limits = _ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(
            job,
            9,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        # A short race exists between Popen returning and this assignment; no child is
        # started by the agent before it can execute, but a very fast-spawning child
        # could escape the Job Object during this window.
        process = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.AssignProcessToJobObject(job, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(process)

    def terminate(self) -> bool:
        if sys.platform != "win32":
            return False
        if self.handle is None:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject.argtypes = [_HANDLE, _DWORD]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        if not kernel32.TerminateJobObject(self.handle, 131):
            return False
        return True

    def active_processes(self) -> int | None:
        if sys.platform != "win32":
            return None
        if self.handle is None:
            return None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.QueryInformationJobObject.argtypes = [
            _HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            _DWORD,
            ctypes.POINTER(_DWORD),
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        info = _BasicAccountingInformation()
        if not kernel32.QueryInformationJobObject(
            self.handle,
            1,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            return None
        return int(info.ActiveProcesses)

    def close(self) -> None:
        if sys.platform != "win32":
            return
        if self.handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [_HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(self.handle)
        self.handle = None


def terminate_posix_group(pgid: int) -> bool:
    """Send SIGKILL to a POSIX process group, ignoring an already gone group."""
    try:
        kill_group = getattr(os, "kill" + "pg")
        kill_group(pgid, getattr(signal, "SIGKILL", 9))
        return True
    except ProcessLookupError:
        return False


def posix_group_exists(pgid: int) -> bool:
    """Return whether a POSIX process group can still be observed."""
    try:
        kill_group = getattr(os, "kill" + "pg")
        kill_group(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def taskkill_tree(pid: int) -> bool:
    """Use Windows taskkill as the recorded fallback when Job setup failed."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed utility, literal argv, no shell.
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0
