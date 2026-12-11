"""Wait inside a turn without going deaf.

  python autarch/wait.py [minutes]      (default 10, max 30)

Returns as soon as any of these happens, and says which:
  - Kevin sent a message (the runner logged it to state/inbox.jsonl),
  - worker mail for the principal is unread,
  - a reminder is due,
  - a worker finished, or a worker crossed an hour in the queue for the first time,
  - STOP was set,
  - the time ran out.
Use this instead of Start-Sleep: messages and worker results only reach you between tool
calls, so a long sleep leaves Kevin unanswered for its whole length.
The first wait with no saved checkpoint looks back one hour for worker results.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

import msg
import pacing
import scheduler
from remind import utc_now, wait_notice
from state_io import atomic_write
from worker import RESULTS, active_workers

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch" / "state"
RESULTS_SUBDIR = RESULTS.relative_to(STATE)
# There is no record of earlier looks before the first run of this version.
# Recover recent finishes without replaying the entire historical archive.
FIRST_WAIT_LOOKBACK = 3600


def inbox_size() -> int:
    try:
        return (STATE / "inbox.jsonl").stat().st_size
    except OSError:
        return 0


def workers() -> dict[str, dict] | None:
    try:
        return {w["registry"]: w for w in active_workers(STATE / "workers", strict=True)}
    except (OSError, ValueError, TypeError, KeyError):
        return None  # an unreadable snapshot is not a worker completion


def report_finished() -> bool:
    path = STATE / "worker-notices.json"
    results = STATE / RESULTS_SUBDIR
    with scheduler.locked(STATE):
        try:
            seen = set(json.loads(path.read_text(encoding="utf-8")))
            first_wait = False
        except FileNotFoundError:
            seen = set()
            first_wait = True
        cutoff = time.time() - FIRST_WAIT_LOOKBACK
        pending = []
        for result in results.glob("*.json"):
            run_id = result.stem
            if run_id in seen:
                continue
            try:
                if first_wait and result.stat().st_mtime < cutoff:
                    seen.add(run_id)
                    continue
                row = json.loads(result.read_text(encoding="utf-8"))
                title = " ".join(row["title"].split())
                ok = row["ok"]
                if not isinstance(ok, bool):
                    continue
                pending.append((float(row["finished"]), run_id, title, ok))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue  # don't mark unreadable results as seen
        if pending:
            lines = [f"{'ok' if ok else 'failed'} | {title} | {run_id}"
                     for _, run_id, title, ok in sorted(pending)]
            print("Workers finished:\n" + "\n".join(lines), flush=True)
            seen.update(run_id for _, run_id, _, _ in pending)
        if pending or first_wait:
            atomic_write(path, json.dumps(sorted(seen)), STATE / "tmp")
    return bool(pending)


def overdue_ids(snapshot):
    now = time.time()
    return {key for key, w in snapshot.items() if w.get("status") == "queued" and now - w["queued_since"] > 3600}


def overdue_notice(current):
    path = STATE / "queue-notices.json"
    if not overdue_ids(current) and not path.exists():
        return None
    with scheduler.locked(STATE):
        # Resample under the lock: two wait commands may have observed different queue snapshots.
        live = workers()
        if live is None:
            return None
        overdue = overdue_ids(live)
        try:
            previous = set(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            previous = set()
        if not overdue:
            path.unlink(missing_ok=True)
        elif overdue != previous:
            atomic_write(path, json.dumps(sorted(overdue)), STATE / "tmp")
        if new := overdue - previous:
            return f"{len(new)} workers queued over an hour: python autarch/worker.py --queue"
    return None


def reminder_due(started: datetime) -> str | None:
    try:
        return wait_notice(STATE, started)
    except (OSError, ValueError, KeyError, TypeError):
        return None  # retry the snapshot on the next poll


def main() -> int:
    started = utc_now()
    try:
        minutes = min(30.0, max(0.5, float(sys.argv[1]))) if len(sys.argv) > 1 else 10.0
    except ValueError:
        print(__doc__)
        return 2
    end = time.time() + minutes * 60
    size = inbox_size()
    checked_pacing = False
    while True:
        if (ROOT / "STOP").exists():
            print("STOP is set: checkpoint and stop.")
            return 0
        if inbox_size() != size:
            print("Kevin sent a message: it is waiting for you now (reply first with tell.py chat).")
            return 0
        try:
            mail = msg.notice(STATE)
        except (OSError, msg.MailError):
            mail = None  # retry an unreadable mailbox on the next poll
        if mail:
            print(mail)
            return 0
        if (text := reminder_due(started)) is not None:
            print(f"Reminder due: {text}")
            return 0
        if report_finished():
            return 0
        current = workers()
        if current is not None:
            if notice := overdue_notice(current):
                print(notice)
                return 0
        if not checked_pacing:
            checked_pacing = True
            if notice := pacing.notice(STATE, time.time()):
                print(notice)
                return 0
        remaining = end - time.time()
        if remaining <= 0:
            break
        time.sleep(min(3, remaining))
    current = workers()
    status = f"{len(current)} worker(s) registered." if current is not None else "Worker count unavailable."
    print(f"Waited {minutes:g} min; nothing new. {status}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.exit(main())
