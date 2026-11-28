"""Windows Job Object limits and process-tree lifecycle."""

import ctypes
import hashlib
import os
import re
import time
from ctypes import wintypes as w
from functools import cache
from pathlib import Path

MEMORY_LIMIT = 2 * 1024**3
CLEANUP_SECONDS = 5
_JOB_NAME = re.compile(r"Local\\GlideRca-[0-9a-f]{16}-[0-9a-f]{32}-[1-9][0-9]{0,18}", re.ASCII)
_SIZE = ctypes.c_size_t
_BASIC_ACCOUNTING = 1
_COMPLETION_PORT = 7
_EXTENDED_LIMITS = 9
_JOB_MEMORY_MESSAGES = {9, 10}


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", _SIZE), ("MaximumWorkingSetSize", _SIZE),
        ("ActiveProcessLimit", w.DWORD), ("Affinity", _SIZE), ("PriorityClass", w.DWORD),
        ("SchedulingClass", w.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
                ("ProcessMemoryLimit", _SIZE), ("JobMemoryLimit", _SIZE),
                ("PeakProcessMemoryUsed", _SIZE), ("PeakJobMemoryUsed", _SIZE)]


class _Accounting(ctypes.Structure):
    _fields_ = [("Times", ctypes.c_longlong * 4), ("TotalPageFaultCount", w.DWORD),
                ("TotalProcesses", w.DWORD), ("ActiveProcesses", w.DWORD),
                ("TotalTerminatedProcesses", w.DWORD)]


class _Port(ctypes.Structure):
    _fields_ = [("CompletionKey", w.LPVOID), ("CompletionPort", w.HANDLE)]


@cache
def _kernel():
    if os.name != "nt":
        raise OSError("M2 execution requires Windows Job Objects")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, result, arguments in (
        ("CreateJobObjectW", w.HANDLE, (w.LPVOID, w.LPCWSTR)),
        ("OpenJobObjectW", w.HANDLE, (w.DWORD, w.BOOL, w.LPCWSTR)),
        ("CloseHandle", w.BOOL, (w.HANDLE,)),
        ("AssignProcessToJobObject", w.BOOL, (w.HANDLE, w.HANDLE)),
        ("TerminateJobObject", w.BOOL, (w.HANDLE, w.UINT)),
        ("SetInformationJobObject", w.BOOL, (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)),
        ("QueryInformationJobObject", w.BOOL, (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID)),
        ("CreateIoCompletionPort", w.HANDLE, (w.HANDLE, w.HANDLE, _SIZE, w.DWORD)),
        ("GetQueuedCompletionStatus", w.BOOL, (w.HANDLE, w.LPDWORD, ctypes.POINTER(_SIZE), w.LPVOID, w.DWORD)),
        ("PeekNamedPipe", w.BOOL, (w.HANDLE, w.LPVOID, w.DWORD, w.LPDWORD, w.LPDWORD, w.LPDWORD)),
    ):
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    return kernel


def _checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def _validate_name(name):
    if not isinstance(name, str) or not _JOB_NAME.fullmatch(name):
        raise ValueError("Invalid execution Job name")


def job_name(store: Path, run_id: str, token: int) -> str:
    if type(token) is not int:
        raise ValueError("Invalid execution fencing token")
    path = os.path.normcase(str(Path(store).resolve()))
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    name = f"Local\\GlideRca-{digest}-{run_id}-{token}"
    _validate_name(name)
    return name


def _query(kernel, handle, index, info):
    _checked(kernel.QueryInformationJobObject(handle, index, ctypes.byref(info), ctypes.sizeof(info), None))
    return info


def _active(kernel, handle):
    return _query(kernel, handle, _BASIC_ACCOUNTING, _Accounting()).ActiveProcesses


def _stop(kernel, handle):
    if _active(kernel, handle):
        end = time.monotonic() + CLEANUP_SECONDS
        _checked(kernel.TerminateJobObject(handle, 1))
        while _active(kernel, handle):
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("Execution Job is still active")
            time.sleep(min(0.05, left))


def reap(name: str) -> None:
    """Reap a validated stale Job after its owner lost the token and OS lock."""
    _validate_name(name)
    kernel = _kernel()
    handle = kernel.OpenJobObjectW(0x0004 | 0x0008, False, name)  # Query and terminate.
    if not handle:
        if ctypes.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND
            return
        _checked(handle)
    try:
        _stop(kernel, handle)
    finally:
        kernel.CloseHandle(handle)


class WindowsJob:
    def __init__(self, name):
        _validate_name(name)
        self.kernel = _kernel()
        ctypes.set_last_error(0)
        self.handle = _checked(self.kernel.CreateJobObjectW(None, name))
        self.port = None
        try:
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                raise FileExistsError("Execution Job name already in use")
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x0200 | 0x2000  # Job memory and kill-on-close.
            limits.JobMemoryLimit = MEMORY_LIMIT
            self._set(_EXTENDED_LIMITS, limits)
            self.port = _checked(self.kernel.CreateIoCompletionPort(w.HANDLE(-1), None, 0, 1))
            self._set(_COMPLETION_PORT, _Port(1, self.port))
        except BaseException:
            self.close()
            raise

    def _set(self, index, info):
        _checked(self.kernel.SetInformationJobObject(self.handle, index, ctypes.byref(info), ctypes.sizeof(info)))

    def attach(self, process):
        # Popen owns the native handle, which identifies the exact process even after PID reuse.
        _checked(self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)))

    def stop(self):
        _stop(self.kernel, self.handle)

    def active(self):
        return _active(self.kernel, self.handle)

    def peak_bytes(self):
        return _query(self.kernel, self.handle, _EXTENDED_LIMITS, _ExtendedLimits()).PeakJobMemoryUsed

    def memory_limit_reached(self):
        message, key, pointer = w.DWORD(), _SIZE(), w.LPVOID()
        while self.kernel.GetQueuedCompletionStatus(
            self.port, ctypes.byref(message), ctypes.byref(key), ctypes.byref(pointer), 0
        ):
            if message.value in _JOB_MEMORY_MESSAGES:
                return True
        if ctypes.get_last_error() != 258:  # WAIT_TIMEOUT
            raise ctypes.WinError(ctypes.get_last_error())
        return False

    def close(self):
        self.kernel.CloseHandle(self.handle)
        if self.port:
            self.kernel.CloseHandle(self.port)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def await_start(fd: int) -> bool:
    import msvcrt

    end = time.monotonic() + 5
    kernel = _kernel()
    handle = msvcrt.get_osfhandle(fd)
    available = w.DWORD()
    while time.monotonic() < end:
        if not kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
            return False
        if available.value:
            return os.read(fd, 1) == b"\x01"
        time.sleep(0.025)
    return False
