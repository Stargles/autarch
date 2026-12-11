"""Schedule a one-time or repeating reminder for the Autarch principal."""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from calendar import isleap
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from clock import eastern_instants, eastern_local, fmt_local
from state_io import RETRY_DELAYS, atomic_write

STATE = Path(__file__).resolve().parent / "state"
UTC_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z", re.I)
ET_TIME = re.compile(r"(?:(tomorrow|[a-z]{3}\s+\d{1,2})\s+)?(\d{1,2}):(\d{2})\s*(AM|PM)(?:\s+ET)?", re.I)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_every(value: str) -> int:
    """Parse a fixed repeat interval in hours."""
    value = value.strip().lower()
    value = {"daily": "1d", "weekly": "7d"}.get(value, value)
    match = re.fullmatch(r"([0-9]+)([dh])", value)
    if not match or not (count := int(match[1])):
        raise ValueError("repeat interval must be a positive number of days or hours (e.g. 3d or 12h), daily, or weekly")
    return count * (24 if match[2] == "d" else 1)


def parse_when(value: str, at: datetime | None = None) -> datetime:
    at = at if at is not None else utc_now()
    value = value.strip()
    offset = re.fullmatch(r"\+([0-9]+)([mhd])", value, re.I)
    if offset:
        target = at + timedelta(**{dict(m="minutes", h="hours", d="days")[offset[2].lower()]: int(offset[1])})
    elif UTC_TIME.fullmatch(value):
        target = datetime.fromisoformat(value.upper())
    elif match := ET_TIME.fullmatch(value):
        date, hour, minute, period = match.groups()
        if not 1 <= int(hour) <= 12:
            raise ValueError("invalid 12-hour clock hour")
        hour = int(hour) % 12 + (12 if period.lower() == "pm" else 0)
        local = eastern_local(at)
        wall = local.replace(hour=hour, minute=int(minute), second=0, microsecond=0, tzinfo=None)
        if date and date.lower() == "tomorrow":
            wall += timedelta(days=1)
        elif date:
            month, day = date.lower().split()
            # Validate the date in a leap year, then find the first real Eastern
            # instant on that month and day (skipping non-leap years and DST gaps).
            wall = wall.replace(year=2000, month=MONTHS.index(month) + 1, day=int(day))
            for year in range(local.year, datetime.max.year + 1):
                if (wall.month, wall.day) == (2, 29) and not isleap(year):
                    continue
                for target in eastern_instants(wall.replace(year=year)):
                    if target > at:
                        return target
            raise ValueError("reminder time must be in the future")
        # On a fall-back day, the second occurrence can still be in the future.
        # Time-only requests skip a spring-forward gap. Explicit dates do not.
        for _ in range(1 if date else 3):
            instants = eastern_instants(wall)
            for target in instants:
                if target > at:
                    return target
            if date:
                if not instants:
                    raise ValueError("that Eastern time does not exist")
                break
            wall += timedelta(days=1)
        raise ValueError("reminder time must be in the future")
    else:
        raise ValueError('use UTC (2026-12-07T19:00Z), an offset (+90m, +2h, +1d), or Eastern time ("Dec 7 2:00 PM", "2:00 PM", "tomorrow 9:30 AM")')
    if target <= at:
        raise ValueError("reminder time must be in the future")
    return target.astimezone(timezone.utc)


@contextmanager
def edit(state: Path):
    """Serialize read-modify-replace across CLI and runner processes."""
    state.mkdir(parents=True, exist_ok=True)
    with (state / "reminders.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Closing the handle releases the lock, including on exceptions or process exit.
        yield read(state)


def read(state: Path) -> list[dict]:
    path = state / "reminders.json"
    for delay in (*RETRY_DELAYS, None):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def save(state: Path, rows: list[dict]) -> None:
    atomic_write(state / "reminders.json", json.dumps(rows, indent=2, ensure_ascii=False) + "\n", state / "tmp")


def pending(rows: list[dict]) -> list[dict]:
    return sorted((r for r in rows if r["status"] == "pending"), key=lambda r: datetime.fromisoformat(r["due_at"]))


def due(state: Path, at: datetime) -> list[dict]:
    return [r for r in pending(read(state)) if datetime.fromisoformat(r["due_at"]) <= at]


def wait_notice(state: Path, started: datetime, at: datetime | None = None) -> str | None:
    """Also notice a dispatch that raced ahead of wait.py's next poll."""
    at = at if at is not None else utc_now()
    for row in sorted(read(state), key=lambda r: datetime.fromisoformat(r["due_at"])):
        if row["status"] == "pending" and datetime.fromisoformat(row["due_at"]) <= at:
            return row["text"]
        if row.get("dispatch_at") and datetime.fromisoformat(row["dispatch_at"]) >= started:
            return row["text"]
    return None


def claim(state: Path, reminder_id: str, at: datetime) -> dict | None:
    with edit(state) as rows:
        for r in pending(rows):
            if r["id"] == reminder_id and datetime.fromisoformat(r["due_at"]) <= at:
                # Persist before writing to the non-transactional principal stdin. An
                # interrupted dispatch has unknown outcome and must not be replayed.
                r.update(status="dispatching", dispatch_at=utc_stamp(at))
                save(state, rows)
                return r
    return None


def finish(state: Path, reminder_id: str, delivered_at: datetime | None) -> None:
    with edit(state) as rows:
        r = next(r for r in rows if r["id"] == reminder_id)
        if r["status"] != "dispatching":  # The series was cancelled after claim.
            return
        if delivered_at is None:
            r.update(status="pending")
            r.pop("dispatch_at")
        else:
            r.update(status="delivered", delivered_at=utc_stamp(delivered_at))
            if hours := r.get("repeat_hours"):
                target = datetime.fromisoformat(r["due_at"])
                interval = timedelta(hours=hours)
                # Keep the original cadence. Only the first slot strictly after delivery is pending.
                slots = max(1, (delivered_at - target) // interval + 1)
                r.update(status="pending", due_at=utc_stamp(target + slots * interval))
        save(state, rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=STATE, help="use an alternate state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("when", help='UTC, a relative offset, or Eastern time like "Jan 6 2:00 PM" (next occurrence)')
    add.add_argument("text")
    add.add_argument("--every", metavar="INTERVAL", help="repeat every Nd or Nh, daily, or weekly")
    commands.add_parser("list")
    commands.add_parser("cancel").add_argument("id")
    args = parser.parse_args(argv)
    state = args.state_dir
    try:
        if args.command == "add":
            text = args.text.strip()
            if not text:
                raise ValueError("reminder text cannot be blank")
            repeat_hours = parse_every(args.every) if args.every is not None else None
            with edit(state) as rows:
                at = utc_now()
                target = parse_when(args.when, at)
                rid = "R" + uuid4().hex[:12]
                row = dict(id=rid, set_at=utc_stamp(at), due_at=utc_stamp(target), text=text, status="pending")
                if repeat_hours is not None:
                    if timedelta(hours=repeat_hours) > datetime.max.replace(tzinfo=timezone.utc) - target:
                        raise ValueError("next occurrence is outside the supported date range")
                    row["repeat_hours"] = repeat_hours
                rows.append(row)
                save(state, rows)
            print(f"Added {rid} for {fmt_local(target, date=True)}.")
        elif args.command == "list":
            rows = pending(read(state))
            for r in rows:
                suffix = ""
                if hours := r.get("repeat_hours"):
                    every = f"{hours // 24}d" if hours % 24 == 0 else f"{hours}h"
                    suffix = f"  (every {every})"
                print(f"{r['id']}  {fmt_local(datetime.fromisoformat(r['due_at']), date=True)}  {r['text']}{suffix}")
            if not rows:
                print("No pending reminders.")
        else:
            with edit(state) as rows:
                row = next((r for r in rows if r["id"] == args.id), None)
                if row is None or not (row["status"] == "pending" or
                                       (row["status"] == "dispatching" and row.get("repeat_hours"))):
                    raise ValueError(f"no pending reminder {args.id}")
                row.update(status="cancelled")
                save(state, rows)
            print(f"Cancelled {args.id}.")
    except (OSError, ValueError, OverflowError) as e:
        parser.exit(2, f"Reminder error: {e}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
