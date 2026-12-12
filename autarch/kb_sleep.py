"""Dispatch one detached KB consolidation and advance only a successful checkpoint."""
from __future__ import annotations

import errno
import hashlib
import json
import msvcrt
import os
import re
import stat
import subprocess
import time
import uuid
from argparse import Namespace
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from clock import eastern_local
from msg import RUN_ID_ENV
from state_io import atomic_write

SCOPE = ("kb", "docs/research", "ventures")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PENDING = "kb-sleep-pending.json"
NO_CHANGES = "kb-sleep-idle.json"
ACTIVE = "kb-sleep-active.json"
WRAPUP_SECONDS = 30 * 60
STOP_GRACE_SECONDS = 5 * 60


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write(state, path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False), state / "tmp")


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=20, creationflags=NO_WINDOW).stdout


def in_scope(name):
    path = PurePosixPath(name)
    return (name == path.as_posix() and not path.is_absolute() and "\\" not in name and ":" not in name
            and ".." not in path.parts and any(name.startswith(f"{prefix}/") for prefix in SCOPE)
            and path.suffix.lower() in {".md", ".markdown", ".rst", ".txt"} and name != "kb/INDEX.md")


def paths(output):
    return (name for name in output.decode("utf-8").split("\0") if in_scope(name))


def signature(root, name, checked_dirs=None):
    path = root / name
    checked_dirs = {} if checked_dirs is None else checked_dirs
    try:
        if path.parent not in checked_dirs:
            checked_dirs[path.parent] = path.parent.resolve().is_relative_to(root)
        if checked_dirs[path.parent] and stat.S_ISREG(path.lstat().st_mode):
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except (FileNotFoundError, IsADirectoryError):
        pass  # another worker may have removed it since the listing
    return None


def snapshot(root):
    names = paths(git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SCOPE))
    checked_dirs = {}
    return {name: digest for name in sorted(set(names))
            if (digest := signature(root, name, checked_dirs)) is not None}


def first_delta(root, before):
    base = git(root, "log", "--first-parent", "-1", f"--before={before}", "--format=%H", "HEAD").decode().strip()
    if not base:
        return None  # young repository: all eligible notes are new
    return set(paths(git(root, "diff", "--name-only", "--no-renames", "-z", base, "--", *SCOPE))) | set(
        paths(git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", *SCOPE)))


@contextmanager
def locked(state, wait=0):
    """Launcher and child share an OS lease, released on exit even after a crash."""
    state.mkdir(parents=True, exist_ok=True)
    with (state / "kb-sleep.lock").open("a+b") as handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno != errno.EACCES:
                    raise
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True


def artifacts(state, run_id):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("invalid KB sleep run ID")
    base = state / "tmp" / f"kb-sleep-{run_id}"
    return (base.with_suffix(".snapshot.json"), base.with_suffix(".changes.md"), base.with_suffix(".receipt.json"))


def hours(settings, key, default):
    duration = timedelta(hours=float(settings.get(key, default)))
    if duration <= timedelta(0):
        raise ValueError(f"kb_sleep.{key} must be positive")
    return duration


def due_at(state, settings):
    interval = hours(settings, "interval_hours", 24)
    marker = read(state / "kb-sleep.json") or {}
    last = [datetime.fromisoformat(stamp) for stamp in
            (marker.get("finished_at"), read(state / NO_CHANGES)) if stamp]
    if last:
        return max(last) + interval
    if before := read(state / "kb-sleep-bootstrap.json"):
        return datetime.fromisoformat(before) + interval


def active_run(state):
    from worker import alive, memguard

    active = read(state / ACTIVE)
    if active and alive(active["pid"]):
        if active.get("born") is None or memguard.created_at(active["pid"]) == active["born"]:
            return active


def active_sleep(state):
    return active_run(state) is not None


def overdue_warning(state, settings, *, at):
    if not settings.get("enabled", True) or active_sleep(state):
        return
    due = due_at(state, settings)
    if due is None and (pending := read(state / PENDING)):
        due = datetime.fromisoformat(pending["triggered_at"])
    delay = hours(settings, "warn_after_hours", 48)
    if due and at > due + delay:
        return f"KB sleep has been due for over {delay.total_seconds() / 3600:g} hours; arrange an idle window."


def poll(root, state, settings, *, at, principal_idle=None):
    """Keep a due request pending until the principal and all workers are idle."""
    if not settings.get("enabled", True) or (root / "STOP").exists() or (state / "wrapup" / "ALL").exists():
        return
    due = due_at(state, settings)
    if (due and at < due) or active_sleep(state):
        return
    path = state / PENDING
    pending = read(path)
    if pending is None:
        pending = {"triggered_at": (due or at).isoformat()}
        write(state, path, pending)
    if principal_idle is False:
        return
    status = launch(root, state, settings, at=at, principal_idle=principal_idle,
                    triggered_at=datetime.fromisoformat(pending["triggered_at"]))
    if status.startswith(("KB sleep started", "KB sleep skipped: no note changes")):
        path.unlink(missing_ok=True)
    return status


def principal_offline(root, state):
    """A CLI launch leaves idle-window dispatch to the runner whenever it is up."""
    import process_guard as procs

    lock = procs.read_state(state / "run.lock")
    runtime = procs.read_state(state / "runtime.json")
    if lock is None or runtime is None:
        return False
    for row in (lock, runtime):
        pid = procs.process_id(row.get("pid"))
        if pid and procs.alive(pid) is not False:
            return False
    matches, unknown = procs.scan(root / "autarch", "principal", watch=(runtime.get("principal_pid"),))
    return not (matches or unknown)


def launch(root, state, settings, *, force=False, pool="auto", at=None, triggered_at=None, principal_idle=None):
    """Return a local status line. Force bypasses the elapsed-time gate, never the change or lease gates."""
    import scheduler
    import worker

    if not force and not settings.get("enabled", True):
        return "KB sleep disabled."
    root = root.resolve()
    if (root / "STOP").exists() or (state / "wrapup" / "ALL").exists():
        return "KB sleep blocked by STOP or wrap-up."
    slot = state / ACTIVE
    # Serialize the scan and sleep reservation with worker startup and admission.
    with scheduler.locked(state), locked(state) as held:
        if not held or active_sleep(state):
            return "KB sleep already active."
        slot.unlink(missing_ok=True)
        if principal_idle is False or (principal_idle is None and not principal_offline(root, state)):
            return "KB sleep waiting for an idle principal."
        workers = worker.active_workers(state / "workers", strict=True)
        if any(row.get("born") is None or worker.memguard.created_at(row["pid"]) in (None, row["born"])
               for row in workers):
            return "KB sleep waiting for all workers to drain."
        at = at or datetime.now(timezone.utc)
        interval = hours(settings, "interval_hours", 24)
        marker = read(state / "kb-sleep.json")
        if not force and (due := due_at(state, settings)) and at < due:
            return "KB sleep not due."
        head = git(root, "rev-parse", "HEAD").decode().strip()
        current = snapshot(root)
        if marker:
            prior = marker["files"]
            changed = {name for name in current.keys() | prior.keys() if current.get(name) != prior.get(name)}
        else:
            bootstrap = state / "kb-sleep-bootstrap.json"
            before = read(bootstrap, ((triggered_at or at) - interval).isoformat())
            initial = first_delta(root, before)
            changed = set(current) if initial is None else initial
        if not changed:
            # A completed no-op resets the timer without claiming a consolidation checkpoint.
            write(state, state / NO_CHANGES, at.isoformat())
            return "KB sleep skipped: no note changes."
        if not marker and not bootstrap.exists():
            # A pool outage before the first success must not roll the review window forward.
            write(state, bootstrap, before)

        run_id = uuid.uuid4().hex
        plan, delta, receipt = artifacts(state, run_id)
        journal = f"journal/{eastern_local(at).date().isoformat()}.md"
        a = Namespace(title="KB sleep consolidation", priority="low", effort="medium", model=None, kb_sleep=True,
                      sleep_fallback=pool == "auto" and settings.get("fallback", "zen") == "zen",
                      zen=pool == "zen", free=False, gemini=False)
        try:
            write(state, plan, {"commit": head, "scanned_at": at.isoformat(), "files": current, "journal": journal})
            atomic_write(delta, "# KB sleep delta\n\n" + "\n".join(
                f"- {'Review' if name in current else 'Removed'} {json.dumps(name, ensure_ascii=False)}"
                for name in sorted(changed)) + "\n", state / "tmp")
            brief = (f"Read kb/SLEEP-BRIEF.md and carry it out for run {run_id}.\n"
                     f"Review the scoped delta in {delta.relative_to(root).as_posix()}. "
                     f"Append the report in {journal}. At the end use "
                     f"`python autarch/kb.py sleep-record {run_id} [--edited PATH ...]` as described in the brief.")
            if (root / "STOP").exists() or (state / "wrapup" / "ALL").exists():
                return "KB sleep blocked by STOP or wrap-up."
            pid = worker.start_detached(a, brief, run_id)
            write(state, slot, {"run_id": run_id, "pid": pid, "born": worker.memguard.created_at(pid)})
        finally:
            # A detached child must see its reservation before it can run.
            if not slot.exists():
                for path in (plan, delta, receipt):
                    path.unlink(missing_ok=True)
                worker.request_path(run_id).unlink(missing_ok=True)
        return f"KB sleep started ({run_id}, {len(changed)} note paths)."


@contextmanager
def claim(state, run_id):
    slot = state / ACTIVE
    with locked(state, wait=10) as held:
        active = read(slot) if held else None
        if not active or active["run_id"] != run_id or active["pid"] != os.getpid():
            yield False
            return
        try:
            yield True
        finally:
            for path in artifacts(state, run_id):
                path.unlink(missing_ok=True)
            slot.unlink(missing_ok=True)


def record(root, state, run_id, edited):
    """A worker acknowledges review and names only its own finished KB edits."""
    root = root.resolve()
    plan, _, receipt = artifacts(state, run_id)
    if os.environ.get(RUN_ID_ENV) != run_id or (read(state / ACTIVE) or {}).get(
            "run_id") != run_id:
        raise ValueError("sleep-record is only for the active sleep worker")
    if halted(root, state, run_id):
        raise ValueError("KB sleep was stopped or wrapped up")
    work = read(plan)
    journal = root / work["journal"]
    if f"<!-- kb-sleep:{run_id} -->" not in journal.read_text(encoding="utf-8"):
        raise ValueError("add the sleep report and its run ID comment to the day's journal first")
    own = {}
    for name in edited:
        if not in_scope(name) or not name.startswith("kb/"):
            raise ValueError("--edited must name a scoped, repository-relative KB note")
        if (digest := signature(root, name)) is None:
            raise ValueError("--edited must name an existing KB note")
        own[name] = digest
    write(state, receipt, own)


def halted(root, state, run_id):
    return any(path.exists() for path in (root / "STOP", state / "wrapup" / "ALL", state / "wrapup" / run_id,
                                          state / "tmp" / f"worker-{run_id}.stop"))


def finish(state, run_id, at=None):
    plan, _, receipt = artifacts(state, run_id)
    work, edited = read(plan), read(receipt)
    if work is None or edited is None:
        return False
    files = work["files"] | edited
    at = at or datetime.now(timezone.utc)
    write(state, state / "kb-sleep.json",
          {"commit": work["commit"], "scanned_at": work["scanned_at"], "finished_at": at.isoformat(), "files": files})
    return True
