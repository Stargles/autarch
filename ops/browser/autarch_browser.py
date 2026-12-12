"""Autarch's own browser: a dedicated Microsoft Edge profile that Autarch drives over CDP.

The profile lives outside the repo (~\\.autarch-secrets\\edge-profile), so the
sign-ins saved in it (Autarch's Google account and what hangs off it) stay on this machine.
Edge is started as a normal browser with a remote-debugging port, not launched by an automation
framework, so sites see an ordinary browser; Autarch attaches with Playwright's connect_over_cdp.

Commands:
    python ops/browser/autarch_browser.py start [URL ...] [--headless] [--no-memory-tuning]
    python ops/browser/autarch_browser.py status
    python ops/browser/autarch_browser.py quit              # alias: stop. Graceful: closes every page over
                                                            # CDP, asks Edge to close, waits up to 10 s, and
                                                            # only then force-kills msedge.exe processes that
                                                            # carry Autarch's profile path (never Kevin's Edge).
                                                            # With a hold, closes only unheld pages.
                                                            # Always use this, never taskkill, so Windows keeps
                                                            # no ghost tabs in Alt+Tab.
    python ops/browser/autarch_browser.py goto URL [--shot out.png] [--text]
    python ops/browser/autarch_browser.py shot out.png
    python ops/browser/autarch_browser.py tabs              # list open pages (HTTP only, never hangs)
    python ops/browser/autarch_browser.py close-others [--keep N]   # close all but the N most recent pages
    python ops/browser/autarch_browser.py handoff URL [URL ...] --task-id APPROVAL_ID
    python ops/browser/autarch_browser.py owner-open URL [URL ...] --task-id APPROVAL_ID
    python ops/browser/autarch_browser.py setup-google    # one-time human setup (see below)

Start visible for real sites; Reddit and others block headless Edge. Headless only for local or example pages.
Headless is opt-in: `start --headless` or environment variable AUTARCH_BROWSER_HEADLESS=1 (used by page()).

Visible-launch memory tuning can be disabled on a fresh launch with --no-memory-tuning or
AUTARCH_BROWSER_NO_MEMORY_TUNING=1 (also works when page() starts Edge).

For a hands-on step, post a tell.py approval --task (no --keep-url needed), then queue its ordered
URLs with handoff and clean up your own pages normally. The runner opens a separate visible
owner window after the browser worker releases its slot. The dedicated profile keeps saved cookies, but a reopened URL cannot
restore the old tab's form data, in-memory state, or a link the site has expired or consumed.

In scripts:
    from autarch_browser import page
    with page() as p: p.goto("https://example.com"); print(p.title())
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import re
import secrets
import string
import subprocess
import sys
import time
import urllib.request
import uuid
from collections import Counter
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

AUTARCH = Path(__file__).resolve().parents[2] / "autarch"
if str(AUTARCH) not in sys.path:
    sys.path.insert(0, str(AUTARCH))
STATE = AUTARCH / "state"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
SECRETS = Path.home() / ".autarch-secrets"
PROFILE = SECRETS / "edge-profile"
ACCOUNT_FILE = SECRETS / "google-account.json"
PORT = 9333
CDP = f"http://127.0.0.1:{PORT}"
OWNER_PORT = 9334
OWNER_CDP = f"http://127.0.0.1:{OWNER_PORT}"
HANDOFF_DIR = "browser-handoffs"
HANDOFF_TTL = 24 * 3600
OWNER_PROCESS = "browser-owner-process.json"
TASK_ID = re.compile(r"A[0-9]{8}-[0-9]{6}(?:-[0-9]+)?")
CLOSED_APPROVALS = {"approved", "denied", "withdrawn", "done"}


def browser_approvals(*, state: Path | None = None) -> dict[str, dict]:
    """Read tell.py's ledger without printing approval text or URLs."""
    try:
        lines = ((STATE if state is None else state) / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    records = {}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # tell.py may be appending or rewriting the ledger
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            records[row["id"]] = row
    return records


def _handoff_url(url: str) -> bool:
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f]", url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("https", "http") and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def _write_browser_state(path: Path, record: dict) -> None:
    from state_io import atomic_write

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(record), STATE / "tmp")


def pending_task(approval: dict) -> bool:
    return (approval.get("kind"), approval.get("state")) == ("task", "pending")


def queue_handoff(urls: str | list[str], task_id: str) -> None:
    """Publish an atomic request without connecting to or starting Edge."""
    urls = [urls] if isinstance(urls, str) else urls
    if not urls or not all(_handoff_url(url) for url in urls):
        raise ValueError("handoff requires an HTTP(S) URL without embedded credentials")
    if not TASK_ID.fullmatch(task_id):
        raise ValueError("handoff requires the ID from tell.py approval --task")
    task = browser_approvals().get(task_id, {})
    if not pending_task(task):
        raise ValueError("handoff requires a pending tell.py approval --task")
    _write_browser_state(STATE / HANDOFF_DIR / f"{uuid.uuid4().hex}.json",
                         {"urls": urls, "task_id": task_id, "at": time.time()})


def handoff_urls(row: dict) -> list[str]:
    return row.get("urls", [row["url"]] if "url" in row else [])


def _merge_ordered_urls(batches: list[list[str]]) -> list[str]:
    urls = []
    counts: Counter[str] = Counter()
    for batch in batches:
        seen: Counter[str] = Counter()
        for url in batch:
            seen[url] += 1
            if seen[url] > counts[url]:
                urls.append(url)
        counts |= seen
    return urls


def _valid_handoff(row: dict) -> bool:
    urls = handoff_urls(row)
    if not isinstance(urls, list) or not all(_handoff_url(url) for url in urls):
        return False
    if "target_id" not in row:
        return bool(urls)
    targets = row.get("target_ids", [row["target_id"]])
    if not isinstance(targets, list) or not targets or targets[0] != row["target_id"]:
        return False
    if not all(isinstance(t, str) and re.fullmatch(r"[0-9a-fA-F]{32}", t) for t in targets):
        return False
    if "target_ids" not in row:  # in-flight hold written by the previous runner
        return True
    return (len(targets) == len(urls) and len(set(targets)) == len(targets)
            and all(type(row.get(k)) is int and row[k] > 0 for k in ("hwnd", "window_id"))
            and type(row.get("foreground")) is bool)


def browser_handoffs(approvals: dict[str, dict], *, now: float | None = None,
                     prune: bool = False, state: Path | None = None) -> list[tuple[Path, dict]]:
    """Active requests and holds. Only the runner prunes; a missing ledger row isn't a decision."""
    now = time.time() if now is None else now
    records = []
    try:
        paths = sorted(((STATE if state is None else state) / HANDOFF_DIR).iterdir())
    except FileNotFoundError:
        return records
    for path in paths:
        if path.suffix != ".json":
            continue
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except ValueError:
            row = None
        valid = (isinstance(row, dict) and isinstance(row.get("task_id"), str)
                 and TASK_ID.fullmatch(row["task_id"])
                 and type(row.get("at")) in (int, float) and -300 <= now - row["at"] < float("inf")
                 and _valid_handoff(row))
        if valid:
            approval = approvals.get(row["task_id"], {})
            if (approval.get("state") not in CLOSED_APPROVALS
                    and (pending_task(approval) or now - row["at"] < HANDOFF_TTL)):
                records.append((path, row))
                continue
        if prune:
            path.unlink(missing_ok=True)
    return sorted(records, key=lambda pair: (pair[1]["at"], pair[0].name))


def owner_target_ids(*, state: Path | None = None) -> set[str]:
    approvals = browser_approvals(state=state)
    return {target for _, row in browser_handoffs(approvals, state=state) if "target_id" in row
            for target in row.get("target_ids", [row["target_id"]])}


def running(cdp: str | None = None) -> bool:
    try:
        with urllib.request.urlopen(f"{cdp or CDP}/json/version", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


START_WAIT = 30.0      # seconds to wait for the debugging port after launching Edge
CONNECT_TIMEOUT = 15000  # ms per connect_over_cdp attempt (Playwright's default is 30 s)
CONNECT_TRIES = 3


def _page_targets(cdp: str | None = None) -> list[dict] | None:
    try:
        with urllib.request.urlopen(f"{cdp or CDP}/json/list", timeout=3) as r:
            return [t for t in json.loads(r.read()) if t.get("type") == "page"]
    except (OSError, ValueError):
        return None


MAX_TABS = 8   # page() closes the least recently used pages beyond this before attaching


def tabs() -> list[dict]:
    """Page targets of Autarch's Edge (most recently used first), via plain HTTP, no Playwright."""
    return _page_targets() or []


def close_others(keep: int = 1) -> int:
    """Close page targets over HTTP except owner-held tabs and the `keep` most recent other tabs.
    Playwright's connect_over_cdp attaches to every page/worker/iframe target, so attach time grows
    with the number of open pages and eventually times out; leftover worker pages cause that."""
    held = owner_target_ids()
    other = [t for t in tabs() if t["id"] not in held]
    return close_targets(other[max(keep, 1):])


def close_targets(targets: list[dict]) -> int:
    """Close selected, unheld pages. Recheck ownership before closing."""
    held = owner_target_ids()
    closed = 0
    for t in targets:
        if t["id"] not in held:
            with contextlib.suppress(OSError):
                with urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=3) as response:
                    response.read()
                closed += 1
    return closed


def _ready() -> bool:
    """The port answers AND the browser has at least one page target, i.e. startup has finished
    creating its first window. Attaching earlier can hang while Edge is still setting up."""
    return running() and bool(_page_targets())


def _connect(pw):
    """connect_over_cdp with a bounded timeout and retries, and a clear error when it still fails."""
    last = None
    for attempt in range(CONNECT_TRIES):
        try:
            return pw.chromium.connect_over_cdp(CDP, timeout=CONNECT_TIMEOUT)
        except Exception as e:  # playwright TimeoutError / Error
            last = e
            time.sleep(1 + attempt)
    sys.exit(f"Could not attach to Autarch's Edge on {CDP} after {CONNECT_TRIES} tries "
             f"({CONNECT_TIMEOUT // 1000}s each): {str(last).splitlines()[0] if last else 'unknown'}. "
             "Run `python ops/browser/autarch_browser.py stop` and start again.")


class HandoffDeferred(Exception):
    """No suitable visible browser is ready for the runner to attach to yet."""


def start(urls: list[str] | None = None, headless: bool = False, *, standard_memory: bool = False,
          recover: bool = True, on_launch: Callable[[int], None] | None = None) -> None:
    if not running() and (_active_handoffs() or running(OWNER_CDP)):
        with _owner_lock():
            if _active_handoffs():
                raise HandoffDeferred("waiting for Kevin to finish the owner browser handoff")
            if running(OWNER_CDP):
                with _owner_session() as (_, session, _):
                    _close_browser(session, OWNER_CDP)
    if running():
        if urls:
            with page() as p:
                p.goto(urls[0])
        return
    # No debugging port, but an Autarch-profile Edge may still be alive (exiting after a stop, or
    # started without the port). A new msedge.exe would hand its launch to that process and exit,
    # so no port would ever open. Wait for it to go, then force-kill (Autarch's profile only).
    leftovers = _profile_pids()
    if leftovers and (not recover or _active_handoffs()):
        raise HandoffDeferred("Autarch's existing profile process is not ready")
    if leftovers:
        deadline = time.time() + 8
        while leftovers and time.time() < deadline:
            time.sleep(0.5)
            leftovers = _profile_pids()
    if leftovers and _active_handoffs():
        raise HandoffDeferred("Autarch's existing profile has an owner hold")
    if leftovers:
        print(f"Killing {len(leftovers)} leftover Autarch-profile Edge process(es) that hold the profile")
        for pid in leftovers:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        time.sleep(1)
    PROFILE.mkdir(parents=True, exist_ok=True)
    (PROFILE / "DevToolsActivePort").unlink(missing_ok=True)   # stale file from a dead instance
    args = _edge_command(PORT, headless, standard_memory)
    proc = subprocess.Popen(args + (urls or ["about:blank"]), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if on_launch is not None:
        on_launch(proc.pid)
    end = time.time() + START_WAIT
    while time.time() < end:
        if _ready():
            return
        if proc.poll() is not None and not running() and not _profile_pids():
            break   # launcher exited and nothing carries the profile: Edge died
        time.sleep(0.3)
    sys.exit(f"Edge did not open its debugging port {PORT} within {START_WAIT:.0f}s "
             "(another process may hold the port or the profile)")


def _edge_command(port: int, headless: bool, standard_memory: bool = False) -> list[str]:
    args = [str(EDGE), f"--user-data-dir={PROFILE}", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=msEdgeStartupBoost,msEdgeSleepingTabs,msEdgeEfficiencyMode",
            "--disable-background-mode", "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows",
            "--disable-session-crashed-bubble", "--hide-crash-restore-bubble"]
    # Software rendering lowered private memory in visible worker sessions (see MEMORY.md).
    memory_tuning_disabled = standard_memory or os.environ.get("AUTARCH_BROWSER_NO_MEMORY_TUNING", "").strip() == "1"
    if not headless and not memory_tuning_disabled:
        args.append("--disable-gpu")
    if headless:
        args.append("--headless=new")
    return args


QUIT_WAIT = 10.0   # seconds to let Edge exit by itself before any force-kill


def _profile_pids() -> list[int]:
    """PIDs of msedge.exe processes started with Autarch's profile (matched on the command line,
    so Kevin's own Edge is never included). Both spellings of the profile path are matched: the
    old ~\\.autarch-secrets junction and the real secrets\\edge-profile folder."""
    spellings = {str(PROFILE), str(PROFILE.resolve())}
    pattern = re.compile("(?:" + "|".join(re.escape(s) for s in spellings) + r")(?=[\"\s\\]|$)", re.I)
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
          "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        rows = json.loads(out) if out else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if isinstance(rows, dict):
        rows = [rows]
    return [int(r["ProcessId"]) for r in rows if r.get("CommandLine") and pattern.search(r["CommandLine"])]


def stop() -> None:
    """Quit Autarch's Edge gracefully so Windows does not keep ghost tabs in Alt+Tab.

    1. Close every page over CDP (/json/close/<id>), 2. ask the browser to close (CDP Browser.close),
    3. wait up to QUIT_WAIT seconds, 4. only then force-kill, and only msedge.exe processes whose
    command line contains Autarch's profile path. With an active hold, only close unheld pages.
    Safe to call when nothing is running."""
    if owner_target_ids():
        # Don't close or kill the browser while a handoff is active, even if CDP
        # isn't answering. Workers can still clean up their own pages.
        close_targets(tabs())
        return
    if running(OWNER_CDP):
        with _owner_lock():
            if _active_handoffs():
                return
            with _owner_session() as (_, session, _):
                _close_browser(session, OWNER_CDP)
        return
    if _active_handoffs() and not running():
        return   # the owner browser may be between process launch and CDP startup
    if running():
        close_targets(tabs())
        if owner_target_ids():
            return
        if running():   # closing the last window may already have ended the browser
            with contextlib.suppress(Exception):
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(CDP, timeout=CONNECT_TIMEOUT)
                    with contextlib.suppress(Exception):
                        browser.new_browser_cdp_session().send("Browser.close")
    deadline = time.time() + QUIT_WAIT
    while time.time() < deadline:
        if not running() and not _profile_pids():
            return
        time.sleep(0.5)
    pids = _profile_pids()
    if pids and not _active_handoffs():
        print(f"Edge did not exit in {QUIT_WAIT:.0f}s; force-killing {len(pids)} Autarch-profile process(es)")
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _target_id(context, pg) -> str:
    session = context.new_cdp_session(pg)
    try:
        return session.send("Target.getTargetInfo")["targetInfo"]["targetId"]
    finally:
        session.detach()


def _active_handoffs(*, prune: bool = False) -> list[tuple[Path, dict]]:
    return browser_handoffs(browser_approvals(), prune=prune)


@contextlib.contextmanager
def _browser_locks(state: Path, slots: int):
    import memguard

    identity = {"title": "owner browser handoff", "pid": os.getpid(),
                "born": memguard.live_birth(os.getpid())}
    with contextlib.ExitStack() as stack:
        try:
            for _ in range(slots):
                lock = memguard.BrowserLock(state, slots)
                stack.callback(lock.release)
                lock.acquire(identity)
        except memguard.Refused:
            raise HandoffDeferred("waiting for the browser slot") from None
        yield


def _owner_lock():
    return _browser_locks(STATE / HANDOFF_DIR, 1)


@contextlib.contextmanager
def _cdp_session(cdp: str):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp, timeout=8000)
        yield browser, browser.new_browser_cdp_session()


@contextlib.contextmanager
def _owner_session():
    import memguard

    with _cdp_session(OWNER_CDP) as (browser, session):
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        pid = next((p["id"] for p in processes if p["type"] == "browser"), None)
        born = memguard.live_birth(pid) if pid is not None else None
        try:
            launched = json.loads((STATE / OWNER_PROCESS).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            launched = None
        if born is None or launched != {"pid": pid, "born": born, "port": OWNER_PORT}:
            raise HandoffDeferred("the owner Edge process could not be verified")
        yield browser, session, pid


def _close_browser(session, endpoint: str) -> None:
    with contextlib.suppress(Exception):
        session.send("Browser.close")
    end = time.monotonic() + 5
    while running(endpoint):
        if time.monotonic() >= end:
            raise HandoffDeferred("waiting for Edge to exit gracefully")
        time.sleep(0.2)


def _window_api():
    from ctypes import wintypes as w

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = w.HWND
    for name, args in (
        ("GetWindowThreadProcessId", [w.HWND, ctypes.POINTER(w.DWORD)]),
        ("IsWindowVisible", [w.HWND]), ("IsIconic", [w.HWND]),
        ("GetWindowTextW", [w.HWND, w.LPWSTR, ctypes.c_int]),
        ("ShowWindowAsync", [w.HWND, ctypes.c_int]), ("SetForegroundWindow", [w.HWND]),
    ):
        getattr(user, name).argtypes = args
    return user


def _window_pid(user, hwnd: int) -> int:
    from ctypes import wintypes as w

    pid = w.DWORD()
    user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _find_window(pid: int, markers: list[str]) -> int | None:
    from ctypes import wintypes as w

    user = _window_api()
    matches = []
    callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

    @callback
    def find(hwnd, _):
        title = ctypes.create_unicode_buffer(512)
        if (_window_pid(user, hwnd) == pid and user.GetWindowTextW(hwnd, title, len(title))
                and any(marker in title.value for marker in markers)):
            matches.append(hwnd)
        return True

    user.EnumWindows.argtypes = [callback, w.LPARAM]
    user.EnumWindows(find, 0)
    return matches[0] if len(matches) == 1 else None


def _window_visible(pid: int, hwnd: int) -> bool:
    from ctypes import wintypes as w

    user = _window_api()
    dwm = ctypes.WinDLL("dwmapi")
    get_attribute = dwm.DwmGetWindowAttribute
    get_attribute.argtypes = [w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD]
    cloaked = w.DWORD()
    return (_window_pid(user, hwnd) == pid and bool(user.IsWindowVisible(hwnd)) and not user.IsIconic(hwnd)
            and get_attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0
            and not cloaked.value)


def _foreground(session, pid: int, hwnd: int, target: str) -> bool:
    from ctypes import wintypes as w

    user = _window_api()
    if _window_pid(user, hwnd) != pid:
        return False
    if user.IsIconic(hwnd):
        user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    elif not user.IsWindowVisible(hwnd):
        user.ShowWindowAsync(hwnd, 5)  # SW_SHOW
    session.send("Target.activateTarget", {"targetId": target})
    if user.GetForegroundWindow() != hwnd and not user.SetForegroundWindow(hwnd):
        current = ctypes.WinDLL("kernel32").GetCurrentThreadId()
        foreground = user.GetWindowThreadProcessId(user.GetForegroundWindow(), None)
        if foreground and foreground != current:
            # Give this background thread a Windows message queue before sharing
            # input with the interactive thread. Do not synthesize keystrokes.
            user.PeekMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT]
            user.PeekMessageW(ctypes.byref(w.MSG()), None, 0, 0, 0)
            if user.AttachThreadInput(current, foreground, True):
                try:
                    user.SetForegroundWindow(hwnd)
                finally:
                    user.AttachThreadInput(current, foreground, False)
    end = time.monotonic() + 1
    while time.monotonic() < end:
        if user.GetForegroundWindow() == hwnd and _window_visible(pid, hwnd):
            return True
        time.sleep(0.1)
    return False


def _window_targets(session, window_id: int) -> set[str]:
    pages = _page_targets(OWNER_CDP)
    if pages is None:
        raise HandoffDeferred("the owner Edge page list did not answer")
    targets = set()
    for page in pages:
        target = page["id"]
        # A target can disappear between the page list and its window lookup.
        with contextlib.suppress(Exception):
            window = session.send("Browser.getWindowForTarget", {"targetId": target})
            if window["windowId"] == window_id:
                targets.add(target)
    return targets


def _open_owner_window(urls: list[str], *, existing: bool) -> dict:
    import memguard

    # Give each startup tab a unique local title. One native --new-window call
    # supplies the tab order and the marker identifies its exact HWND, even if
    # this profile already has another owner window with the same site open.
    tags = [f"Autarch-{uuid.uuid4().hex}" for _ in urls]
    markers = ["data:text/html," + quote(f"<title>{tag}</title>", safe="") for tag in tags]
    PROFILE.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(_edge_command(OWNER_PORT, False) + ["--new-window", *markers],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not existing:
        born = memguard.live_birth(proc.pid)
        if born is None:
            raise HandoffDeferred("the owner Edge launch could not be verified")
        _write_browser_state(STATE / OWNER_PROCESS, {"pid": proc.pid, "born": born, "port": OWNER_PORT})
    deadline = time.monotonic() + 15
    targets = []
    try:
        while time.monotonic() < deadline:
            pages = _page_targets(OWNER_CDP) or []
            by_title = {page.get("title"): page["id"] for page in pages}
            targets = [by_title.get(tag) for tag in tags]
            if all(targets):
                break
            time.sleep(0.2)
        if not targets or not all(targets):
            raise HandoffDeferred("Edge did not open the ordered owner tabs")
        with _owner_session() as (browser, session, pid):
            window = session.send("Browser.getWindowForTarget", {"targetId": targets[0]})
            window_id = window["windowId"]
            if _window_targets(session, window_id) != set(targets):
                raise HandoffDeferred("the owner tabs did not open together in their own window")
            session.send("Target.activateTarget", {"targetId": targets[0]})
            hwnd = None
            desktop_deadline = time.monotonic() + 3
            while hwnd is None and time.monotonic() < desktop_deadline:
                hwnd = _find_window(pid, tags)
                if hwnd is None:
                    time.sleep(0.1)
            if hwnd is None:
                raise HandoffDeferred("Edge has no matching desktop window")
            pages = {_target_id(c, p): p for c in browser.contexts for p in c.pages}
            for target, url in zip(targets, urls):
                pages[target].goto(url, wait_until="commit",
                                   timeout=max(1, min(8000, int((deadline - time.monotonic()) * 1000))))
            if _window_targets(session, window_id) != set(targets):
                raise HandoffDeferred("the owner window changed while its pages were opening")
            shown = _foreground(session, pid, hwnd, targets[0])
            return {"target_id": targets[0], "target_ids": targets, "hwnd": hwnd,
                    "window_id": window_id, "foreground": shown}
    except (Exception, SystemExit):
        # Close only our bootstrap tabs, leaving any previous held form intact.
        with contextlib.suppress(Exception), _owner_session() as (_, session, _):
            pages = _page_targets(OWNER_CDP) or []
            new_targets = {p["id"] for p in pages if p.get("title") in tags} | (set(targets) - {None})
            for target in new_targets:
                with contextlib.suppress(Exception):
                    session.send("Target.closeTarget", {"targetId": target})
        raise


def _close_owner_targets(targets: list[str]) -> None:
    with _owner_session() as (_, session, _):
        for target in targets:
            with contextlib.suppress(Exception):
                session.send("Target.closeTarget", {"targetId": target})


def _prepare_owner_edge(records: list[tuple[Path, dict]]) -> bool:
    import memguard

    if running(OWNER_CDP):
        with _owner_session() as (_, session, _):
            if "HeadlessChrome" not in session.send("Browser.getVersion")["userAgent"]:
                return True
            _close_browser(session, OWNER_CDP)
    if running():
        with _cdp_session(CDP) as (_, session):
            legacy = {row["target_id"] for _, row in records if "target_id" in row and "target_ids" not in row}
            if legacy and "HeadlessChrome" not in session.send("Browser.getVersion")["userAgent"]:
                pages = _page_targets()
                if pages is None or legacy.intersection(page["id"] for page in pages):
                    raise HandoffDeferred("waiting for an earlier owner hold on the worker port")
            processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
            pid = next((p["id"] for p in processes if p["type"] == "browser"), None)
            born = memguard.live_birth(pid) if pid else None
            _close_browser(session, CDP)
        # CDP can close before Edge releases the profile singleton. An early
        # launch would send its new-window request to the retiring process.
        deadline = time.monotonic() + 5
        while born is not None and memguard.live_birth(pid) == born:
            if time.monotonic() >= deadline:
                raise HandoffDeferred("waiting for the worker Edge profile to be released")
            time.sleep(0.2)
    return False


def service_owner_handoff(task_id: str, *, foreground: bool = False,
                          worker_slots_reserved: bool = False,
                          preferred_urls: list[str] | None = None) -> tuple[bool, str | None]:
    """Verify or restore one pending task. Both runner and CLI take the same owner lock."""
    import memguard
    from msg import RUN_ID_ENV

    if os.environ.get(RUN_ID_ENV) or memguard.in_heavy_job():
        raise HandoffDeferred("handoff must run outside the worker")
    with _owner_lock():
        if not pending_task(browser_approvals().get(task_id, {})):
            return False, None
        records = _active_handoffs()
        batch = [(p, r) for p, r in records if r["task_id"] == task_id]
        if not batch:
            return False, None
        path = STATE / HANDOFF_DIR / f"owner-{task_id}.json"
        old = next((r for p, r in batch if p == path and "target_ids" in r), {})
        urls = _merge_ordered_urls([preferred_urls or [], handoff_urls(old),
                                    *(handoff_urls(r) for p, r in batch if p != path)])
        if not urls:  # Existing legacy hold with no URL to reopen.
            return True, None
        if old.get("urls") == urls and running(OWNER_CDP):
            with _owner_session() as (_, session, pid):
                if ("HeadlessChrome" not in session.send("Browser.getVersion")["userAgent"]
                        and _window_targets(session, old["window_id"]) == set(old["target_ids"])
                        and _window_pid(_window_api(), old["hwnd"]) == pid):
                    visible = _window_visible(pid, old["hwnd"])
                    if foreground or not old["foreground"] or not visible:
                        shown = _foreground(session, pid, old["hwnd"], old["target_id"])
                        _write_browser_state(path, dict(old, foreground=shown))
                        if not shown:
                            raise HandoffDeferred("Edge could not come to the foreground on Kevin's desktop")
                        event = "restored and verified in the foreground"
                    else:
                        event = None
                    for request, _ in batch:
                        if request != path:
                            request.unlink(missing_ok=True)
                    return True, event
        # Only the transition off the worker port needs the worker slots. The
        # owner's port stays inaccessible to ordinary Playwright helpers.
        with contextlib.ExitStack() as stack:
            if not running(OWNER_CDP) and not worker_slots_reserved:
                stack.enter_context(_browser_locks(STATE, memguard.settings()["max_browser"]))
            existing = _prepare_owner_edge(records)
            opened = _open_owner_window(urls, existing=existing)
            try:
                if not pending_task(browser_approvals().get(task_id, {})):
                    _close_owner_targets(opened["target_ids"])
                    return False, None
                _write_browser_state(path, dict(opened, task_id=task_id, urls=urls, at=time.time()))
            except Exception:
                with contextlib.suppress(Exception):
                    _close_owner_targets(opened["target_ids"])
                raise
            if old and existing:
                _close_owner_targets(old["target_ids"])
            for request, _ in batch:
                if request != path:
                    request.unlink(missing_ok=True)
        if not opened["foreground"]:
            raise HandoffDeferred("Edge could not come to the foreground on Kevin's desktop")
        return True, "opened and verified in the foreground"


@contextlib.contextmanager
def page(new: bool = False):
    """Yield a Playwright page in Autarch's Edge (starts it visible if it isn't running;
    headless only when AUTARCH_BROWSER_HEADLESS=1)."""
    from playwright.sync_api import sync_playwright

    if not running():
        start(headless=os.environ.get("AUTARCH_BROWSER_HEADLESS", "").strip() == "1")
    if len(tabs()) > MAX_TABS:   # leftover pages make the attach below slow, then time out
        close_others(keep=MAX_TABS // 2)
    with sync_playwright() as pw:
        browser = _connect(pw)
        context = browser.contexts[0]
        held = owner_target_ids()
        pg = None if new else next((p for p in context.pages if not held or _target_id(context, p) not in held), None)
        if pg is None:
            pg = context.new_page()
        try:
            yield pg
        finally:
            if new:
                with contextlib.suppress(Exception):
                    pg.close()


def setup_google() -> None:
    """Write the account details Kevin types once, and open Google's sign-up page."""
    if ACCOUNT_FILE.exists():
        details = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
    else:
        alphabet = string.ascii_letters + string.digits
        password = "".join(secrets.choice(alphabet) for _ in range(20)) + "-Aa7"
        details = {
            "first_name": "Example",
            "last_name": "Shop",
            "username_choices": ["example-shop", "example-shop.store",
                                 "exampleshopco", "example.printables"],
            "username": None,
            "password": password,
            "created": None,
        }
        SECRETS.mkdir(parents=True, exist_ok=True)
        ACCOUNT_FILE.write_text(json.dumps(details, indent=2), encoding="utf-8")
    stop()  # a headless instance may be running; the human needs a visible window
    start(["https://accounts.google.com/signup"])
    print("A browser window has opened on Google's sign-up page. Create the account with:")
    print(f"  First name: {details['first_name']}   Last name: {details['last_name']}")
    print("  Birthday: yours (the account must belong to an adult); gender: 'Rather not say'")
    print(f"  Username: the first one Google accepts of {', '.join(details['username_choices'])}")
    print(f"  Password: {details['password']}")
    print(f"  (all saved in {ACCOUNT_FILE})")
    print("Then do the phone verification, add your own email as recovery email, accept the terms,")
    print("and leave the window signed in. You can close the window afterwards.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start"); s.add_argument("urls", nargs="*"); s.add_argument("--headless", action="store_true")
    s.add_argument("--no-memory-tuning", action="store_true", help="use the original options on a fresh launch")
    sub.add_parser("status")
    sub.add_parser("stop", aliases=["quit"], help="graceful quit (see docstring)")
    g =sub.add_parser("goto"); g.add_argument("url"); g.add_argument("--shot"); g.add_argument("--text", action="store_true")
    sh = sub.add_parser("shot"); sh.add_argument("path")
    sub.add_parser("tabs", help="list open pages (plain HTTP, works even when attaching hangs)")
    co = sub.add_parser("close-others", help="close all but the N most recently used pages")
    co.add_argument("--keep", type=int, default=1)
    handoff_commands = {}
    for name, help_text in (("handoff", "queue ordered owner tabs for the runner"),
                            ("owner-open", "open and verify ordered owner tabs immediately")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("urls", nargs="+")
        command.add_argument("--task-id", required=True)
        handoff_commands[name] = command
    sub.add_parser("setup-google")
    a = ap.parse_args()

    if a.cmd == "start":
        start(a.urls, a.headless, standard_memory=a.no_memory_tuning)
        print(f"Edge running with Autarch profile on port {PORT}")
    elif a.cmd == "status":
        print("running" if running() or running(OWNER_CDP) else "not running")
    elif a.cmd in ("stop", "quit"):
        stop()
        if owner_target_ids():
            print("Owner-held tabs were kept open")
        else:
            print("Edge still running" if running() or running(OWNER_CDP) else "Edge stopped")
    elif a.cmd == "goto":
        with page() as p:
            p.goto(a.url, wait_until="domcontentloaded")
            print(p.title(), p.url)
            if a.shot:
                p.screenshot(path=a.shot)
            if a.text:
                print(p.inner_text("body")[:5000])
    elif a.cmd == "shot":
        with page() as p:
            p.screenshot(path=a.path)
    elif a.cmd == "tabs":
        for t in tabs():
            print(t["id"][:8], t.get("title", "")[:50], t.get("url", "")[:90])
        print(f"{len(tabs())} page(s)")
    elif a.cmd == "close-others":
        print(f"closed {close_others(a.keep)} page(s); {len(tabs())} left")
    elif a.cmd in handoff_commands:
        parser = handoff_commands[a.cmd]
        try:
            queue_handoff(a.urls, a.task_id)
        except ValueError as e:
            parser.error(str(e))
        except OSError:
            parser.error("could not read or write the handoff state")
        if a.cmd == "handoff":
            print(f"Queued browser handoff for {a.task_id}. The runner checks it after the browser worker exits.")
        else:
            try:
                ready, _ = service_owner_handoff(a.task_id, foreground=True, preferred_urls=a.urls)
            except (Exception, SystemExit) as e:
                reason = str(e) if isinstance(e, HandoffDeferred) else type(e).__name__
                parser.exit(1, f"Owner browser {a.task_id} queued for retry ({reason}).\n")
            if not ready:
                parser.exit(1, f"Owner browser {a.task_id} no longer has a pending task.\n")
            print(f"Owner browser {a.task_id} verified in the foreground.")
    elif a.cmd == "setup-google":
        setup_google()


if __name__ == "__main__":
    main()
