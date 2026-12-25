"""What a process runs, and whether it still does.

mycmux names the process of a seat (status --session, view.process) and goes on naming it for a
while after it ended. Asking the system tells at once, and tells one run of a CLI from the next.
"""
from __future__ import annotations

import calendar
import ctypes
import ntpath
import os
import posixpath
import subprocess
import time

_QUERY_LIMITED = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_COMMAND_LINE = 60  # ProcessCommandLineInformation, Windows 8.1 and later
_STILL_ACTIVE = 259
_NO_SUCH_PROCESS = 87  # ERROR_INVALID_PARAMETER: what OpenProcess says for an id nobody has
_EPOCH = 11_644_473_600  # seconds from 1601, where Windows begins to count, to 1970


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("room", ctypes.c_ushort), ("text", ctypes.c_void_p)]


def _split(command: str) -> list[str]:
    """As Windows hands a command line to the program."""
    shell, kernel = ctypes.WinDLL("shell32"), ctypes.WinDLL("kernel32")
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    found = shell.CommandLineToArgvW(ctypes.c_wchar_p(command), ctypes.byref(count))
    if not found:
        return []
    try:
        return [found[n] for n in range(count.value)]
    finally:
        kernel.LocalFree(ctypes.cast(found, ctypes.c_void_p))


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    return kernel


def _opened(kernel, pid: int) -> ctypes.c_void_p | None:
    handle = kernel.OpenProcess(ctypes.c_ulong(_QUERY_LIMITED), False, ctypes.c_ulong(pid))
    return ctypes.c_void_p(handle) if handle else None


def _second(kernel, handle: ctypes.c_void_p) -> int | None:
    """When the process started, as mycmux counts it."""
    started, *others = [ctypes.c_ulonglong() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, ctypes.byref(started), *map(ctypes.byref, others)):
        return None
    return started.value // 10_000_000 - _EPOCH


def started_in(second: int) -> list[int]:
    """The processes that started in this second since 1970, of those we may look at."""
    if os.name != "nt":
        return []
    kernel, found = _kernel(), []
    ids, size = (ctypes.c_ulong * 16384)(), ctypes.c_ulong()
    if not kernel.K32EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(size)):
        return []
    for pid in ids[:size.value // ctypes.sizeof(ctypes.c_ulong)]:
        handle = _opened(kernel, pid)
        if handle is not None:
            if _second(kernel, handle) == second:
                found.append(pid)
            kernel.CloseHandle(handle)
    return found


def name_on_mac(pid: int, second: int) -> str:
    """The name a process goes by on macOS ("claude" for /opt/homebrew/bin/claude).

    Empty once it has ended, when the id belongs to a process that did not start in `second`, or when it cannot be told.
    """
    try:
        said = subprocess.run(["/bin/ps", "-o", "lstart=,comm=", "-p", str(pid)], env={"LC_ALL": "C", "TZ": "UTC"},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=5).stdout
        started = calendar.timegm(time.strptime(said[:24], "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return posixpath.basename(said[24:].strip()) if started == second else ""


def running(pid: int, second: int | None = None) -> tuple[str, list[str]] | None:
    """The program of a process ("codex" for ...\\codex.exe) and its command line, argument by argument.

    ("", []) once it has ended, or when the id belongs to a process that did not start in `second`.
    None when that cannot be told: not Windows, or not ours to look at.
    """
    if os.name != "nt":
        return None
    kernel, native = _kernel(), ctypes.WinDLL("ntdll")
    handle = _opened(kernel, pid)
    if handle is None:
        return ("", []) if ctypes.get_last_error() == _NO_SUCH_PROCESS else None
    try:
        # While anybody holds a handle to it, a process that ended can still be opened.
        code = ctypes.c_ulong()
        if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
            return "", []
        if second is not None and _second(kernel, handle) not in {None, second}:
            return "", []
        path, size = ctypes.create_unicode_buffer(32768), ctypes.c_ulong(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return None
        needed = ctypes.c_ulong()
        native.NtQueryInformationProcess(handle, _COMMAND_LINE, None, 0, ctypes.byref(needed))
        if needed.value < ctypes.sizeof(_UnicodeString):
            return None
        room = ctypes.create_string_buffer(needed.value)
        if native.NtQueryInformationProcess(handle, _COMMAND_LINE, room, needed, ctypes.byref(needed)) != 0:
            return None
        command = _UnicodeString.from_buffer(room)
        if not command.text:
            return None
        # A CLI that was updated while it ran goes on as claude.exe.old.1797616027146.22348.
        return ntpath.basename(path.value).lower().split(".exe")[0], _split(
            ctypes.wstring_at(command.text, command.length // 2))
    finally:
        kernel.CloseHandle(handle)
