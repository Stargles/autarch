"""Wait inside a turn without going deaf.

  python autarch/wait.py [minutes]      (default 10, max 30)

Returns as soon as any of these happens, and says which:
  - Kevin sent a message (the runner logged it to state/inbox.jsonl),
  - a reminder is due,
  - a worker finished (its registry file disappeared or its process exited),
  - STOP was set,
  - the time ran out.
Use this instead of Start-Sleep: messages and worker results only reach you between tool
calls, so a long sleep leaves Kevin unanswered for its whole length.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

from remind import utc_now, wait_notice
from worker import active_workers

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch" / "state"


def inbox_size() -> int:
    try:
        return (STATE / "inbox.jsonl").stat().st_size
    except OSError:
        return 0


def workers() -> set[str] | None:
    try:
        return {w["registry"] for w in active_workers(STATE / "workers", strict=True)}
    except (OSError, ValueError, TypeError, KeyError):
        return None  # an unreadable snapshot is not a worker completion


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
    size, running = inbox_size(), workers()
    while True:
        if (ROOT / "STOP").exists():
            print("STOP is set: checkpoint and stop.")
            return 0
        if inbox_size() != size:
            print("Kevin sent a message: it is waiting for you now (reply first with tell.py chat).")
            return 0
        if (text := reminder_due(started)) is not None:
            print(f"Reminder due: {text}")
            return 0
        current = workers()
        if current is not None:
            done = running - current if running is not None else set()
            if done:
                print(f"{len(done)} worker(s) finished: read the background task output or run worker.py --results.")
                return 0
            running = current
        remaining = end - time.time()
        if remaining <= 0:
            break
        time.sleep(min(3, remaining))
    current = workers()
    status = f"{len(current)} worker(s) still running." if current is not None else "Worker count unavailable."
    print(f"Waited {minutes:g} min; nothing new. {status}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
