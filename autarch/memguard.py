"""Hard memory guard for Autarch: Windows Job Objects (ctypes, no new dependency) plus admission by free memory.

Dec 8 2026: a budget-stopped worker's background render (TTS + ffmpeg + python) outlived the worker, drove memory
to 97% and froze Kevin's PC. Since then every worker's process tree, and every command started through
`memguard.py run`, lives in its own Job Object:
  * a hard cap on the committed memory of the whole tree (allocations past it fail; nothing else is touched),
  * below-normal CPU priority and low memory priority, so Windows trims Autarch's pages before Kevin's apps,
  * kill-on-close and no breakaway: when the owner ends for any reason (even a hard kill) Windows ends every
    process in the job, and no child can leave it. The owner also ends the job itself and checks it is empty.
A job starts only if available memory minus its cap stays >= guard.min_free_mb (config.json); a heavy job's cap
is lowered to fit, never below guard.heavy_min_mb. One heavy job at a time (autarch/state/heavy.lock).
Kevin rejected a percentage-based killer (Dec 8, 7:33 PM): nothing here kills anything by system memory percent.
A running job ends only by its own cap or its own end. Events go to autarch/state/guard.log (health.py reads it).

  python autarch/memguard.py run [--heavy] [--cap-mb N] [--title TEXT] -- COMMAND [ARGS ...]
  python autarch/memguard.py status

`run` returns the command's exit code (75 = refused: not enough free memory or a heavy job is already running;
130 = interrupted). It prints "memory cap hit" when the job reached its cap.
"""
from __future__ import annotations

import argparse
import ctypes as C
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes as W
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE = HERE / "state"
LOG = STATE / "guard.log"
HEAVY_LOCK = STATE / "heavy.lock"
REFUSED_EXIT = 75
MB = 1024 * 1024
DEFAULTS = {"min_free_mb": 2048, "light_job_memory_mb": 2048, "worker_job_memory_mb": 5120, "heavy_min_mb": 2048}
HEAVY_WORDS = re.compile(r"\b(?:render|renders|rendering|tts|text-to-speech|ffmpeg|blender|kokoro)\b", re.I)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_SUSPENDED = 0x4
BELOW_NORMAL = 0x4000

# Job Object constants (winnt.h)
LIMIT_PRIORITY_CLASS, LIMIT_JOB_MEMORY, LIMIT_KILL_ON_JOB_CLOSE = 0x20, 0x200, 0x2000
LIMIT_BREAKAWAY_OK, LIMIT_SILENT_BREAKAWAY_OK = 0x800, 0x1000   # never set: children must not leave the job
INFO_ACCOUNTING, INFO_PID_LIST, INFO_PORT, INFO_EXTENDED = 1, 3, 7, 9
MSG_NEW_PROCESS, MSG_JOB_MEMORY_LIMIT = 6, 10
PROCESS_TERMINATE, PROCESS_SET_INFORMATION, PROCESS_QUERY_LIMITED = 0x1, 0x200, 0x1000
MEMORY_PRIORITY_LOW, PROCESS_MEMORY_PRIORITY = 2, 0   # winnt.h: VERY_LOW 1, LOW 2, ... NORMAL 5


class Refused(Exception):
    """The job may not start now (memory or the one-heavy-job rule). The message says why."""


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


def _api(name, result, *args):
    fn = getattr(_k32, name)
    fn.restype, fn.argtypes = result, args
    return fn


if _k32 is not None:
    CreateJobObjectW = _api("CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
    SetInformationJobObject = _api("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    QueryInformationJobObject = _api("QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD,
                                     C.POINTER(W.DWORD))
    AssignProcessToJobObject = _api("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
    TerminateJobObject = _api("TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
    CreateIoCompletionPort = _api("CreateIoCompletionPort", W.HANDLE, W.HANDLE, W.HANDLE, C.c_size_t, W.DWORD)
    GetQueuedCompletionStatus = _api("GetQueuedCompletionStatus", W.BOOL, W.HANDLE, C.POINTER(W.DWORD),
                                     C.POINTER(C.c_size_t), C.POINTER(C.c_void_p), W.DWORD)
    CloseHandle = _api("CloseHandle", W.BOOL, W.HANDLE)
    OpenProcess = _api("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    TerminateProcess = _api("TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
    SetProcessInformation = _api("SetProcessInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    GetProcessInformation = _api("GetProcessInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
    GetProcessTimes = _api("GetProcessTimes", W.BOOL, W.HANDLE, *[C.POINTER(W.FILETIME)] * 4)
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
    return int(st.ullAvailPhys // MB)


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


def created_at(pid: int) -> float | None:
    """Process creation time (epoch seconds), or None if it cannot be read."""
    def read(h):
        t = [W.FILETIME() for _ in range(4)]
        if not GetProcessTimes(h, *[C.byref(x) for x in t]):
            return None
        return ((t[0].dwHighDateTime << 32 | t[0].dwLowDateTime) - 11644473600 * 10**7) / 1e7   # FILETIME epoch (1601) to Unix seconds
    return _with_process(pid, PROCESS_QUERY_LIMITED, read)


def private_mb(pid: int) -> float:
    def read(h):
        m = MemCounters(cb=C.sizeof(MemCounters))
        return m.PrivateUsage / MB if GetProcessMemoryInfo(h, C.byref(m), m.cb) else 0.0
    return _with_process(pid, PROCESS_QUERY_LIMITED, read) or 0.0


def kill_pid(pid: int) -> bool:
    return bool(_with_process(pid, PROCESS_TERMINATE, lambda h: TerminateProcess(h, 1)))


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


# ---------------------------------------------------------------------------------------------------- config, log

def settings() -> dict:
    """guard section of config.json over the defaults (config.example.json on a fresh checkout)."""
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
    return out


def log(event: str, text: str) -> None:
    line = f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {event} {' '.join(str(text).split())}\n"
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except OSError:
        pass


def looks_heavy(*texts: str) -> bool:
    """A brief or title that mentions rendering, TTS, ffmpeg, Blender or Kokoro is a heavy media job."""
    return any(HEAVY_WORDS.search(t or "") for t in texts)


# ---------------------------------------------------------------------------------------------------- admission

def plan_cap(heavy: bool, avail_mb: int, cfg: dict, cap_mb: int | None = None, reserved_mb: int = 0) -> int:
    """The job's memory cap in MB, or Refused. Light: the cap as asked. Heavy: lowered to fit, never below
    heavy_min_mb. Either way available memory, less what a running heavy job may still grow into (reserved_mb),
    minus the cap must stay >= min_free_mb."""
    floor = cfg["min_free_mb"]
    free = avail_mb - reserved_mb
    held = f" ({reserved_mb} MB more is held for the running heavy job)" if reserved_mb else ""
    if heavy:
        cap = min(cap_mb or cfg["worker_job_memory_mb"], free - floor)
        if cap < cfg["heavy_min_mb"]:
            raise Refused(f"only {avail_mb} MB of memory is available{held}; a heavy job needs at least "
                          f"{cfg['heavy_min_mb'] + floor} MB ({cfg['heavy_min_mb']} MB cap + {floor} MB kept free "
                          "for Kevin). Wait for memory to free up.")
        return cap
    cap = cap_mb or cfg["light_job_memory_mb"]
    if free - cap < floor:
        raise Refused(f"only {avail_mb} MB of memory is available{held}; this job needs {cap + floor} MB "
                      f"({cap} MB cap + {floor} MB kept free for Kevin). Wait for memory to free up.")
    return cap


class HeavyLock:
    """One heavy job at a time. An OS byte-range lock, so a crashed or killed holder releases it at once.
    The holder's details (pid, title, cap, current use) sit in the first bytes, the lock far past them."""
    AT, SIZE = 1 << 20, 1024

    def __init__(self, path: Path | None = None):
        self.path, self.f = path or HEAVY_LOCK, None

    def acquire(self, info: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = self.path.open("r+b" if self.path.exists() else "w+b")
        try:
            f.seek(self.AT)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            h = self.holder(self.path) or {}
            raise Refused(f"another heavy job is running ({h.get('title', 'unknown')}, PID {h.get('pid', '?')}). "
                          "Only one heavy job runs at a time; start this one after it ends.") from None
        self.f = f
        self.update(**info)

    def update(self, **fields) -> None:
        if self.f is None:
            return
        self.info = dict(getattr(self, "info", {}), **fields)
        data = json.dumps(self.info, ensure_ascii=True).encode()[:self.SIZE].ljust(self.SIZE)
        try:
            self.f.seek(0)
            self.f.write(data)
            self.f.flush()
        except OSError:
            pass

    def release(self) -> None:
        if self.f is not None:
            try:
                self.f.seek(0)
                self.f.write(b" " * self.SIZE)   # no stale holder details for the next reader
                self.f.flush()
                self.f.seek(self.AT)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.f.close()
            self.f = None

    @staticmethod
    def holder(path: Path | None = None) -> dict | None:
        """The live holder's details, or None. Liveness = same PID with the same creation time."""
        try:
            raw = (path or HEAVY_LOCK).read_bytes()[:HeavyLock.SIZE].decode("ascii", "replace").strip()
            info = json.loads(raw or "null")
            pid, born = int(info["pid"]), float(info["born"])
        except (OSError, ValueError, TypeError, KeyError):
            return None
        now = created_at(pid)
        return info if now is not None and abs(now - born) < 1 else None


def reserved_mb() -> int:
    """What a running heavy job may still grow into: its cap minus its current use."""
    h = HeavyLock.holder()
    try:
        return max(0, int(h["cap_mb"]) - int(h.get("used_mb", 0))) if h else 0
    except (KeyError, TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------------------------------- the job

class Job:
    """One Job Object: memory cap, below-normal CPU, low memory priority, kill-on-close, no breakaway.
    A watcher thread on the job's completion port sets low memory priority on every new process, records
    every PID that ever joined (for the orphan sweep) and notes when the cap is hit."""

    def __init__(self, cap_mb: int, label: str = "job"):
        self.cap_mb, self.label, self.started = int(cap_mb), label, time.time()
        self.seen: dict[int, float] = {}
        self.cap_hit = False
        self.on_tick = None            # called about every 5 s from the watcher (heavy jobs report their use)
        self._closed = False
        self.handle = _check(CreateJobObjectW(None, None), "CreateJobObject")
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
                    self.seen.setdefault(pid, time.time())
                    _with_process(pid, PROCESS_SET_INFORMATION, set_low_priority)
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

    def add(self, handle, pid: int) -> None:
        _check(AssignProcessToJobObject(self.handle, handle), "AssignProcessToJobObject")
        self.seen.setdefault(pid, time.time())
        set_low_priority(handle)

    def spawn(self, cmd, **kw) -> subprocess.Popen:
        """Popen the command suspended, put it in the job, then let it run: it cannot start anything outside
        the job first. If it cannot be put in the job it is killed and the error raised (fail closed).
        The cap counts committed memory, and numpy's OpenBLAS commits ~30 MB per CPU thread at import (~630 MB
        per python process on this 20-thread laptop, measured Dec 8; ~90 MB at 2 threads), so the job's
        environment gets OPENBLAS_NUM_THREADS=2 unless the caller set it."""
        env = dict(os.environ if kw.get("env") is None else kw["env"])
        if not any(k.upper() == "OPENBLAS_NUM_THREADS" for k in env):
            env["OPENBLAS_NUM_THREADS"] = "2"
        kw["env"] = env
        proc = subprocess.Popen(cmd, creationflags=kw.pop("creationflags", NO_WINDOW) | CREATE_SUSPENDED, **kw)
        try:
            self.add(int(proc._handle), proc.pid)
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


def admit(label: str, *, heavy: bool, cap_mb: int | None = None, avail: int | None = None) -> tuple[Job, HeavyLock | None]:
    """Admission, then a fresh job. Heavy jobs take the heavy lock first (so two cannot both pass the check).
    Raises Refused with the reason; every admission and refusal is logged."""
    cfg = settings()
    lock = None
    try:
        if heavy:
            lock = HeavyLock()
            lock.acquire({"pid": os.getpid(), "born": created_at(os.getpid()), "title": label[:200],
                          "started": time.time()})
        avail = available_mb() if avail is None else avail
        held = 0 if heavy else reserved_mb()
        cap = plan_cap(heavy, avail, cfg, cap_mb, held)
        job = Job(cap, label)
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
                 + (f", {held} MB held for the running heavy job" if held else ""))
    return job, lock


def sweep_orphans(seen: dict[int, float]) -> list[tuple[int, str]]:
    """Kill live processes whose parent was in the job but which are not (escaped or never assigned).
    A parent PID that is alive again belongs to someone else now: its children are left alone."""
    from process_guard import snapshot
    seen = dict(seen)
    killed: list[tuple[int, str]] = []
    for _ in range(8):
        table = snapshot()
        found = []
        for p in table.values():
            if p.pid in seen or p.parent not in seen or p.parent in table:
                continue
            born = created_at(p.pid)
            if born is not None and born >= seen[p.parent] - 1:
                found.append(p)
        if not found:
            break
        for p in found:
            seen[p.pid] = created_at(p.pid) or time.time()   # its own children were born after it
            if kill_pid(p.pid):
                killed.append((p.pid, p.image))
    return killed


def finish(job: Job, lock: HeavyLock | None = None) -> dict:
    """End a guarded job for good: note what was still running, close Autarch's Edge gracefully if the job
    started it, terminate the job, check it is empty, sweep for orphans, log, release the heavy lock.
    Returns {cap_hit, peak_mb, cap_mb, leftovers, stuck, orphans, note}."""
    from process_guard import snapshot
    out = {"cap_mb": job.cap_mb, "cap_hit": False, "peak_mb": 0, "leftovers": [], "stuck": [], "orphans": []}
    try:
        try:
            table = snapshot()
            rows = [(p, table[p].image if p in table else "?") for p in job.pids()]
        except OSError:
            rows = [(p, "?") for p in job.pids()]
        out["leftovers"] = [r for r in rows if r[1] != "conhost.exe"]   # a console host is not work left running
        if any(name == "msedge.exe" for _, name in out["leftovers"]):
            stop_browser()   # a hard kill leaves ghost windows in Alt+Tab; ask Edge to close first
        out["stuck"] = job.terminate()
        try:
            out["peak_mb"] = job.peak_mb()
        except OSError:
            pass
        out["cap_hit"] = job.cap_hit or out["peak_mb"] >= job.cap_mb * 0.98
        try:
            out["orphans"] = sweep_orphans(job.seen)
        except OSError as e:
            log("ERROR", f"{job.label}: orphan sweep failed: {e}")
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


def run(cmd: list[str], *, heavy: bool = False, cap_mb: int | None = None, title: str | None = None) -> int:
    """Run one command inside its own guarded job; return its exit code (REFUSED_EXIT if not admitted)."""
    if (ROOT / "STOP").exists():
        print("memguard: REFUSED: STOP is set.", file=sys.stderr)
        return REFUSED_EXIT
    exe = shutil.which(cmd[0]) or cmd[0]
    cmd = (["cmd.exe", "/d", "/c"] if exe.lower().endswith((".cmd", ".bat")) else []) + [exe, *cmd[1:]]
    label = "run " + (title or Path(exe).name)[:120]   # never log raw command lines
    try:
        job, lock = admit(label, heavy=heavy, cap_mb=cap_mb)
    except Refused as e:
        print(f"memguard: REFUSED: {e}", file=sys.stderr)
        return REFUSED_EXIT
    rc, result = 1, None
    try:
        # With a console the child shares it (no new window; Ctrl+C reaches both). Without one it gets a hidden
        # console, so hand it our own stdio explicitly.
        console = has_console()
        stdio = {} if console else {"stdin": _stream(sys.stdin), "stdout": _stream(sys.stdout),
                                    "stderr": _stream(sys.stderr)}
        proc = job.spawn(cmd, creationflags=0 if console else NO_WINDOW, **stdio)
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
        result = finish(job, lock)
    sys.stdout.flush()
    for line in filter(None, result["note"].split("; ")):   # "memory cap hit: ..." comes first when it happened
        print(f"memguard: {line}", file=sys.stderr)
    return rc


def status() -> str:
    cfg = settings()
    h = HeavyLock.holder()
    heavy = (f"heavy job running: {h.get('title')} (PID {h.get('pid')}, cap {h.get('cap_mb')} MB, "
             f"using {h.get('used_mb', '?')} MB)") if h else "no heavy job running"
    return (f"{available_mb()} MB available; keep {cfg['min_free_mb']} MB free; caps: light "
            f"{cfg['light_job_memory_mb']} MB, heavy up to {cfg['worker_job_memory_mb']} MB "
            f"(min {cfg['heavy_min_mb']} MB); {heavy}")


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
    ap.add_argument("--heavy", action="store_true", help="heavy media job: one at a time, cap up to guard.worker_job_memory_mb")
    ap.add_argument("--cap-mb", type=int, help="memory cap for the whole process tree, in MB")
    ap.add_argument("--title", help="label for guard.log")
    a = ap.parse_args(argv[1:split])
    if a.cap_mb is not None and a.cap_mb < 64:
        ap.error("--cap-mb must be at least 64")
    return run(argv[split + 1:], heavy=a.heavy, cap_mb=a.cap_mb, title=a.title)


if __name__ == "__main__":
    sys.exit(main())
