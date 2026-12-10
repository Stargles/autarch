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
                                                            # Always use this, never taskkill, so Windows keeps
                                                            # no ghost tabs in Alt+Tab.
    python ops/browser/autarch_browser.py goto URL [--shot out.png] [--text]
    python ops/browser/autarch_browser.py shot out.png
    python ops/browser/autarch_browser.py tabs              # list open pages (HTTP only, never hangs)
    python ops/browser/autarch_browser.py close-others [--keep N]   # close all but the N most recent pages
    python ops/browser/autarch_browser.py setup-google    # one-time human setup (see below)

Start visible for real sites; Reddit and others block headless Edge. Headless only for local or example pages.
Headless is opt-in: `start --headless` or environment variable AUTARCH_BROWSER_HEADLESS=1 (used by page()).

Visible-launch memory tuning can be disabled on a fresh launch with --no-memory-tuning or
AUTARCH_BROWSER_NO_MEMORY_TUNING=1 (also works when page() starts Edge).

In scripts:
    from autarch_browser import page
    with page() as p: p.goto("https://example.com"); print(p.title())
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import string
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
SECRETS = Path.home() / ".autarch-secrets"
PROFILE = SECRETS / "edge-profile"
ACCOUNT_FILE = SECRETS / "google-account.json"
PORT = 9333
CDP = f"http://127.0.0.1:{PORT}"


def running() -> bool:
    try:
        with urllib.request.urlopen(f"{CDP}/json/version", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


START_WAIT = 30.0      # seconds to wait for the debugging port after launching Edge
CONNECT_TIMEOUT = 15000  # ms per connect_over_cdp attempt (Playwright's default is 30 s)
CONNECT_TRIES = 3


def _page_targets() -> list[dict] | None:
    try:
        with urllib.request.urlopen(f"{CDP}/json/list", timeout=3) as r:
            return [t for t in json.loads(r.read()) if t.get("type") == "page"]
    except (OSError, ValueError):
        return None


MAX_TABS = 8   # page() closes the least recently used pages beyond this before attaching


def tabs() -> list[dict]:
    """Page targets of Autarch's Edge (most recently used first), via plain HTTP, no Playwright."""
    return _page_targets() or []


def close_others(keep: int = 1) -> int:
    """Close page targets over HTTP until `keep` remain (the most recently used ones stay).
    Playwright's connect_over_cdp attaches to every page/worker/iframe target, so attach time grows
    with the number of open pages and eventually times out; leftover worker pages cause that."""
    closed = 0
    for t in tabs()[max(keep, 1):]:
        with contextlib.suppress(OSError):
            urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=5).read()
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


def start(urls: list[str] | None = None, headless: bool = False, *, standard_memory: bool = False) -> None:
    if running():
        if urls:
            with page() as p:
                p.goto(urls[0])
        return
    # No debugging port, but an Autarch-profile Edge may still be alive (exiting after a stop, or
    # started without the port). A new msedge.exe would hand its launch to that process and exit,
    # so no port would ever open. Wait for it to go, then force-kill (Autarch's profile only).
    deadline = time.time() + 8
    while _profile_pids() and time.time() < deadline:
        time.sleep(0.5)
    leftovers = _profile_pids()
    if leftovers:
        print(f"Killing {len(leftovers)} leftover Autarch-profile Edge process(es) that hold the profile")
        for pid in leftovers:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        time.sleep(1)
    PROFILE.mkdir(parents=True, exist_ok=True)
    (PROFILE / "DevToolsActivePort").unlink(missing_ok=True)   # stale file from a dead instance
    args = [str(EDGE), f"--user-data-dir={PROFILE}", f"--remote-debugging-port={PORT}",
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
    proc = subprocess.Popen(args + (urls or ["about:blank"]), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + START_WAIT
    while time.time() < end:
        if _ready():
            return
        if proc.poll() is not None and not running() and not _profile_pids():
            break   # launcher exited and nothing carries the profile: Edge died
        time.sleep(0.3)
    sys.exit(f"Edge did not open its debugging port {PORT} within {START_WAIT:.0f}s "
             "(another process may hold the port or the profile)")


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
    command line contains Autarch's profile path. Safe to call when nothing is running."""
    if running():
        try:
            with urllib.request.urlopen(f"{CDP}/json/list", timeout=3) as r:
                targets = [t for t in json.loads(r.read()) if t.get("type") == "page"]
        except (OSError, ValueError):
            targets = []
        for t in targets:
            with contextlib.suppress(OSError):
                urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=3).read()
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
    if pids:
        print(f"Edge did not exit in {QUIT_WAIT:.0f}s; force-killing {len(pids)} Autarch-profile process(es)")
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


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
        pg = context.new_page() if new or not context.pages else context.pages[0]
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
    sub.add_parser("setup-google")
    a = ap.parse_args()

    if a.cmd == "start":
        start(a.urls, a.headless, standard_memory=a.no_memory_tuning)
        print(f"Edge running with Autarch profile on port {PORT}")
    elif a.cmd == "status":
        print("running" if running() else "not running")
    elif a.cmd in ("stop", "quit"):
        stop()
        print("Edge stopped" if not running() else "Edge still running")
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
    elif a.cmd == "setup-google":
        setup_google()


if __name__ == "__main__":
    main()
