"""Hard memory guard for Autarch: Windows Job Objects (ctypes, no new dependency) plus admission by free memory.

Dec 8 2026: a budget-stopped worker's background render (TTS + ffmpeg + python) outlived the worker, drove memory
to 97% and froze Kevin's PC. Since then every worker's process tree, and every command started through
`memguard.py run`, lives in a Job Object:
  * a hard cap on the committed memory of the whole tree (allocations past it fail; nothing else is touched),
  * below-normal CPU priority and low memory priority, so Windows trims Autarch's pages before Kevin's apps,
  * kill-on-close and no breakaway: when the owner ends for any reason (even a hard kill) Windows ends every
    process in the job, and no child can leave it. The owner also ends the job itself and checks it is empty.
Admission keeps guard.min_free_mb free while the owner is present, or guard.min_free_mb_away while away.
Heavy caps are lowered to fit, never below guard.heavy_min_mb. Up to guard.max_heavy jobs share heavy.lock,
with admission budgeting for each running heavy job's remaining growth.
A nested `run --heavy` already in a heavy job shares that job's slot and cap instead of being admitted again.
Kevin rejected a percentage-based killer (Dec 8, 7:33 PM): nothing here kills anything by system memory percent.
A running job ends only by its own cap or its own end. Events go to autarch/state/guard.log (health.py reads it).

  python autarch/memguard.py run [--heavy] [--cap-mb N] [--title TEXT] -- COMMAND [ARGS ...]
  python autarch/memguard.py status

`run` returns the command's exit code (75 = refused: invalid heavy cap, insufficient memory, or admission busy;
130 = interrupted). It prints "memory cap hit" when the job reached its cap.
"""
from __future__ import annotations

import argparse
import ctypes as C
import errno
import json
import msvcrt
import ntpath
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes as W
from pathlib import Path

from clock import fmt_local
import process_guard as processes

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE = HERE / "state"
LOG = STATE / "guard.log"
HEAVY_LOCK = STATE / "heavy.lock"
HEAVY_JOB_ENV = "AUTARCH_HEAVY_JOB"
HEAVY_JOB_PREFIX = "AutarchHeavy-"
REFUSED_EXIT = 75
MB = 1024 * 1024
DEFAULTS = {"min_free_mb": 2048, "min_free_mb_away": 1024, "owner_idle_minutes": 10,
            "light_job_memory_mb": 2048, "worker_job_memory_mb": 5120, "browser_job_memory_mb": 6000,
            "browser_admit_mb": 2500, "heavy_min_mb": 2048,
            "light_admit_mb": 512, "heavy_reserve_max_mb": 1536, "max_heavy": 2, "max_browser": 1}
# A brief line `memguard: light` / `memguard: heavy` (optionally inside <!-- -->) overrides the keyword guess.
MARKER = re.compile(r"^\s*(?:<!--\s*)?memguard:\s*(light|heavy)\b", re.I | re.M)
HEAVY_WORDS = re.compile(r"\b(?:render|renders|rendering|tts|text-to-speech|ffmpeg|blender|kokoro)\b", re.I)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_SUSPENDED = 0x4
BELOW_NORMAL = 0x4000

# Job Object constants (winnt.h)
LIMIT_PRIORITY_CLASS, LIMIT_JOB_MEMORY, LIMIT_KILL_ON_JOB_CLOSE = 0x20, 0x200, 0x2000
LIMIT_BREAKAWAY_OK, LIMIT_SILENT_BREAKAWAY_OK = 0x800, 0x1000   # never set: children must not leave the job
INFO_ACCOUNTING, INFO_PID_LIST, INFO_PORT, INFO_EXTENDED = 1, 3, 7, 9
JOB_OBJECT_QUERY = 0x4
MSG_NEW_PROCESS, MSG_JOB_MEMORY_LIMIT = 6, 10
PROCESS_TERMINATE, PROCESS_SET_INFORMATION, PROCESS_QUERY_LIMITED = 0x1, 0x200, 0x1000
SYNCHRONIZE = 0x100000
MEMORY_PRIORITY_LOW, PROCESS_MEMORY_PRIORITY = 2, 0   # winnt.h: VERY_LOW 1, LOW 2, ... NORMAL 5
ProcessIdentity = tuple[int, float]  # PID and GetProcessTimes creation time


class Refused(Exception):
    """The job may not start now (memory or heavy slot availability). The message says why."""


# ---------------------------------------------------------------------------------------------------- Windows API

class BasicLimit(C.Structure):
    _fields_ = [("PerProcessUserTimeLimit", C.c_int64), ("PerJobUserTimeLimit", C.c_int64), ("LimitFlags", W.DWORD),
                ("MinimumWorkingSetSize", C.c_size_t), ("MaximumWorkingSetSize", C.c_size_t),
                ("ActiveProcessLimit", W.DWORD), ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD),
                ("SchedulingClass", W.DWORD)]


class ExtendedLimit(C.Structure):
    _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", C.c_uint64 * 6), ("ProcessMemoryLimit", C.c_size_t),
                ("JobMemoryLimit", C.c_size_t), ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t)]


class Accounting(C.Structure):
    _fields_ = [("Times", C.c_int64 * 4), ("TotalPageFaultCount", W.DWORD), ("TotalProcesses", W.DWORD),
                ("ActiveProcesses", W.DWORD), ("TotalTerminatedProcesses", W.DWORD)]


class PortInfo(C.Structure):
    _fields_ = [("CompletionKey", C.c_void_p), ("CompletionPort", W.HANDLE)]


class MemoryStatus(C.Structure):
    _fields_ = [("dwLength", W.DWORD), ("dwMemoryLoad", W.DWORD), ("ullTotalPhys", C.c_uint64),
                ("ullAvailPhys", C.c_uint64), ("ullTotalPageFile", C.c_uint64), ("ullAvailPageFile", C.c_uint64),
                ("ullTotalVirtual", C.c_uint64), ("ullAvailVirtual", C.c_uint64), ("ullAvailExtendedVirtual", C.c_uint64)]


class MemCounters(C.Structure):   # PROCESS_MEMORY_COUNTERS_EX
    _fields_ = [("cb", W.DWORD), ("PageFaultCount", W.DWORD)] + [(n, C.c_size_t) for n in (
        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]


class ThreadEntry(C.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ThreadID", W.DWORD), ("th32OwnerProcessID", W.DWORD),
                ("tpBasePri", W.LONG), ("tpDeltaPri", W.LONG), ("dwFlags", W.DWORD)]


_k32 = C.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None


class LastInputInfo(C.Structure):
    _fields_ = [("cbSize", W.UINT), ("dwTime", W.DWORD)]


class WTSSessionPrefix(C.Structure):
    _fields_ = [("session_id", W.DWORD), ("state", C.c_int), ("flags", W.LONG)]


class WTSInfoData(C.Union):
    # Only read the documented prefix of WTSINFOEX_LEVEL1_W. Its LARGE_INTEGERs give the union 8-byte alignment.
    _fields_ = [("session", WTSSessionPrefix), ("_alignment", C.c_int64)]


class WTSInfoPrefix(C.Structure):
    _fields_ = [("level", W.DWORD), ("data", WTSInfoData)]


def _api(name, result, *args, dll=None):
    fn = getattr(_k32 if dll is None else dll, name)
    fn.restype, fn.argtypes = result, args
    return fn


if _k32 is not None:
    _user32 = C.WinDLL("user32", use_last_error=True)
    _wts = C.WinDLL("wtsapi32", use_last_error=True)
    GetTickCount = _api("GetTickCount", W.DWORD)
    GetLastInputInfo = _api("GetLastInputInfo", W.BOOL, C.POINTER(LastInputInfo), dll=_user32)
    WTSQuerySessionInformationW = _api("WTSQuerySessionInformationW", W.BOOL, W.HANDLE, W.DWORD, C.c_int,
                                       C.POINTER(C.c_void_p), C.POINTER(W.DWORD), dll=_wts)
    WTSFreeMemory = _api("WTSFreeMemory", None, C.c_void_p, dll=_wts)
    CreateJobObjectW = _api("CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
    OpenJobObjectW = _api("OpenJobObjectW", W.HANDLE, W.DWORD, W.BOOL, W.LPCWSTR)
    GetCurrentProcess = _api("GetCurrentProcess", W.HANDLE)
    SetInformationJobObject = _api("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    QueryInformationJobObject = _api("QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD,
                                     C.POINTER(W.DWORD))
    AssignProcessToJobObject = _api("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
    IsProcessInJob = _api("IsProcessInJob", W.BOOL, W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))
    TerminateJobObject = _api("TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
    CreateIoCompletionPort = _api("CreateIoCompletionPort", W.HANDLE, W.HANDLE, W.HANDLE, C.c_size_t, W.DWORD)
    GetQueuedCompletionStatus = _api("GetQueuedCompletionStatus", W.BOOL, W.HANDLE, C.POINTER(W.DWORD),
                                     C.POINTER(C.c_size_t), C.POINTER(C.c_void_p), W.DWORD)
    CloseHandle = _api("CloseHandle", W.BOOL, W.HANDLE)
    OpenProcess = _api("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    TerminateProcess = _api("TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
    QueryFullProcessImageNameW = _api("QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR,
                                      C.POINTER(W.DWORD))
    SetProcessInformation = _api("SetProcessInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    GetProcessInformation = _api("GetProcessInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    GetProcessTimes = _api("GetProcessTimes", W.BOOL, W.HANDLE, *[C.POINTER(W.FILETIME)] * 4)
    WaitForSingleObject = _api("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
    GetProcessMemoryInfo = _api("K32GetProcessMemoryInfo", W.BOOL, W.HANDLE, C.POINTER(MemCounters), W.DWORD)
    GlobalMemoryStatusEx = _api("GlobalMemoryStatusEx", W.BOOL, C.POINTER(MemoryStatus))
    CreateToolhelp32Snapshot = _api("CreateToolhelp32Snapshot", W.HANDLE, W.DWORD, W.DWORD)
    Thread32First = _api("Thread32First", W.BOOL, W.HANDLE, C.POINTER(ThreadEntry))
    Thread32Next = _api("Thread32Next", W.BOOL, W.HANDLE, C.POINTER(ThreadEntry))
    OpenThread = _api("OpenThread", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    ResumeThread = _api("ResumeThread", W.DWORD, W.HANDLE)
    GetConsoleProcessList = _api("GetConsoleProcessList", W.DWORD, C.POINTER(W.DWORD), W.DWORD)


def _check(ok, what):
    if not ok:
        raise C.WinError(C.get_last_error(), f"{what} failed")
    return ok


def available_mb() -> int:
    """Available physical memory (`\\Memory\\Available MBytes`), from GlobalMemoryStatusEx."""
    st = MemoryStatus(dwLength=C.sizeof(MemoryStatus))
    _check(GlobalMemoryStatusEx(C.byref(st)), "GlobalMemoryStatusEx")
    available = int(st.ullAvailPhys // MB)
    # A removable file can lower the reading for a live queue drill. It cannot raise real capacity.
    if limit := os.environ.get("AUTARCH_AVAILABLE_MB_FILE"):
        try:
            return min(available, max(0, int(Path(limit).read_text(encoding="ascii").strip())))
        except FileNotFoundError:
            pass
    return available


def _with_process(pid: int, access: int, fn):
    h = OpenProcess(access, False, pid)
    if not h:
        return None
    try:
        return fn(h)
    finally:
        CloseHandle(h)


def set_low_priority(handle) -> bool:
    """Low memory priority for one process (its pages are trimmed before normal ones). CPU priority is the job's."""
    info = C.c_ulong(MEMORY_PRIORITY_LOW)
    return bool(SetProcessInformation(handle, PROCESS_MEMORY_PRIORITY, C.byref(info), C.sizeof(info)))


def memory_priority(pid: int) -> int | None:
    def read(h):
        info = C.c_ulong(0)
        ok = GetProcessInformation(h, PROCESS_MEMORY_PRIORITY, C.byref(info), C.sizeof(info))
        return info.value if ok else None
    return _with_process(pid, PROCESS_QUERY_LIMITED, read)


def _created_at(handle) -> float | None:
    t = [W.FILETIME() for _ in range(4)]
    if not GetProcessTimes(handle, *[C.byref(x) for x in t]):
        return None
    return ((t[0].dwHighDateTime << 32 | t[0].dwLowDateTime) - 11644473600 * 10**7) / 1e7   # FILETIME epoch (1601) to Unix seconds


def created_at(pid: int) -> float | None:
    """Process creation time (epoch seconds), or None if it cannot be read."""
    return _with_process(pid, PROCESS_QUERY_LIMITED, _created_at)


def _live_birth(handle) -> float | None:
    born = _created_at(handle)
    return born if WaitForSingleObject(handle, 0) == processes.WAIT_TIMEOUT else None


def live_birth(pid: int) -> float | None:
    """The current instance's birth time, only if the same handle proves it is alive."""
    return _with_process(pid, PROCESS_QUERY_LIMITED | SYNCHRONIZE, _live_birth)


def private_mb(pid: int) -> float:
    def read(h):
        m = MemCounters(cb=C.sizeof(MemCounters))
        return m.PrivateUsage / MB if GetProcessMemoryInfo(h, C.byref(m), m.cb) else 0.0
    return _with_process(pid, PROCESS_QUERY_LIMITED, read) or 0.0


def _image(handle) -> str:
    path = C.create_unicode_buffer(32768)
    n = W.DWORD(len(path))
    if QueryFullProcessImageNameW(handle, 0, path, C.byref(n)):
        return ntpath.basename(path.value).lower()
    return ""


def _in_any_job(handle) -> bool | None:
    member = W.BOOL()
    return bool(member.value) if IsProcessInJob(handle, None, C.byref(member)) else None


def in_any_job(pid: int, born: float) -> bool | None:
    return _with_process(pid, PROCESS_QUERY_LIMITED,
                         lambda h: _in_any_job(h) if _created_at(h) == born else None)


def kill_pid(pid: int, born: float, image: str, authorized) -> bool:
    # Recheck identity and job membership on the very handle used to terminate.
    return bool(_with_process(pid, PROCESS_TERMINATE | PROCESS_QUERY_LIMITED | SYNCHRONIZE,
                              lambda h: _live_birth(h) == born and _image(h) == image
                              and authorized() and _in_any_job(h) is False and TerminateProcess(h, 1)))


def resume_process(pid: int) -> int:
    """Resume every thread of a process created suspended (it has one). Returns how many were resumed."""
    snap = CreateToolhelp32Snapshot(0x4, 0)   # TH32CS_SNAPTHREAD
    if snap == W.HANDLE(-1).value:
        raise C.WinError(C.get_last_error())
    resumed = 0
    try:
        e = ThreadEntry(dwSize=C.sizeof(ThreadEntry))
        ok = Thread32First(snap, C.byref(e))
        while ok:
            if e.th32OwnerProcessID == pid:
                h = OpenThread(0x2, False, e.th32ThreadID)   # THREAD_SUSPEND_RESUME
                if h:
                    try:
                        if ResumeThread(h) != 0xFFFFFFFF:
                            resumed += 1
                    finally:
                        CloseHandle(h)
            ok = Thread32Next(snap, C.byref(e))
    finally:
        CloseHandle(snap)
    return resumed


def has_console() -> bool:
    ids = (W.DWORD * 4)()
    return GetConsoleProcessList(ids, 4) > 0


# ---------------------------------------------------------------------------------------------------- presence, config, log

def idle_seconds() -> float:
    """Seconds since this interactive session's last input. Windows also counts injected SendInput events."""
    if _k32 is None:
        raise OSError("Windows input timing unavailable")
    info = LastInputInfo(C.sizeof(LastInputInfo))
    if not GetLastInputInfo(C.byref(info)):
        raise OSError("GetLastInputInfo failed")
    elapsed = (GetTickCount() - info.dwTime) & 0xffffffff   # both ticks are DWORDs
    if elapsed >= 1 << 31:   # ambiguous: a future input tick can look like weeks of inactivity
        raise OSError("ambiguous last-input tick")
    return elapsed / 1000


def session_locked() -> bool:
    """Use the current interactive session's WTS lock flag, not access to a desktop as a proxy."""
    if _k32 is None:
        raise OSError("Windows session status unavailable")
    buffer, size = C.c_void_p(), W.DWORD()
    # Local server, WTS_CURRENT_SESSION, WTSSessionInfoEx.
    if not WTSQuerySessionInformationW(None, 0xffffffff, 25, C.byref(buffer), C.byref(size)):
        raise OSError("WTS session query failed")
    try:
        if not buffer or size.value < C.sizeof(WTSInfoPrefix):
            raise OSError("missing WTS session information")
        info = WTSInfoPrefix.from_address(buffer.value)
        session = info.data.session
        if info.level != 1 or not session.session_id or session.state != 0 or session.flags not in (0, 1):
            raise OSError("unknown or non-interactive WTS session state")
        return session.flags == 0
    finally:
        WTSFreeMemory(buffer)


def _away_since(idle_minutes: int) -> tuple[float | None, bool]:
    """Return the away timestamp and whether it is estimated from input rather than the idle cutoff."""
    try:
        locked = session_locked()
        idle = idle_seconds()
    except OSError:
        return None, False   # any failed presence probe protects the owner's reserve
    cutoff = max(1, idle_minutes) * 60
    if locked:
        # WTS reports lock state, not when the lock happened. Bound the estimate by the idle cutoff.
        return time.time() - idle + (cutoff if idle >= cutoff else 0), True
    return (time.time() - (idle - cutoff), False) if idle >= cutoff else (None, False)


def owner_present() -> bool:
    return settings()["owner_away_since"] is None

def settings() -> dict:
    """Guard config and one presence snapshot. min_free_mb is the effective floor for this sample."""
    for name in ("config.json", "config.example.json"):
        try:
            cfg = json.loads((HERE / name).read_text(encoding="utf-8")).get("guard") or {}
            break
        except (OSError, ValueError, AttributeError):
            continue
    else:
        cfg = {}
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        try:
            out[k] = int(cfg.get(k, DEFAULTS[k]))
        except (TypeError, ValueError):
            pass
    out["max_heavy"] = max(1, min(out["max_heavy"], HeavyLock.AT // HeavyLock.SIZE))
    out["max_browser"] = max(1, min(out["max_browser"], BrowserLock.AT // BrowserLock.SIZE))
    since, estimated = _away_since(out["owner_idle_minutes"])
    out.update(owner_away_since=since, owner_away_estimated=estimated)
    if since is not None:
        out["min_free_mb"] = max(0, min(out["min_free_mb"], out["min_free_mb_away"]))
    return out


def _owner_recovery(cfg: dict, avail_mb: int) -> str:
    floor = cfg["min_free_mb"]
    if cfg.get("owner_away_since") is None and avail_mb <= floor:
        return f"owner present, admissions paused until available memory is above {floor} MB"
    return ""


def owner_status() -> str:
    cfg = settings()
    since = cfg["owner_away_since"]
    who = "owner present" if since is None else f"owner away since {fmt_local(since, date=True)}"
    if cfg["owner_away_estimated"]:
        who += " (locked, time estimated)"
    avail = available_mb()
    recovery = _owner_recovery(cfg, avail)
    status = f"{who} | {cfg['min_free_mb']} MB floor | {avail} MB available"
    return f"{status} | {recovery.removeprefix('owner present, ')}" if recovery else status


def log(event: str, text: str) -> None:
    line = f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {event} {' '.join(str(text).split())}\n"
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except OSError:
        pass


def looks_heavy(*texts: str) -> bool:
    """texts = (title, brief, ...). A `memguard: heavy|light` marker line in any of them decides (heavy wins).
    Otherwise only the TITLE's words count: briefs mention rendering and ffmpeg in passing far too often, which
    queued research jobs behind renders all day on Dec 10. Real media jobs say so in the title or pass --heavy."""
    marks = {m.lower() for t in texts for m in MARKER.findall(t or "")}
    if "heavy" in marks:
        return True
    if "light" in marks:
        return False
    return bool(texts) and bool(HEAVY_WORDS.search(texts[0] or ""))


# ---------------------------------------------------------------------------------------------------- admission

def _check_heavy_cap(cap_mb: int, cfg: dict) -> None:
    minimum = cfg["heavy_min_mb"]
    if cap_mb < minimum:
        raise Refused(f"heavy cap of {cap_mb} MB is below guard.heavy_min_mb ({minimum} MB). "
                      f"Use --cap-mb {minimum} or higher.")


def plan_cap(heavy: bool, avail_mb: int, cfg: dict, cap_mb: int | None = None, reserved_mb: int = 0,
             *, browser: bool = False) -> int:
    """Browser: require startup headroom independent of the cap. Other heavy jobs can shrink to
    fit, and other light jobs only need startup headroom. All keep the owner floor and running
    heavy headroom free."""
    cap = cap_mb or cfg["browser_job_memory_mb" if browser else
                       "worker_job_memory_mb" if heavy else "light_job_memory_mb"]
    if heavy:
        _check_heavy_cap(cap, cfg)
    floor = cfg["min_free_mb"]
    if recovery := _owner_recovery(cfg, avail_mb):
        log("OWNER-HOLD", f"{avail_mb} MB schedulable; {recovery}")
        raise Refused(f"only {avail_mb} MB of memory is available; {recovery}")
    free = avail_mb - reserved_mb
    held = f" ({reserved_mb} MB more is held for running heavy jobs)" if reserved_mb else ""
    if heavy and not browser:
        cap = min(cap, free - floor)
        if cap < cfg["heavy_min_mb"]:
            raise Refused(f"only {avail_mb} MB of memory is available{held}; a heavy job needs at least "
                          f"{cfg['heavy_min_mb'] + floor} MB ({cfg['heavy_min_mb']} MB cap + {floor} MB kept free "
                          "for Kevin). Wait for memory to free up.")
        return cap
    # The cap is a kill ceiling, not a reservation.
    need = cfg["browser_admit_mb"] if browser else min(cap, cfg.get("light_admit_mb", cap))
    budget = "browser headroom" if browser else "headroom"
    if free - need < floor:
        raise Refused(f"only {avail_mb} MB of memory is available{held}; this job needs {need + floor} MB "
                      f"({need} MB {budget} + {floor} MB kept free for Kevin). Wait for memory to free up.")
    return cap


class _SlotLock:
    """One OS byte-range lock per slot. A crashed holder cannot keep its slot locked.

    Slot i uses lock byte AT+i and a separate metadata record at SIZE*i.
    """
    AT, SIZE = 1 << 20, 1024

    def __init__(self, path: Path, slots: int):
        self.path, self.slots = path, slots
        self.f, self.slot = None, None
        self.info: dict = {}

    @classmethod
    def _try_slot(cls, f, slot: int) -> bool:
        f.seek(cls.AT + slot)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            return False

    def acquire(self, info: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Open or create without truncating, including if two processes see a missing file.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_BINARY)
        f = os.fdopen(fd, "r+b", buffering=0)
        try:
            for slot in range(self.slots):
                if self._try_slot(f, slot):
                    self.f, self.slot, self.info = f, slot, {}
                    self.update(**info)
                    return
            raise Refused(self.full_reason())
        finally:
            if self.f is None:
                f.close()

    def update(self, **fields) -> None:
        if self.f is None:
            return
        self.info.update(fields)
        data = json.dumps(self.info, ensure_ascii=False).encode("utf-8", "replace")
        if len(data) > self.SIZE:
            # A long escaped title must not truncate the cap or invalidate the record.
            data = json.dumps(dict(self.info, title="<title too long>")).encode("ascii")
        try:
            self.f.seek(self.slot * self.SIZE)
            self.f.write(data.ljust(self.SIZE))
        except OSError:
            pass   # a locked slot without readable details still reserves headroom

    def release(self) -> None:
        if self.f is not None:
            try:
                self.f.seek(self.slot * self.SIZE)
                self.f.write(b" " * self.SIZE)
            except OSError:
                pass
            finally:
                try:
                    self.f.seek(self.AT + self.slot)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                finally:
                    self.f.close()
                    self.f, self.slot = None, None

    @classmethod
    def holders(cls, path: Path, slots: int) -> dict[int, dict]:
        """Occupied slots (zero-based) and their details. An unreadable occupied slot maps to {}."""
        try:
            f = path.open("r+b", buffering=0)
        except FileNotFoundError:
            return {}
        holders = {}
        with f:
            for slot in range(slots):
                if cls._try_slot(f, slot):
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    continue   # any leftover record came from a released or crashed holder
                f.seek(slot * cls.SIZE)
                try:
                    info = json.loads(f.read(cls.SIZE).strip() or b"null")
                    pid, born = int(info["pid"]), float(info["born"])
                    actual = created_at(pid)
                    holders[slot] = info if actual is not None and abs(actual - born) < 1 else {}
                except (OSError, ValueError, TypeError, KeyError):
                    holders[slot] = {}
        return holders


class HeavyLock(_SlotLock):
    """Keep the existing heavy.lock layout, so jobs running under older guards still count."""

    def __init__(self, path: Path | None = None, *, max_heavy: int | None = None):
        self.max_heavy = settings()["max_heavy"] if max_heavy is None else max_heavy
        super().__init__(path or HEAVY_LOCK, self.max_heavy)

    @classmethod
    def holder(cls, path: Path | None = None, *, max_heavy: int | None = None) -> dict[int, dict]:
        return cls.holders(path or HEAVY_LOCK, settings()["max_heavy"] if max_heavy is None else max_heavy)

    def full_reason(self) -> str:
        return f"waiting for a heavy slot ({self.slots}/{self.slots} in use)"


class BrowserLock(_SlotLock):
    """Schedule Autarch's dedicated browser independently of heavy memory slots."""

    def __init__(self, state: Path, slots: int):
        super().__init__(state / "browser.lock", slots)

    @classmethod
    def holder(cls, state: Path, slots: int) -> dict[int, dict]:
        return cls.holders(state / "browser.lock", slots)

    @staticmethod
    def names(holders: dict[int, dict]) -> str:
        return ", ".join(" ".join((h.get("title") or "an unknown worker").split()) for h in holders.values())

    def full_reason(self) -> str:
        return self.wait_reason(self.holders(self.path, self.slots))

    @classmethod
    def wait_reason(cls, holders: dict[int, dict]) -> str:
        return f"waiting for the browser (in use by {cls.names(holders) or 'another worker'})"


def reserved_mb(cfg: dict | None = None, holders: dict[int, dict] | None = None) -> int:
    """Sum unused heavy headroom, capped separately for each occupied slot."""
    cfg = settings() if cfg is None else cfg
    if holders is None:
        holders = HeavyLock.holder(max_heavy=cfg["max_heavy"])
    limit = max(0, cfg.get("heavy_reserve_max_mb", DEFAULTS["heavy_reserve_max_mb"]))
    total = 0
    for h in holders.values():
        try:
            total += min(limit, max(0, int(h["cap_mb"]) - int(h.get("used_mb", 0))))
        except (KeyError, TypeError, ValueError):
            total += limit   # starter or unreadable holder: budget conservatively
    return total


# ---------------------------------------------------------------------------------------------------- the job

def in_heavy_job() -> bool:
    """Check the actual Job Object, not just an environment marker that can escape via WMI."""
    name = os.environ.get(HEAVY_JOB_ENV, "")
    if not re.fullmatch(HEAVY_JOB_PREFIX + r"[0-9a-f]{32}", name):
        return False
    handle = OpenJobObjectW(JOB_OBJECT_QUERY, False, name)
    if not handle:
        return False
    try:
        member = W.BOOL()
        return bool(IsProcessInJob(GetCurrentProcess(), handle, C.byref(member)) and member.value)
    finally:
        CloseHandle(handle)

def command_label(image: str, argv: list[str]) -> str:
    """A command line for diagnostics, with all argument values omitted by default.

    Shell bodies, inline code, OAuth URLs and credentials must never reach guard.log.
    Keep known CLI verbs/flags and actual repo script names so launchers are distinguishable.
    """
    safe_words = {"exec", "app-server", "login", "mcp", "authorize", "config", "reconnect", "about",
                  "start", "stop", "--no-browser", "--auth-no-open-browser", "--user-data-dir",
                  "--remote-debugging-port", "-c", "/c", "-command", "-file", "-m", "-b"}
    parts = [image]
    for i, arg in enumerate(argv[1:], 1):
        flag = arg.partition("=")[0].lower()
        script = Path(arg)
        if flag in safe_words and (flag.startswith(("-", "/")) or i <= 2):
            parts.append(flag)
        elif (i <= 4 and script.suffix.lower() in {".py", ".js", ".mjs", ".ps1", ".cmd"}
              and re.fullmatch(r"[\w./\\: -]+", arg)):
            path = Path(os.path.abspath(ROOT / script))
            if path.is_relative_to(ROOT):
                rel = path.relative_to(ROOT)
                if rel.parts[0] in {"autarch", "ops", "ventures"} and "state" not in rel.parts and path.is_file():
                    parts.append(rel.as_posix())
                    continue
            parts.append("<arg>")
        else:
            parts.append("<arg>")
    return subprocess.list2cmdline(parts[:12]) + (" …" if len(parts) > 12 else "")


def observed_command(pid: int) -> str | None:
    # On the job completion port's hot path, don't spawn PowerShell for every process.
    if processes.psutil is not None:
        try:
            proc = processes.psutil.Process(pid)
            return command_label(proc.name(), proc.cmdline())
        except (processes.psutil.Error, OSError, ValueError):
            pass
    return None


class Job:
    """One Job Object: memory cap, below-normal CPU, low memory priority, kill-on-close, no breakaway.
    A watcher thread on the job's completion port sets low memory priority on every new process, records
    process instances that joined (for the orphan sweep) and notes when the cap is hit."""

    def __init__(self, cap_mb: int, label: str = "job", *, owns_heavy_slot: bool = False):
        self.cap_mb, self.label, self.started = int(cap_mb), label, time.time()
        self.seen: dict[ProcessIdentity, str] = {}
        self.cap_hit = False
        self.on_tick = None            # called about every 5 s from the watcher (heavy jobs report their use)
        self._closed = False
        self.heavy_job_name = HEAVY_JOB_PREFIX + uuid.uuid4().hex if owns_heavy_slot else None
        self.handle = _check(CreateJobObjectW(None, self.heavy_job_name), "CreateJobObject")
        self.port = None
        try:
            lim = ExtendedLimit()
            lim.BasicLimitInformation.LimitFlags = LIMIT_JOB_MEMORY | LIMIT_PRIORITY_CLASS | LIMIT_KILL_ON_JOB_CLOSE
            lim.BasicLimitInformation.PriorityClass = BELOW_NORMAL
            lim.JobMemoryLimit = self.cap_mb * MB
            _check(SetInformationJobObject(self.handle, INFO_EXTENDED, C.byref(lim), C.sizeof(lim)), "set job limits")
            self.port = _check(CreateIoCompletionPort(W.HANDLE(-1).value, None, 0, 1), "CreateIoCompletionPort")
            port = PortInfo(CompletionKey=self.handle, CompletionPort=self.port)
            _check(SetInformationJobObject(self.handle, INFO_PORT, C.byref(port), C.sizeof(port)), "job port")
        except OSError:
            if self.port:
                CloseHandle(self.port)
            CloseHandle(self.handle)
            raise
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()

    def limits(self) -> ExtendedLimit:
        lim = ExtendedLimit()
        _check(QueryInformationJobObject(self.handle, INFO_EXTENDED, C.byref(lim), C.sizeof(lim), None), "query job")
        return lim

    def _watch(self) -> None:
        msg, key, ov = W.DWORD(), C.c_size_t(), C.c_void_p()
        tick = time.time()
        while not self._closed:
            if GetQueuedCompletionStatus(self.port, C.byref(msg), C.byref(key), C.byref(ov), 500):
                pid = ov.value or 0
                if msg.value == MSG_NEW_PROCESS and pid:
                    born = _with_process(pid, PROCESS_QUERY_LIMITED, self._member_birth)
                    if born is not None:
                        identity = pid, born
                        self.seen.setdefault(identity, "")
                        _with_process(pid, PROCESS_QUERY_LIMITED | PROCESS_SET_INFORMATION,
                                      lambda h: self._member_birth(h) == born and set_low_priority(h))
                        if not self.seen[identity] and (command := observed_command(pid)) and created_at(pid) == born:
                            self.seen[identity] = command
                elif msg.value == MSG_JOB_MEMORY_LIMIT and not self.cap_hit:
                    self.cap_hit = True
                    log("CAP-HIT", f"{self.label}: the job reached its {self.cap_mb} MB memory cap "
                                   "(allocations past it fail)")
            if self.on_tick and time.time() - tick >= 5 and not self._closed:
                tick = time.time()
                try:
                    self.on_tick(self)
                except Exception:
                    pass

    def _member_birth(self, handle) -> float | None:
        # A completion message may outlive the process it describes. Don't claim a recycled PID.
        member = W.BOOL()
        if IsProcessInJob(handle, self.handle, C.byref(member)) and member.value:
            return _created_at(handle)
        return None

    def add(self, handle, pid: int) -> float | None:
        _check(AssignProcessToJobObject(self.handle, handle), "AssignProcessToJobObject")
        born = _created_at(handle)
        if born is not None:
            self.seen.setdefault((pid, born), "")
        set_low_priority(handle)
        return born

    def spawn(self, cmd, **kw) -> subprocess.Popen:
        """Popen the command suspended, put it in the job, then let it run: it cannot start anything outside
        the job first. If it cannot be put in the job it is killed and the error raised (fail closed).
        The cap counts committed memory, and numpy's OpenBLAS commits ~30 MB per CPU thread at import (~630 MB
        per python process on this 20-thread laptop, measured Dec 8; ~90 MB at 2 threads), so the job's
        environment gets OPENBLAS_NUM_THREADS=2 unless the caller set it."""
        env = dict(os.environ if kw.get("env") is None else kw["env"])
        # Keep the marker tied to the slot owner's tree, even with an explicit child environment.
        env = {k: v for k, v in env.items() if k.upper() != HEAVY_JOB_ENV}
        if heavy_job := self.heavy_job_name or os.environ.get(HEAVY_JOB_ENV):
            env[HEAVY_JOB_ENV] = heavy_job
        if not any(k.upper() == "OPENBLAS_NUM_THREADS" for k in env):
            env["OPENBLAS_NUM_THREADS"] = "2"
        kw["env"] = env
        proc = subprocess.Popen(cmd, creationflags=kw.pop("creationflags", NO_WINDOW) | CREATE_SUSPENDED, **kw)
        try:
            born = self.add(int(proc._handle), proc.pid)
            if born is not None and isinstance(cmd, (list, tuple)) and cmd:
                argv = list(map(os.fsdecode, cmd))
                self.seen[proc.pid, born] = command_label(ntpath.basename(argv[0]), argv)
            if resume_process(proc.pid) < 1:
                raise OSError("could not resume the guarded process")
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        return proc

    def pids(self) -> list[int]:
        """PIDs in the job now (JOBOBJECT_BASIC_PROCESS_ID_LIST: two DWORD counts, then ULONG_PTR ids)."""
        n = 4096
        buf = C.create_string_buffer(8 + n * C.sizeof(C.c_size_t))
        if not QueryInformationJobObject(self.handle, INFO_PID_LIST, buf, C.sizeof(buf), None):
            return []
        count = min(W.DWORD.from_buffer(buf, 4).value, n)
        return [int(x) for x in (C.c_size_t * count).from_buffer(buf, 8)]

    def active(self) -> int:
        acc = Accounting()
        _check(QueryInformationJobObject(self.handle, INFO_ACCOUNTING, C.byref(acc), C.sizeof(acc), None), "job count")
        return acc.ActiveProcesses

    def used_mb(self) -> int:
        return int(sum(private_mb(p) for p in self.pids()))

    def peak_mb(self) -> int:
        return int(self.limits().PeakJobMemoryUsed // MB)

    def terminate(self, wait: float = 15.0) -> list[int]:
        """End every process in the job and wait until it is empty. Returns PIDs still in it (should be none)."""
        TerminateJobObject(self.handle, 1)
        end = time.time() + wait
        while self.active() and time.time() < end:
            time.sleep(0.1)
        return self.pids() if self.active() else []

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._watcher.join(2)
            CloseHandle(self.port)
            CloseHandle(self.handle)   # kill-on-close: anything still in the job ends here at the latest


def admit(label: str, *, heavy: bool, cap_mb: int | None = None, avail: int | None = None,
          browser: bool = False) -> tuple[Job, HeavyLock | None]:
    """Admission, then a fresh job. Take a heavy slot before budgeting for the other holders.
    Raises Refused with the reason; every admission and refusal is logged."""
    cfg = settings()
    lock = None
    try:
        if heavy:
            lock = HeavyLock(max_heavy=cfg["max_heavy"])
            lock.acquire({"pid": os.getpid(), "born": created_at(os.getpid()), "title": label[:200],
                          "started": time.time()})
        avail = available_mb() if avail is None else avail
        holders = HeavyLock.holder(max_heavy=cfg["max_heavy"])
        if lock:
            holders.pop(lock.slot, None)   # do not reserve headroom for the job being planned
        held = reserved_mb(cfg, holders)
        cap = plan_cap(heavy, avail, cfg, cap_mb, held, browser=browser)
        job = Job(cap, label, owns_heavy_slot=lock is not None)
    except Refused as e:
        if lock:
            lock.release()
        log("REFUSE", f"{label} ({'heavy' if heavy else 'light'}): {e}")
        raise
    except BaseException:
        if lock:
            lock.release()
        raise
    if lock:
        lock.update(cap_mb=cap, used_mb=0)
        job.on_tick = lambda j: lock.update(used_mb=j.used_mb())
    log("ADMIT", f"{label} ({'heavy' if heavy else 'light'}): cap {cap} MB, {avail} MB available"
                 + (f", {held} MB held for running heavy jobs" if held else ""))
    return job, lock


def autarch_edge(argv: list[str]) -> bool:
    """Require the explicit, dedicated Playwright profile. Unknown or ambiguous means hands off."""
    profile = Path.home() / ".autarch-secrets" / "edge-profile"
    normalize = lambda p: ntpath.normcase(ntpath.normpath(p))
    spellings = {normalize(str(profile))}
    try:
        spellings.add(normalize(str(profile.resolve(strict=True))))  # the junction's physical path
    except OSError:
        pass
    switches = []
    for arg in argv[1:]:
        if arg == "--":
            break
        flag, eq, value = arg.partition("=")
        if flag.lower() in ("--user-data-dir", "-user-data-dir", "/user-data-dir"):
            switches.append((flag, eq, value))
    # Match the exact switch syntax used by ops/browser/autarch_browser.py. Do not
    # treat a separate positional argument as a profile Chromium necessarily used.
    return (len(switches) == 1 and switches[0][:2] == ("--user-data-dir", "=")
            and normalize(switches[0][2]) in spellings)


def _worker_protection(workers: Path, identity: ProcessIdentity) -> str:
    pid, born = identity
    try:
        for path in workers.iterdir():
            if path.suffix.lower() != ".json":
                continue
            row = processes.read_state(path)
            if row is None:
                return "worker registry unreadable"
            if row and not processes.process_id(row.get("pid")):
                return "worker registry identity unreadable"
            if row.get("pid") == pid:
                worker_born = row.get("born")
                if type(worker_born) not in (float, int) or not worker_born > 0 or worker_born == born:
                    return "registered worker or unverified worker identity"
    except FileNotFoundError:
        pass  # No registry directory yet (e.g. standalone memguard).
    except OSError:
        return "worker registry unreadable"
    return ""


def _autarch_launcher(argv: list[str]) -> bool:
    names = {"worker.py", "run.py"}
    return (any(ntpath.basename(arg).lower() in names for arg in argv)
            or any(flag == "-m" and module.lower() in {"worker", "run", "autarch.worker", "autarch.run"}
                   for flag, module in zip(argv, argv[1:])))


def sweep_orphans(seen: dict[ProcessIdentity, str], label: str, workers: Path) -> list[tuple[int, str]]:
    """End escaped descendants only while their full chain to this job is still verifiable."""
    commands = dict(seen)
    parent_pids = {pid for pid, _ in commands}
    if not parent_pids:
        return []
    table = processes.snapshot()
    # PID-only links only nominate candidates. A process is admitted to the chain
    # below only after both ends of its link have been identified by birth.
    chains: dict[ProcessIdentity, tuple[ProcessIdentity, ...]] = {identity: () for identity in commands}
    checked: set[ProcessIdentity] = set(chains)
    planned = []
    for _ in range(8):
        found = []
        for p in table.values():
            if p.parent not in parent_pids:
                continue
            born = live_birth(p.pid)
            if born is None:
                log("SUSPECT", f"{label}: pid={p.pid} parent_pid={p.parent} (candidate not verifiably live)")
                continue
            identity = p.pid, born
            if identity not in checked:
                found.append((p, identity))
        if not found:
            break
        arguments = processes.arguments({p.pid for p, _ in found})
        next_parents = set()
        for p, identity in found:
            checked.add(identity)
            args = arguments.get(p.pid, [])
            command = command_label(p.image, args) if args else f"{p.image} <command unavailable>"
            parent = p.parent, live_birth(p.parent)
            detail = (f"{label}: pid={p.pid} parent_pid={p.parent} "
                      f"parent_command={commands.get(parent) or '<unavailable>'} command={command}")
            if parent not in chains or identity[1] <= parent[1]:
                log("SUSPECT", f"{detail} (parent instance, liveness or creation order not verified)")
                continue
            if p.image == "msedge.exe" and not autarch_edge(args):
                log("ORPHAN-PROTECTED", f"{detail} (not verified as Autarch Edge)")
                continue
            reason = _worker_protection(workers, identity)
            if not reason and not args:
                reason = "command unavailable"
            if not reason and _autarch_launcher(args):
                reason = "Autarch worker or runner not observed in this job"
            if not reason and in_any_job(*identity) is not False:
                reason = "in a Job Object or membership not verified"
            if reason:
                log("SUSPECT", f"{detail} ({reason})")
                continue
            chain = chains[parent] + (parent,)
            planned.append((p, identity, chain, detail))
            chains[identity] = chain
            commands[identity] = command
            next_parents.add(p.pid)
        parent_pids = next_parents
    if not planned:
        return []

    # Bind each parent link from the PID-only snapshot to the measured process
    # instance, even if a candidate recycled its PID before the first birth probe.
    current = processes.snapshot()
    killed: list[tuple[int, str]] = []
    for p, identity, chain, detail in reversed(planned):
        # Kill leaves first so we never use an exited process as evidence for its children.
        def authorized():
            return (not _worker_protection(workers, identity)
                    and all(live_birth(pid) == born for pid, born in chain))

        if (current.get(p.pid) == p
                and all(current.get(pid) == table[pid] for pid, _ in chain[1:])
                and kill_pid(*identity, p.image, authorized)):
            killed.append((p.pid, p.image))
            log("ORPHAN-KILL", detail)
        else:
            log("SUSPECT", f"{detail} (final process, ancestry, registry or Job Object check did not authorize cleanup)")
    return killed


def finish(job: Job, lock: HeavyLock | None = None, *, workers: Path | None = None) -> dict:
    """End a guarded job for good: note what was still running, close Autarch's Edge gracefully if the job
    started it, sweep for verified escapes while their parents can still be checked, then terminate the job,
    check it is empty, log, and release the heavy lock.
    Returns {cap_hit, peak_mb, cap_mb, leftovers, stuck, orphans, note}."""
    out = {"cap_mb": job.cap_mb, "cap_hit": False, "peak_mb": 0, "leftovers": [], "stuck": [], "orphans": []}
    try:
        try:
            table = processes.snapshot()
            rows = [(p, table[p].image if p in table else "?") for p in job.pids()]
        except OSError:
            rows = [(p, "?") for p in job.pids()]
        out["leftovers"] = [r for r in rows if r[1] != "conhost.exe"]   # a console host is not work left running
        if any(name == "msedge.exe" for _, name in out["leftovers"]):
            stop_browser()   # a hard kill leaves ghost windows in Alt+Tab; ask Edge to close first
        try:
            out["orphans"] = sweep_orphans(job.seen, job.label, STATE / "workers" if workers is None else workers)
        except OSError as e:
            log("ERROR", f"{job.label}: orphan sweep failed: {e}")
        out["stuck"] = job.terminate()
        try:
            out["peak_mb"] = job.peak_mb()
        except OSError:
            pass
        out["cap_hit"] = job.cap_hit or out["peak_mb"] >= job.cap_mb * 0.98
    finally:
        job.close()
        if lock:
            lock.release()
    names = lambda rows: ", ".join(sorted({n for _, n in rows}))[:200]
    notes = []
    if out["cap_hit"]:
        if not job.cap_hit:
            log("CAP-HIT", f"{job.label}: peak {out['peak_mb']} MB of its {job.cap_mb} MB cap")
        notes.append(f"memory cap hit: the job reached its {job.cap_mb} MB cap (peak {out['peak_mb']} MB), "
                     "so allocations past it failed")
    if out["leftovers"]:
        log("LEFTOVER", f"{job.label}: {len(out['leftovers'])} process(es) still running at the end were ended "
                        f"with the job: {names(out['leftovers'])}")
        notes.append(f"{len(out['leftovers'])} process(es) still running at the end were ended with the job "
                     f"({names(out['leftovers'])})")
    if out["stuck"]:
        log("STUCK", f"{job.label}: {len(out['stuck'])} process(es) still in the job after termination: "
                     + ", ".join(map(str, out["stuck"])))
        notes.append(f"{len(out['stuck'])} process(es) survived the job's termination (PIDs "
                     f"{', '.join(map(str, out['stuck']))})")
    if out["orphans"]:
        log("ORPHAN", f"{job.label}: killed {len(out['orphans'])} orphan process(es) outside the job: "
                      f"{names(out['orphans'])}")
        notes.append(f"killed {len(out['orphans'])} orphan process(es) outside the job ({names(out['orphans'])})")
    log("END", f"{job.label}: peak {out['peak_mb']} MB of {job.cap_mb} MB")
    out["note"] = "; ".join(notes)
    return out


def stop_browser() -> None:
    try:
        subprocess.run([sys.executable, str(ROOT / "ops" / "browser" / "autarch_browser.py"), "stop"], cwd=ROOT,
                       capture_output=True, timeout=40, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------------------------------------------- CLI

def _stream(s):
    try:
        return s.fileno() if s is not None else subprocess.DEVNULL
    except (OSError, ValueError, AttributeError):
        return subprocess.DEVNULL


def _resolve_exe(exe: str) -> str:
    if found := shutil.which(exe):
        return found
    if exe.lower() in ("ffmpeg", "ffmpeg.exe"):
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
            return get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            pass  # Optional dependency. Let the usual launch error report the missing command.
    return exe  # imageio-ffmpeg does not supply ffprobe


def run(cmd: list[str], *, heavy: bool = False, cap_mb: int | None = None, title: str | None = None) -> int:
    """Run a guarded command and return its exit code (REFUSED_EXIT if not admitted)."""
    if (ROOT / "STOP").exists():
        print("memguard: REFUSED: STOP is set.", file=sys.stderr)
        return REFUSED_EXIT
    label = "run " + (title or Path(cmd[0]).name)[:120]   # never log raw command lines
    job = lock = None
    if heavy and in_heavy_job():
        log("NESTED", f"{label} (heavy): reusing the parent job's heavy slot and memory cap"
                      + (f" (ignoring --cap-mb {cap_mb})" if cap_mb is not None else ""))
    else:
        try:
            if heavy:
                # Reject an impossible cap before the scheduler classifies it as a wait.
                cfg = settings()
                _check_heavy_cap(cap_mb or cfg["worker_job_memory_mb"], cfg)
            import scheduler
            from worker import pending_workers
            row = {"registry": "", "title": label, "heavy": heavy, "cap_mb": cap_mb,
                   "queued_since": time.time(), "priority": "normal"}
            with scheduler.locked(STATE):
                job, lock, _ = scheduler.admit_locked(STATE, row, pending_workers(STATE) + [row])
        except Refused as e:
            print(f"memguard: REFUSED: {e}", file=sys.stderr)
            return REFUSED_EXIT
    rc, result = 1, None
    try:
        exe = _resolve_exe(cmd[0])
        cmd = (["cmd.exe", "/d", "/c"] if exe.lower().endswith((".cmd", ".bat")) else []) + [exe, *cmd[1:]]
        # With a console the child shares it (no new window; Ctrl+C reaches both). Without one it gets a hidden
        # console, so hand it our own stdio explicitly.
        console = has_console()
        stdio = {} if console else {"stdin": _stream(sys.stdin), "stdout": _stream(sys.stdout),
                                    "stderr": _stream(sys.stderr)}
        # No breakaway: the nested command and its descendants are still owned by the parent job.
        spawn = job.spawn if job is not None else subprocess.Popen
        proc = spawn(cmd, creationflags=0 if console else NO_WINDOW, **stdio)
        while True:
            try:
                rc = proc.wait(0.5)
                break
            except subprocess.TimeoutExpired:
                continue
    except KeyboardInterrupt:
        rc = 130
    except OSError as e:
        print(f"memguard: could not start {cmd[0]}: {e}", file=sys.stderr)
        rc = 127
    finally:
        if job is not None:
            result = finish(job, lock)
    sys.stdout.flush()
    if result is not None:
        for line in filter(None, result["note"].split("; ")):   # "memory cap hit: ..." comes first when it happened
            print(f"memguard: {line}", file=sys.stderr)
    return rc


def heavy_slots_status(cfg: dict | None = None) -> str:
    cfg = settings() if cfg is None else cfg
    slots = cfg["max_heavy"]
    holders = HeavyLock.holder(max_heavy=slots)
    return f"Heavy slots: {len(holders)}/{slots} in use"


def browser_slots_status(state: Path, cfg: dict | None = None) -> str:
    cfg = settings() if cfg is None else cfg
    slots = cfg["max_browser"]
    holders = BrowserLock.holder(state, slots)
    return f"Browser slots: {len(holders)}/{slots} in use" + (f" by {BrowserLock.names(holders)}" if holders else "")


def status() -> str:
    cfg = settings()
    slots = cfg["max_heavy"]
    holders = HeavyLock.holder(max_heavy=slots)
    details = "; ".join(
        f"slot {slot + 1}: {h.get('title', '?')} (PID {h.get('pid', '?')}, cap {h.get('cap_mb', '?')} MB, "
        f"using {h.get('used_mb', '?')} MB)"
        for slot, h in holders.items()
    )
    return (f"{owner_status()}; caps: light "
            f"{cfg['light_job_memory_mb']} MB, heavy up to {cfg['worker_job_memory_mb']} MB "
            f"(min {cfg['heavy_min_mb']} MB); Heavy slots: {len(holders)}/{slots} in use"
            + (f"; {details}" if details else ""))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["status"]:
        print(status())
        return 0
    if argv[:1] != ["run"] or "--" not in argv or argv.index("--") == len(argv) - 1:
        print(__doc__)
        return 2
    split = argv.index("--")
    ap = argparse.ArgumentParser(prog="memguard.py run")
    ap.add_argument("--heavy", action="store_true", help="heavy media job: reuses the parent heavy job or takes a slot")
    ap.add_argument("--cap-mb", type=int, help="memory cap in MB for a new job (nested heavy runs inherit the parent cap)")
    ap.add_argument("--title", help="label for guard.log")
    a = ap.parse_args(argv[1:split])
    if a.cap_mb is not None and a.cap_mb < 64:
        ap.error("--cap-mb must be at least 64")
    return run(argv[split + 1:], heavy=a.heavy, cap_mb=a.cap_mb, title=a.title)


if __name__ == "__main__":
    sys.modules.setdefault("memguard", sys.modules[__name__])
    sys.exit(main())
