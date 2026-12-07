"""Read-only Windows process probes shared by runner, watchdog, and health.

An unreadable identity is not a missing process. Never log raw command lines.
"""
from __future__ import annotations

import ctypes as C
import json
import ntpath
import os
import subprocess
import sys
from contextlib import contextmanager
from ctypes import wintypes as W
from datetime import datetime, timezone
from functools import cache
from hashlib import sha256
from typing import NamedTuple

try:
    import psutil
except ImportError:
    psutil = None

PYTHON = {"python.exe", "pythonw.exe", ntpath.basename(sys.executable).lower()}
CLAUDE = {"claude.exe", "node.exe"}
FRESH_HEARTBEAT = 180
HANDOFF_WINDOW = 300
WAIT_TIMEOUT = 258


class Process(NamedTuple):
    pid: int
    parent: int
    image: str


@cache
def win(dll, name, result, *args):
    fn = getattr(C.WinDLL(dll, use_last_error=True), name)
    fn.restype, fn.argtypes = result, args
    return fn


def kernel(name, result, *args):
    return win("kernel32", name, result, *args)


def close(handle):
    kernel("CloseHandle", W.BOOL, W.HANDLE)(handle)


def process_id(value):
    return value if type(value) is int and 0 < value <= 0xFFFFFFFF else None


def alive(pid: int) -> bool | None:
    """True if alive, False if gone, None if the kernel won't tell us."""
    if not process_id(pid):
        return None
    handle = kernel("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)(0x100000, False, pid)
    if not handle:
        return False if C.get_last_error() == 87 else None  # ERROR_INVALID_PARAMETER
    try:
        result = kernel("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)(handle, 0)
        return {0: False, WAIT_TIMEOUT: True}.get(result)
    finally:
        close(handle)


class ProcessEntry(C.Structure):
    _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD),
                ("heap", C.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
                ("parent", W.DWORD), ("priority", W.LONG), ("flags", W.DWORD),
                ("exe", W.WCHAR * 260)]


def snapshot() -> dict[int, Process]:
    handle = kernel("CreateToolhelp32Snapshot", W.HANDLE, W.DWORD, W.DWORD)(2, 0)
    if handle == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        entry = ProcessEntry(size=C.sizeof(ProcessEntry))
        first = kernel("Process32FirstW", W.BOOL, W.HANDLE, C.POINTER(ProcessEntry))
        step = kernel("Process32NextW", W.BOOL, W.HANDLE, C.POINTER(ProcessEntry))
        if not first(handle, C.byref(entry)):
            raise C.WinError(C.get_last_error())
        table = {}
        while True:
            table[entry.pid] = Process(entry.pid, entry.parent, entry.exe.lower())
            if not step(handle, C.byref(entry)):
                if C.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise C.WinError(C.get_last_error())
                return table
    finally:
        close(handle)


def split_windows(command):
    n = C.c_int()
    ptr = win("shell32", "CommandLineToArgvW", C.POINTER(W.LPWSTR), W.LPCWSTR,
              C.POINTER(C.c_int))(command, C.byref(n))
    if not ptr:
        raise C.WinError(C.get_last_error())
    try:
        return ptr[:n.value]
    finally:
        kernel("LocalFree", W.HANDLE, W.HANDLE)(C.cast(ptr, W.HANDLE))


def cim_arguments(pids):
    query = " OR ".join(f"ProcessId={pid}" for pid in sorted(pids))
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              f"Get-CimInstance Win32_Process -Filter '{query}' -ErrorAction Stop | "
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                         capture_output=True, check=True, timeout=3, encoding="utf-8", errors="replace",
                         creationflags=subprocess.CREATE_NO_WINDOW).stdout
    rows = json.loads(out) if out.strip() else []
    if isinstance(rows, dict):
        rows = [rows]
    return {row["ProcessId"]: split_windows(row["CommandLine"]) for row in rows
            if row.get("CommandLine", "") and row["CommandLine"].strip()}


def arguments(pids):
    result = {}
    if psutil is not None:
        for pid in pids:
            try:
                argv = psutil.Process(pid).cmdline()
                if argv:
                    result[pid] = argv
            except (psutil.Error, OSError):
                pass
    for _ in range(2):
        missing = {pid for pid in pids - result.keys() if alive(pid) is not False}
        if not missing:
            break
        try:
            result.update(cim_arguments(missing))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
            pass  # An omitted row, empty output or timeout leaves identity unknown.
    return result


def same_path(value, target, pid):
    if not ntpath.isabs(value):
        if ntpath.basename(value).casefold() != target.name.casefold():
            return False
        if psutil is None:
            return None
        try:
            value = ntpath.join(psutil.Process(pid).cwd(), value)
        except (psutil.Error, OSError):
            return None
    return ntpath.normcase(ntpath.normpath(value)) == ntpath.normcase(str(target))


def scan(here, role, *, watch=(), exclude=()) -> tuple[dict[int, Process], set[int]]:
    """Return verified matches and PIDs that could not be ruled out."""
    table = snapshot()
    candidates = {pid for pid, proc in table.items()
                  if proc.image in (PYTHON if role == "runner" else CLAUDE) and pid not in exclude}
    # A watched PID present with a different image is verifiably not the target.
    # A PID absent from this snapshot but still alive may have appeared mid-probe.
    unknown = {pid for pid in watch if process_id(pid) and pid not in table
               and pid not in exclude and alive(pid) is not False}
    argv = arguments(candidates)
    matches = {}
    for pid in sorted(candidates):
        running = alive(pid)
        if running is False:
            continue
        args = argv.get(pid)
        if not args:
            unknown.add(pid)
            continue
        args = args[1:]
        if role == "runner":
            if args[:1] == ["-u"]:
                args = args[1:]
            path = args[0] if len(args) == 1 else None
            target = here / "run.py"
        else:
            flag = "--append-system-prompt-file"
            i = args.index(flag) + 1 if "-p" in args and flag in args else len(args)
            path = args[i] if i < len(args) else None
            target = here / "PRINCIPAL.md"
        if path is not None:
            same = same_path(path, target, pid)
            if same and running is True:
                matches[pid] = table[pid]
            elif same is not False:
                unknown.add(pid)
    return matches, unknown


def read_state(path):
    """An absent file differs from an existing but unreadable one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def heartbeat_age(rt, *, now=None):
    try:
        hb = datetime.strptime(rt["heartbeat"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return ((now or datetime.now(timezone.utc)) - hb).total_seconds()
    except (KeyError, ValueError, TypeError):
        return None


@contextmanager
def startup_gate(here, timeout_ms=15000):
    """Serialize the watchdog's check/spawn and the runner's check/lock write."""
    key = sha256(os.path.normcase(str(here)).encode()).hexdigest()
    handle = kernel("CreateMutexW", W.HANDLE, W.LPVOID, W.BOOL, W.LPCWSTR)(
        None, False, "Global\\Autarch-start-" + key)
    if not handle:
        raise C.WinError(C.get_last_error())
    owned = False
    try:
        status = kernel("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)(handle, timeout_ms)
        owned = status in (0, 0x80)  # acquired, including recovery after an abandoned mutex
        if not owned and status != WAIT_TIMEOUT:
            raise C.WinError(C.get_last_error())
        yield owned
    finally:
        if owned:
            kernel("ReleaseMutex", W.BOOL, W.HANDLE)(handle)
        close(handle)
