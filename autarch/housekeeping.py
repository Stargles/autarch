"""Autarch keeps itself clean (Kevin, 2026-12-05: "Autarch should automatically keep itself clean
and delete trash").

Deletes only files Autarch itself generated and no longer needs. It never touches products
(ventures/), git history, STATE/journal, secrets, Kevin's own Codex or Claude conversations,
or anything outside the places listed here.

  - autarch/state/attachments/   Kevin's Discord attachments, after 7 days
  - autarch/state/tmp/           worker/principal scratch files, after 2 days
  - autarch/state/workers/       leftover *.last.txt files, after 1 day
  - autarch/state/workers/handoffs/  unused worker handoff notes, after 2 days
  - %TEMP%\\claude\\<repo path with dashes>\\   the principal's task outputs and
                                 briefs, after 7 days
  - ~/.codex/sessions            Codex logs of Autarch's own worker runs (originator
                                 codex_exec, started in this repo), after 7 days
  - autarch/state/*.log, *.jsonl trimmed to their newest part once over a size cap

Run by the runner at start and every 6 hours; `python autarch/housekeeping.py` runs it now.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from state_io import atomic_write

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch" / "state"
DAY = 86400
FREE_FLOOR_BYTES = 10 * 1024 ** 3   # v1's proposed 10 GiB free-space floor
LOG_CAP_BYTES = 5 * 1024 ** 2       # trim logs above 5 MiB to their newest 2 MiB
LOG_KEEP_BYTES = 2 * 1024 ** 2


def _old(p: Path, days: float, now: float) -> bool:
    try:
        return now - p.stat().st_mtime > days * DAY
    except OSError:
        return False


def _remove(p: Path) -> int:
    try:
        if p.is_dir() and not p.is_symlink():
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            shutil.rmtree(p)
        else:
            size = p.stat().st_size
            p.unlink()
        return size
    except OSError:
        return 0


def _sweep(folder: Path, days: float, now: float, pattern: str = "*") -> tuple[int, int]:
    """Delete files under folder older than `days`, then empty subfolders."""
    n = freed = 0
    if not folder.is_dir():
        return 0, 0
    for p in folder.rglob(pattern):
        if p.is_file() and not p.is_symlink() and _old(p, days, now):
            freed += _remove(p)
            n += 1
    if pattern == "*":  # a targeted file sweep does not own other subfolders (e.g. worker history)
        for d in sorted((d for d in folder.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
            try:
                d.rmdir()  # only succeeds when empty
            except OSError:
                pass
    return n, freed


def _codex_worker_logs(days: float, now: float) -> tuple[int, int]:
    n = freed = 0
    root = Path.home() / ".codex" / "sessions"
    if not root.is_dir():
        return 0, 0
    here = str(ROOT).lower()
    for p in root.rglob("rollout-*.jsonl"):
        if not _old(p, days, now):
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                meta = json.loads(f.readline())
        except (OSError, ValueError):
            continue
        pl = meta.get("payload", meta) if isinstance(meta, dict) else {}
        cwd = str(pl.get("cwd") or "").lower()
        # Only Autarch's headless worker runs. Kevin's Codex Desktop conversations are never touched.
        if pl.get("originator") == "codex_exec" and cwd.startswith(here):
            freed += _remove(p)
            n += 1
    return n, freed


def _trim_logs() -> int:
    freed = 0
    for p in list(STATE.glob("*.log")) + list(STATE.glob("*.jsonl")):
        if p.name == "approvals.jsonl":
            continue  # the approvals register stays whole
        try:
            size = p.stat().st_size
            if size <= LOG_CAP_BYTES:
                continue
            with open(p, "rb") as f:
                f.seek(size - LOG_KEEP_BYTES)
                tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]
            atomic_write(p, tail, STATE / "tmp")
            freed += size - len(tail)
        except OSError:
            continue
    return freed


def run(now: float | None = None) -> dict:
    now = now or time.time()
    report = {}
    temp_root = Path(os.environ.get("TEMP", "")) / "claude" / re.sub(r"[^A-Za-z0-9]", "-", str(ROOT))
    for name, (folder, days, pattern) in {
        "attachments": (STATE / "attachments", 7, "*"),
        "scratch": (STATE / "tmp", 2, "*"),
        "worker leftovers": (STATE / "workers", 1, "*.last.txt"),
        "worker handoff notes": (STATE / "workers" / "handoffs", 2, "*.md"),
        "principal temp": (temp_root, 7, "*"),
    }.items():
        report[name] = _sweep(folder, days, now, pattern)
    report["codex worker logs"] = _codex_worker_logs(7, now)
    report["log trimming"] = (0, _trim_logs())
    (STATE / "tmp").mkdir(parents=True, exist_ok=True)
    try:
        report["free_bytes"] = shutil.disk_usage(ROOT).free
    except OSError:
        report["free_bytes"] = None
    return report


def summary(report: dict) -> str:
    files = sum(v[0] for k, v in report.items() if isinstance(v, tuple))
    freed = sum(v[1] for k, v in report.items() if isinstance(v, tuple))
    free = report.get("free_bytes")
    return (f"housekeeping: removed {files} file(s), freed {freed / 1e6:.1f} MB"
            + (f"; {free / 1024 ** 3:.0f} GiB free on disk" if free is not None else ""))


CDP = "http://127.0.0.1:9333"   # Autarch's own Edge profile (ops/browser/autarch_browser.py)


FRESH_TASK_SECONDS = 6 * 3600   # a just-posted task approval may have a window open at a step for Kevin


def _approval_age(rec: dict, now: float) -> float:
    """Seconds since the approval was posted; unparseable counts as brand new (be conservative)."""
    import calendar
    try:
        return now - calendar.timegm(time.strptime(rec["at"], "%Y-%m-%dT%H:%M:%SZ"))
    except (KeyError, TypeError, ValueError):
        return 0.0


def blocking_approval(approvals: list[dict], now: float) -> dict | None:
    """A pending task approval without keep_urls that is under 6 hours old: its window may be
    waiting at a step for Kevin, so cleanup must wait."""
    for a in approvals:
        if a.get("state") == "pending" and a.get("kind") == "task":
            urls = [u for u in (a.get("keep_urls") or []) if isinstance(u, str) and u]
            if not urls and _approval_age(a, now) < FRESH_TASK_SECONDS:
                return a
    return None


def pages_to_close(pages: list[dict], approvals: list[dict], now: float) -> list[dict]:
    """Pure selection of which browser pages tidy_browser should close.

    Pending task approvals: those with `keep_urls` spare the pages whose URL contains any of the
    substrings; those without keep_urls block cleanup entirely while under 6 hours old, then stop
    mattering. With nothing spared, exactly one page survives (a blank/new-tab page if present)."""
    if blocking_approval(approvals, now):
        return []
    keep: list[str] = []
    for a in approvals:
        if a.get("state") == "pending" and a.get("kind") == "task":
            keep.extend(u for u in (a.get("keep_urls") or []) if isinstance(u, str) and u)
    spared = [p for p in pages if any(k in (p.get("url") or "") for k in keep)]
    if not spared and pages:
        blank = [p for p in pages if (p.get("url") or "").startswith(("about:blank", "chrome://newtab", "edge://newtab"))]
        spared = [(blank or pages)[0]]
    ids = {id(p) for p in spared}
    return [p for p in pages if id(p) not in ids]


TIDY_STATE = "browser_tidy.json"   # in autarch/state/: skip_since, last_alert_skip, last_alert_many
SKIP_ALERT_AFTER = 3600            # alert when cleanup has been skipped this long continuously
ALERT_EVERY = 6 * 3600             # at most one alert per kind per 6 hours
MANY_PAGES = 5                     # more open pages than this (no worker running) is worth a line


def _tidy_state() -> dict:
    try:
        d = json.loads((STATE / TIDY_STATE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_tidy_state(st: dict) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / TIDY_STATE).write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        pass


def _alert(st: dict, key: str, text: str, now: float, log, notify) -> None:
    """Post one line to #executive-chat unless this kind was already posted in the last 6 hours."""
    if now - float(st.get(key) or 0) < ALERT_EVERY:
        return
    st[key] = now
    log(f"browser tidy alert: {text}")
    try:
        notify(text)
    except Exception as e:  # an alert failing must not break the runner
        log(f"browser tidy alert could not be posted: {e}")


def _default_notify(text: str) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import discord
    discord.post("chat", text)


def _not_running(e: BaseException) -> bool:
    """True for 'nothing listening on the CDP port' (browser simply not running)."""
    reason = getattr(e, "reason", e)
    return isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) in (111, 10061)


def tidy_browser(log=None, notify=None, now: float | None = None) -> int:
    """Close leftover tabs in Autarch's browser. Skipped while a worker is running (it may be
    using them). Owner-held targets and tabs protected by pending task approvals are spared
    (see pages_to_close). Every skip is logged, a skip lasting over 1 hour and an
    unusual number of open pages each post one line to #executive-chat (at most once per 6 hours
    per kind). `log(str)` and `notify(str)` default to print and a Discord post.
    Returns the number of tabs closed."""
    import urllib.request
    log = log or (lambda m: print(m, flush=True))
    notify = notify or _default_notify
    now = time.time() if now is None else now
    st = _tidy_state()

    def skipped(reason: str) -> int:
        since = float(st.get("skip_since") or 0) or now
        st["skip_since"] = since
        log(f"browser tidy skipped: {reason}")
        if now - since > SKIP_ALERT_AFTER:
            _alert(st, "last_alert_skip", f"Browser cleanup has been skipped for {(now - since) / 3600:.1f} h: {reason}.",
                   now, log, notify)
        _save_tidy_state(st)
        return 0

    from worker import active_workers
    if active_workers(STATE / "workers", strict=True):
        return skipped("a worker is running")
    approvals: list[dict] = []
    try:
        for line in (STATE / "approvals.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    approvals.append(json.loads(line))
                except ValueError:
                    pass
    except OSError as e:
        if not isinstance(e, FileNotFoundError):
            log(f"browser tidy: could not read approvals.jsonl: {e}")
    try:
        with urllib.request.urlopen(f"{CDP}/json/list", timeout=3) as r:
            pages = [t for t in json.loads(r.read()) if t.get("type") == "page"]
    except (OSError, ValueError) as e:
        if not (isinstance(e, OSError) and _not_running(e)):
            log(f"browser tidy: CDP page list failed: {type(e).__name__}: {e}")
        st["skip_since"] = 0   # nothing to clean, so nothing is being skipped
        _save_tidy_state(st)
        return 0
    block = blocking_approval(approvals, now)
    closed = 0
    if block:
        skipped(f"fresh hands-on approval {block.get('id', '?')} ({block.get('title', '')[:60]}) is open "
                f"and names no tab to keep (use tell.py approval --keep-url)")
    else:
        st["skip_since"] = 0
        browser_path = str(ROOT / "ops" / "browser")
        if browser_path not in sys.path:
            sys.path.insert(0, browser_path)
        from autarch_browser import owner_target_ids

        held = owner_target_ids(state=STATE)
        for t in pages_to_close(pages, approvals, now):
            if t["id"] in held:
                continue
            try:
                urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=3).read()
                closed += 1
            except OSError as e:
                log(f"browser tidy: closing page {t.get('id')} failed: {e}")
        if closed:
            log(f"browser tidy: closed {closed} of {len(pages)} page(s)")
    if len(pages) > MANY_PAGES:
        _alert(st, "last_alert_many",
               f"Autarch's browser had {len(pages)} pages open with no worker running; closed {closed}.", now, log, notify)
    _save_tidy_state(st)
    return closed

def low_disk(report: dict) -> bool:
    free = report.get("free_bytes")
    return free is not None and free < FREE_FLOOR_BYTES


if __name__ == "__main__":
    r = run()
    print(summary(r))
    for k, v in r.items():
        if isinstance(v, tuple) and (v[0] or v[1]):
            print(f"  {k}: {v[0]} file(s), {v[1] / 1e6:.1f} MB")
    sys.exit(0)
