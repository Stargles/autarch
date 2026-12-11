"""Autarch health probes with a local log checkpoint and per-kind acknowledgements.

With no usable checkpoint, scan the last 24 hours. --all always uses that
window. --no-mark leaves the checkpoint untouched, even when problems are found.
--ack KIND acknowledges timestamped warnings of that kind through now (or --until).
New log events and live probes still report normally.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
from clock import fmt_local
from pacing import notice as pacing_notice
from process_guard import scan
from state_io import atomic_write

HERE = Path(__file__).resolve().parent
STATE = HERE / "state"
LOGS = ("watchdog.log", "runner.err.log", "run.log", "guard.log")
DAY = 86400
MAX_SCAN = 4 * 1024 * 1024
STAMP = re.compile(r"^\[?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))\]?\s+")
EXCEPTION = re.compile(r"^((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Warning)|KeyboardInterrupt|SystemExit|Exception|BaseException|ExceptionGroup)(?::\s*(.*))?$")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ACK_KINDS = ("watchdog-restart", "runner-traceback", "runner-crash", "restart-refused", "restart-rollback",
             "stale-principal", "auth", "workflow-post", "discord-post", "runner-pausing",
             "cap-hit", "orphan", "stuck", "leftover", "error")


def stamped(line):
    match = STAMP.match(line)
    if match:
        try:
            return datetime.fromisoformat(match[1].replace("Z", "+00:00")).timestamp(), line[match.end():]
        except ValueError:
            pass
    return None, line


def checkpoint(handle, stat, offset):
    # Detect rotation and the common case where a truncated file regrows past
    # the saved offset before the next invocation.
    handle.seek(max(0, offset - 256))
    return {"offset": offset, "inode": stat.st_ino,
            "tail": hashlib.sha256(handle.read(min(offset, 256))).hexdigest()}


def read_log(path, saved):
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return [], None, None, False, False
    with handle:
        stat = os.fstat(handle.fileno())
        offset = saved.get("offset") if isinstance(saved, dict) else None
        resumed = (type(offset) is int and 0 <= offset <= stat.st_size
                   and checkpoint(handle, stat, offset) == saved)
        start = offset if resumed else 0
        limited = stat.st_size - start > MAX_SCAN
        if limited:
            start = stat.st_size - MAX_SCAN
        handle.seek(start)
        data = handle.read(stat.st_size - start)
        # Leave a concurrent writer's incomplete final line for the next check.
        end = data.rfind(b"\n") + 1
        payload = data[:end]
        if limited and payload:
            payload = payload.partition(b"\n")[2]
        lines = payload.decode("utf-8", errors="replace").splitlines()
        return lines, stat.st_mtime, checkpoint(handle, stat, start + end), resumed, limited


def watchdog_events(lines):
    for line in lines:
        at, msg = stamped(line)
        # The preceding "starting it" line is only an attempt, not a restart.
        match = re.fullmatch(r"started runner pid (\d+)\s*", msg, re.I)
        if match:
            yield "watchdog-restart", 1, at, f"Watchdog restarted the runner (PID {match[1]})"


def exception_summary(kind, message):
    # Stderr and provider errors can carry credentials or task input. Only
    # emit the exception type and allowlisted diagnostics, never raw messages.
    code = re.match(r"\[(WinError|Errno) (\d+)\]", message or "")
    summary = f"{kind}: [{code[1]} {code[2]}]" if code else kind
    if kind == "PermissionError" and code and (code[1], code[2]) == ("WinError", "5"):
        summary += " Access is denied"
        if "runtime.tmp" in message and "runtime.json" in message:
            summary += " replacing runtime.json from runtime.tmp"
    return summary


def stderr_events(lines):
    pending = False
    at = None
    summary = None
    for line in lines:
        explicit, body = stamped(line)
        # Exception groups have a leading margin. Do not take indented stack
        # source lines for terminal exception lines.
        header = body.strip().removeprefix("+ ").startswith(("Traceback (most recent call last):",
                                                             "Exception Group Traceback (most recent call last):"))
        if header:
            if pending:
                yield "runner-traceback", 0, at, f"Runner traceback — {summary or 'exception line unavailable'}"
            at, pending, summary = explicit, True, None
            continue
        if body.startswith(("During handling of the above exception", "The above exception was the direct cause")):
            pending, summary = False, None  # report the final cause in a chained traceback
            continue
        match = EXCEPTION.fullmatch(body)
        if not match and pending and not summary:
            # A project-defined exception need not have an Error/Exception suffix.
            match = re.fullmatch(r"((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*):(?:\s*(.*))?", body)
        if match:
            if summary:
                yield "runner-traceback", 0, at, f"Runner traceback — {summary}"
            at, pending = explicit if explicit is not None else (at if pending else None), True
            summary = exception_summary(*match.groups())
        elif re.match(r"^(?:Fatal Python error:|Windows fatal exception:)", body):
            if pending:
                yield "runner-traceback", 0, at, f"Runner traceback — {summary or 'exception line unavailable'}"
            at, pending, summary = explicit, False, None
            yield "runner-crash", 0, at, "Runner crash — fatal interpreter error"
    if pending:
        yield "runner-traceback", 0, at, f"Runner traceback — {summary or 'exception line unavailable'}"


AUTH = re.compile(
    r"\bauthentication\b|\bauth(?:entication)? (?:error|failed|failure)\b|"
    r"\boauth\b|/login\b|\bnot logged in\b|\binvalid api key\b|\bunauthorized\b|"
    r"\bHTTP 401\b|\b(?:failed|unable) to (?:authenticate|sign in)\b|\b(?:can't|cannot) sign in\b", re.I)


def run_events(lines):
    last_auth = None
    for line in lines:
        at, msg = stamped(line)
        body = msg.lower()
        if re.search(r"\b(?:restart\s+refused|refused\s+(?:the\s+)?restart)\b", body):
            yield "restart-refused", 1, at, "Runner restart refused"
        if re.search(r"\b(?:restart|runner)\b.*\brolled back\b|\brolling\b.*\brunner\b.*\bback\b", body):
            yield "restart-rollback", 1, at, "Runner restart rolled back"
        stale = re.search(r"\bstale principal\b.*?\bpid[= ](\d+)\b", body)
        if "stale principal" in body and re.search(r"kill|terminat", body):
            action = ("force-killing its process tree" if "force-kill" in body else
                      "process tree terminated" if re.search(r"\b(?:killed|terminated)\b", body) else
                      "terminating its process tree")
            pid = f" (PID {stale[1]})" if stale else ""
            yield "stale-principal", 2, at, f"Stale principal{pid} — {action}"
        pause = re.match(r"pausing\b(?:\s+(\d+)m\b)?", body)
        if AUTH.search(msg) and not (pause and at is not None and at == last_auth):
            yield "auth", 2, at, "Authentication failure in run.log"
            last_auth = at
        if re.search(r"could not open (?:a )?#?workflows post", body):
            yield "workflow-post", 3, at, "Could not open a #workflows post"
        if "discord post failed" in body:
            yield "discord-post", 3, at, "Discord post failed"
        if pause:
            duration = f" for {pause[1]} minutes" if pause[1] else ""
            yield "runner-pausing", 4, at, f"Runner pausing{duration}"


GUARD_EVENT = re.compile(r"(CAP-HIT|ORPHAN|STUCK|LEFTOVER|ERROR) (.*)")


def guard_events(lines):
    """memguard.py's guard.log: a job that hit its memory cap, orphans killed after a job, processes that
    survived a job's termination, background work a job's end had to stop. Admissions/refusals are routine."""
    for line in lines:
        at, msg = stamped(line)
        match = GUARD_EVENT.fullmatch(msg.strip())
        if not match:
            continue
        kind, text = match[1], match[2][:220]
        if kind == "STUCK":
            yield "stuck", 0, at, f"Processes survived the end of a guarded job: {text}"
        elif kind == "ORPHAN":
            yield "orphan", 1, at, f"Orphaned processes found and killed after a guarded job: {text}"
        elif kind == "CAP-HIT":
            yield "cap-hit", 2, at, f"Memory cap hit: {text}"
        elif kind == "ERROR":
            yield "error", 2, at, f"Memory guard error: {text}"
        else:
            yield "leftover", 4, at, f"Background processes ended with their job: {text}"


def log_events(state, marker, now, all_logs, add, acks):
    offsets = {}
    for name, parse in zip(LOGS, (watchdog_events, stderr_events, run_events, guard_events)):
        saved = None if all_logs else marker.get("logs", {}).get(name)
        try:
            lines, mtime, cursor, resumed, limited = read_log(state / name, saved)
        except OSError:
            add(2, f"Could not read {name}; its log checkpoint was not advanced")
            if saved:
                offsets[name] = saved
            continue
        if cursor is None:
            continue
        offsets[name] = cursor
        if limited:
            add(2, f"{name} scan limited to its last 4 MiB")
        cutoff = now - DAY if all_logs else marker.get("last_check", now - DAY)
        for kind, priority, at, message in parse(lines):
            if not resumed and (at if at is not None else mtime) < cutoff:
                continue
            if at is not None and kind in acks and at <= acks[kind]:
                continue
            if at is not None:
                message += f" at {fmt_local(at, date=True)}"
            elif name == "runner.err.log":
                message += (" (undated stderr; log last written "
                            f"{fmt_local(mtime, date=True)})")
            add(priority, message)
    return offsets


def capture(args, timeout):
    return subprocess.run(args, cwd=HERE, capture_output=True, check=True,
                          stdin=subprocess.DEVNULL, timeout=timeout,
                          encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout


def processes():
    rows = csv.reader(capture(["tasklist.exe", "/FO", "CSV", "/NH"], 20).splitlines())
    table = {int(row[1]): row[0].lower() for row in rows if len(row) >= 2 and row[1].isdigit()}
    if not table:
        raise OSError("empty process snapshot")
    return table


def autarch_processes(add, notes):
    for role in ("runner", "principal"):
        try:
            matches, unknown = scan(HERE, role)
        except OSError:
            add(2, f"Could not verify live Autarch {role}s")
            continue
        count = len(matches)
        pids = ", ".join(map(str, sorted(matches)))
        if count >= 2:
            message = f"Two {role}s alive" if count == 2 else f"{count} {role}s alive"
            add(0, f"{message} (PIDs {pids})")
        elif count == 1:
            notes.append(f"One {role} alive (PID {pids})")
        elif not unknown:
            notes.append(f"No {role}s alive")
        if unknown:
            add(2, f"Could not rule out additional Autarch {role}s (PIDs {', '.join(map(str, sorted(unknown)))})")


def desktop_codex_pids(add=None):
    script = ('Get-CimInstance Win32_Process -Filter "Name=\'codex.exe\'" -ErrorAction Stop | '
              "Select-Object ProcessId,ExecutablePath | ConvertTo-Json -Compress")
    try:
        raw = capture(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], 20)
        rows = json.loads(raw) if raw.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        return {int(row["ProcessId"]) for row in rows
                if r"\windowsapps\openai.codex_" in (row.get("ExecutablePath") or "").casefold()}
    except subprocess.TimeoutExpired as exc:
        if add is not None:
            add(3, f"Desktop Codex process lookup timed out after {exc.timeout} s")
        return set()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return set()  # Keep the tasklist result if executable paths cannot be read.


def leftover_processes(pids, add=None):
    desktop = desktop_codex_pids(add) if "codex.exe" in pids.values() else set()
    for pid, name in sorted(pids.items()):
        if name in {"excel.exe", "codex.exe", "opencode.exe", "codex", "opencode"}:
            if name != "codex.exe" or pid not in desktop:
                yield pid, name


def workers(state, pids, sampled_at, add):
    live = []
    for path in sorted((state / "workers").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            pid = record["pid"]
            if type(pid) is not int or pid <= 0:
                raise ValueError
        except FileNotFoundError:
            continue  # worker finished and cleaned up while we were checking
        except (OSError, ValueError, KeyError, TypeError):
            add(2, "Could not read a worker registration")
            continue
        if pid in pids:
            live.append(record)
        elif path.exists():
            at = record.get("started")
            if type(at) in (int, float) and at >= sampled_at:
                continue  # registration may be newer than the process snapshot
            when = f" (started {fmt_local(at, date=True)})" if type(at) in (int, float) and 0 < at < 4e9 else ""
            add(2, f"Dead worker PID {pid} left its registration{when} "
                   f"(fix: python autarch/worker.py --stop {path.stem})")
    return live


EDGE_PROFILE_ARG = re.compile(
    r'(?:^|\s)(?:"--user-data-dir=([^"]+)"|--user-data-dir=(?:"([^"]+)"|([^\s"]+)))(?=\s|$)', re.I)


def leftover_autarch_edge_pids(state):
    browser_path = str(HERE.parent / "ops" / "browser")
    if browser_path not in sys.path:
        sys.path.insert(0, browser_path)
    from autarch_browser import PROFILE, owner_target_ids

    if owner_target_ids(state=state):
        return

    script = ('Get-CimInstance Win32_Process -Filter "Name=\'msedge.exe\'" -ErrorAction Stop | '
              "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    raw = capture(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], 20)
    rows = json.loads(raw) if raw.strip() else []
    if isinstance(rows, dict):
        rows = [rows]
    paths = {os.path.normcase(os.path.normpath(str(p))) for p in (PROFILE, PROFILE.resolve())}
    for row in rows:
        # Match the whole --user-data-dir argument, not a mention of the path
        # in a URL or a different profile whose name merely shares a prefix.
        arg = EDGE_PROFILE_ARG.search(row.get("CommandLine") or "")
        if arg:
            value = next(group for group in arg.groups() if group is not None)
            if os.path.normcase(os.path.normpath(value)) in paths:
                yield int(row["ProcessId"])


def snowflake(value):
    value = str(value)
    return value if re.fullmatch(r"\d{1,20}", value) else None


def orphan_threads(threads, live):
    ids = {snowflake(w.get("thread_id") or w.get("discord_thread_id") or w.get("tid")) for w in live}
    # Workers launched before registrations stored thread IDs can only be
    # matched by the title format used by worker.py. Match at most one apiece.
    legacy = Counter((w["title"].strip()[:60], w.get("started")) for w in live
                     if not (w.get("thread_id") or w.get("discord_thread_id") or w.get("tid"))
                     and isinstance(w.get("title"), str) and type(w.get("started")) in (int, float))
    by_id = {}
    for thread in threads:
        tid = snowflake(thread["id"])
        if tid is None:
            raise ValueError("invalid thread ID")
        if not (thread.get("archived") or (thread.get("thread_metadata") or {}).get("archived")):
            by_id[tid] = thread.get("name", "")
    for tid in sorted(by_id, key=int, reverse=True):
        if tid in ids:
            continue
        name = by_id[tid]
        if not isinstance(name, str):
            name = ""
        parts = name.removeprefix("\U0001f6e0").lstrip("\ufe0f ").rsplit(" · ", 2)
        created = ((int(tid) >> 22) + 1420070400000) / 1000
        candidates = []
        if name.startswith("\U0001f6e0") and len(parts) == 3:
            candidates = [key for key, count in legacy.items() if count and key[0] == parts[0]
                          and abs(key[1] - created) < 300]
        if candidates:
            legacy[min(candidates, key=lambda key: abs(key[1] - created))] -= 1
        else:
            yield tid


def active_workflows():
    # Existing REST retries can exceed the entire health budget. Keep them in
    # a bounded child process that subprocess.run reaps even on timeout.
    code = """
import json
import discord

for name in ("active_forum_threads", "list_active_threads", "active_threads"):
    if hasattr(discord, name):
        print(json.dumps(getattr(discord, name)("workflows")))
        break
else:
    print("null")
"""
    return json.loads(capture([sys.executable, "-B", "-c", code], 30))


def load_marker(state, add):
    try:
        marker = json.loads((state / "health.json").read_text(encoding="utf-8"))
        if (not isinstance(marker, dict) or not isinstance(marker.get("logs"), dict)
                or type(marker.get("last_check")) not in (int, float)
                or not 0 < marker["last_check"] <= time.time()):
            raise ValueError
        return marker
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        add(3, "Could not read the health checkpoint; using the last 24 hours")
        return {}


def save_marker(state, now, offsets):
    scratch = state / "tmp"
    scratch.mkdir(exist_ok=True)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="health-",
                                         suffix=".tmp", dir=scratch, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            json.dump({"last_check": now, "logs": offsets}, handle)
        temp.replace(state / "health.json")
    finally:
        temp.unlink(missing_ok=True)


def load_acks(state, now):
    try:
        acks = json.loads((state / "health-acks.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if (not isinstance(acks, dict) or any(k not in ACK_KINDS or type(at) not in (int, float)
                                          or not 0 < at <= now for k, at in acks.items())):
        raise ValueError("invalid health acknowledgements")
    return acks


def state_size_note(path, limit=15 * 1024):
    try:
        size = Path(path).stat().st_size
    except OSError:
        return None
    if size > limit:
        return f"WARNING: STATE.md is {size // 1024} KB; compact it (history to journal/)"
    return None


def handoff_note_warning(state):
    """Worker handoff notes are deleted when their continuation starts; more than 3 lying around means
    continuations are not starting."""
    try:
        left = len(list((state / "workers" / "handoffs").glob("*.md")))
    except OSError:
        return None
    if left > 3:
        return (f"{left} worker handoff notes are piling up in autarch/state/workers/handoffs "
                "(continuations are capped at 2 per brief; find out why they are not starting)")
    return None


def browser_handoff_warnings(state, now):
    browser_path = str(HERE.parent / "ops" / "browser")
    if browser_path not in sys.path:
        sys.path.insert(0, browser_path)
    import autarch_browser as browser

    approvals = browser.browser_approvals(state=state)
    records = browser.browser_handoffs(approvals, now=now, state=state)
    held = {row["task_id"] for _, row in records if "target_id" in row}
    overdue = {}
    for _, row in records:
        aid = row["task_id"]
        age = now - row["at"]
        if aid not in held and age >= 15 * 60 and browser.pending_task(approvals.get(aid, {})):
            overdue[aid] = max(age, overdue.get(aid, 0))
    return [f"Owner browser handoff {aid} has been pending for {age / 60:.0f} minutes without an open tab"
            for aid, age in sorted(overdue.items())]


def restart_request_warning(state, now=None):
    now = time.time() if now is None else now
    try:
        age = now - (state / "restart.request").stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError:
        return "Could not check the age of autarch/state/restart.request"
    if age > 2 * 3600:
        return f"Runner reload still pending: autarch/state/restart.request is {age / 3600:.1f} hours old"


def watchlist_warnings(root=HERE.parent, now=None):
    now = time.time() if now is None else now
    ops = root / "ops" / "WATCHLIST.md"
    try:
        mark = ops.stat().st_mtime
    except OSError:
        return ["ops/WATCHLIST.md is missing (the register of everything live)"]
    out = []
    for rel in ("ops/accounts.md", "journal/outbound.md"):
        try:
            if (root / rel).stat().st_mtime - mark > 600:
                out.append(f"{rel} changed after WATCHLIST.md \u2014 check the watch list has the new item")
        except OSError:
            pass
    if now - mark > 3 * DAY:
        out.append(f"ops/WATCHLIST.md has not been modified in {int((now - mark) // DAY)} days; walk it")
    return out


def cadence_warnings(root=HERE.parent, now=None):
    """Rows of the "Production cadence" table in ops/WATCHLIST.md whose Next due is more than 1 day past (Eastern)."""
    from datetime import date, timedelta
    from clock import eastern_local
    now = time.time() if now is None else now
    today = eastern_local(datetime.fromtimestamp(now, timezone.utc)).date()
    try:
        text = (root / "ops" / "WATCHLIST.md").read_text(encoding="utf-8")
    except OSError:
        return []
    out, in_section = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            in_section = line.startswith("## 0.")
        if not in_section:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.lstrip().startswith("|") or len(cells) < 5 or not re.fullmatch(r"\d{4}-\d\d-\d\d", cells[4]):
            continue
        try:
            due = date.fromisoformat(cells[4])
        except ValueError:
            continue
        if today - due > timedelta(days=1):
            out.append(f"Cadence overdue: {cells[0]} / {cells[1]} (due {cells[4]})")
    return out


SYNC_EVENT = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\] SYNC (START|RESULT: (\w+)(.*))$")


def public_sync_warning(log, now=None):
    """A warning if the last run of public_sync.py (the public GitHub mirror) failed or never finished."""
    now = time.time() if now is None else now
    try:
        with open(log, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    last = None
    for line in lines:
        m = SYNC_EVENT.match(line)
        if m:
            last = m
    if last is None:
        return None
    if last.group(2) == "START":
        started = datetime.strptime(last.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        if now - started > 3600:
            return "Public mirror sync started but did not finish (see autarch/state/public_sync.log)"
        return None
    if last.group(3) == "FAILED":
        return "Public mirror sync failed, so GitHub is behind: " + last.group(4).strip(" :")[:160] + " (see autarch/state/public_sync.log)"
    return None


def kb_notes(state):
    # The KB is advisory. Missing or broken KB data must not change the health exit code.
    try:
        from kb import KB
        kb = KB(HERE.parent, state=state)
        report = kb.lint()
        yield report.summary()
        yield from report.stale_owner_inbox
        count = sum(note.critical for note in kb.unread())
        if count:
            yield f"{count} new critical kb findings: python autarch/kb.py digest"
    except Exception as exc:
        yield f"KB check unavailable ({type(exc).__name__})"


def main(argv=None, state=STATE):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--all", action="store_true", help="scan the last 24 hours instead of using the checkpoint")
    ap.add_argument("--no-mark", action="store_true", help="leave the checkpoint unchanged")
    ap.add_argument("--ack", type=str.lower, choices=ACK_KINDS, metavar="KIND",
                    help="acknowledge timestamped warnings of this kind: " + ", ".join(ACK_KINDS))
    ap.add_argument("--until", metavar="ISO-TIME", help="acknowledge through this time with Z or a UTC offset (default: now)")
    args = ap.parse_args(argv)
    if args.until is not None and args.ack is None:
        ap.error("--until requires --ack")
    now = time.time()
    if args.ack:
        try:
            cutoff = now
            if args.until is not None:
                until = datetime.fromisoformat(args.until)
                if until.tzinfo is None:
                    raise ValueError
                cutoff = until.timestamp()
                if not 0 < cutoff <= now:
                    raise ValueError
        except (OSError, OverflowError, ValueError):
            ap.error("--until must be a past or current ISO timestamp with Z or a UTC offset")
        try:
            acks = load_acks(state, now)
            acks[args.ack] = max(cutoff, acks.get(args.ack, 0))
            atomic_write(state / "health-acks.json", json.dumps(acks) + "\n", state / "tmp")
        except (OSError, ValueError):
            ap.exit(1, "Could not update health acknowledgements\n")
        stamp = datetime.fromtimestamp(acks[args.ack], timezone.utc).isoformat()
        print(f"Acknowledged {args.ack} through {stamp}.")
        return 0
    problems, notes = [], []

    def add(priority, message):
        problems.append((priority, message))

    marker = {} if args.all else load_marker(state, add)
    try:
        acks = load_acks(state, now)
    except (OSError, ValueError):
        add(3, "Could not read health acknowledgements; reporting all matching log events")
        acks = {}
    offsets = log_events(state, marker, now, args.all, add, acks)
    autarch_processes(add, notes)
    threads = None
    try:
        threads = active_workflows()
        if threads is None:
            notes.append("Skipped #workflows orphan check — Discord active-thread helper unavailable")
        elif not isinstance(threads, list):
            raise ValueError
    except subprocess.TimeoutExpired as exc:
        add(3, f"Active #workflows post lookup timed out after {exc.timeout} s")
    except (OSError, ValueError, subprocess.SubprocessError):
        threads = None
        add(3, "Could not list active #workflows posts")
    live = None
    try:
        sampled_at = time.time()
        pids = processes()
        live = workers(state, pids, sampled_at, add)
        if not live:
            for pid, name in leftover_processes(pids, add):
                add(4, f"Leftover {name} PID {pid} with no live worker")
            if "msedge.exe" in pids.values():
                try:
                    for pid in leftover_autarch_edge_pids(state):
                        add(4, f"Leftover Autarch-profile msedge.exe PID {pid} with no live worker")
                except subprocess.TimeoutExpired as exc:
                    add(3, f"Leftover Autarch Edge process check timed out after {exc.timeout} s")
                except (OSError, ValueError, subprocess.SubprocessError):
                    add(3, "Could not check for leftover Autarch Edge processes")
    except subprocess.TimeoutExpired as exc:
        add(2, f"Windows process listing for workers and leftovers timed out after {exc.timeout} s")
    except (OSError, subprocess.SubprocessError):
        add(2, "Could not list Windows processes to check workers and leftovers")
    try:
        if threads is not None and live is not None:
            for tid in orphan_threads(threads, live):
                add(2, f"Open #workflows post {tid} has no live worker "
                       f"(fix: python autarch/worker.py --stop {tid})")
    except (ValueError, TypeError, KeyError, AttributeError):
        add(3, "Could not compare active #workflows posts with workers")
    try:
        age = now - (state / "usage.json").stat().st_mtime
        if age > 7200:
            add(5, f"Usage reading is {age / 3600:.1f} hours old (limit 2 hours)")
    except FileNotFoundError:
        add(5, "Usage reading missing (usage.json)")
    except OSError:
        add(5, "Could not check the age of usage.json")
    try:
        free = shutil.disk_usage(state).free
        if free < 10 * 1024 ** 3:  # same floor as housekeeping.py
            add(2, f"Autarch drive has {free / 1024 ** 3:.1f} GiB free (floor 10 GiB)")
    except OSError:
        add(3, "Could not check free disk space on the Autarch drive")
    for message in [*watchlist_warnings(), *cadence_warnings()]:
        add(3, message)
    try:
        from scheduler import pressure_line
        notes.append(__import__("memguard").owner_status())
        if pressure := pressure_line(state):
            add(2, pressure)
    except (OSError, ValueError):
        add(3, "Could not read scheduler pressure status")
    stale = handoff_note_warning(state)
    if stale:
        add(3, stale)
    try:
        for warning in browser_handoff_warnings(state, now):
            add(3, warning)
    except OSError as exc:
        add(3, f"Could not check owner browser handoffs ({type(exc).__name__})")
    if warning := restart_request_warning(state, now):
        add(3, warning)
    try:
        from kb_sleep import overdue_warning
        from worker import _config

        warning = overdue_warning(state, _config().get("kb_sleep") or {},
                                  at=datetime.fromtimestamp(now, timezone.utc))
        if warning:
            add(3, warning)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        add(3, f"Could not check KB sleep status ({type(exc).__name__})")
    mirror_warning = public_sync_warning(state / "public_sync.log", now)
    if mirror_warning:
        add(3, mirror_warning)
    note = state_size_note(HERE.parent / "STATE.md")
    if note:
        notes.append(note)
    if note := pacing_notice(state, now):
        notes.append(note)
    notes.extend(kb_notes(state))
    if not args.no_mark:
        try:
            save_marker(state, now, offsets)
        except OSError:
            add(3, "Could not save the health checkpoint")
    for _, message in sorted(problems, key=lambda item: item[0]):
        print(message)
    for note in notes:
        print(note)
    if not problems:
        print("HEALTH OK")
    return int(bool(problems))


if __name__ == "__main__":
    # Keep redirected console output reliable even on legacy Windows code pages.
    sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
