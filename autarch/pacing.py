"""Show subscription pacing from saved readings without refreshing any provider."""
from __future__ import annotations

import json
import math
import msvcrt
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path

sys.dont_write_bytecode = True
from clock import eastern_instants, fmt_local
from state_io import atomic_write
from worker import DEFAULT_STOP_AT_USED, GEMINI_STOP_AT_LEFT, STATE, _config

HOUR = 3600
WEEK = 7 * 24 * HOUR
MAX_AGE = 2 * HOUR
TARGET_LEAD = 3 * HOUR
NOTICE_INTERVAL = 4 * HOUR
POOLS = {"claude": "claude_7d", "codex": "codex_weekly", "gemini": "gemini_used"}
LABELS = {"claude": "Claude 7-day", "codex": "Codex 7-day", "gemini": "Gemini weekly"}


def percent(value):
    try:
        number = float(value)
        if not isinstance(value, bool) and 0 <= number <= 100:
            return number
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def stamp(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value if math.isfinite(value) and 0 < value < 253402214400 else None
        parsed = datetime.fromisoformat(value.replace(" UTC", "+00:00").replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return value
    except (OSError, ValueError):
        pass
    return {}


def history(path):
    readings = {pool: {} for pool in POOLS}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(pool := row.get("source"), str) or pool not in POOLS:
                continue
            # Every history row repeats other pools' last readings. Only this source was sampled.
            if (at := stamp(row.get("at"))) and (used := percent(row.get(POOLS[pool]))) is not None:
                readings[pool][at] = used
    except (OSError, ValueError):
        pass
    return readings


def weekly_reading(pool, reading):
    if pool == "claude":
        return percent(reading.get("seven_day")), stamp(reading.get("seven_day_resets"))
    if pool == "codex":
        weekly = reading if "weekly_used_percent" in reading else {}
        primary = reading if reading.get("window") == "7-day" else {}
        return (percent(weekly.get("weekly_used_percent", primary.get("used_percent"))),
                stamp(weekly.get("weekly_resets")) or stamp(primary.get("resets")))
    left = percent(reading.get("left_percent"))
    return (100 - left if left is not None else None), stamp(reading.get("resets"))


def recent_rate(samples, measured, used):
    if not samples:
        return None
    cutoff = measured - 24 * HOUR
    start, baseline = samples[0]
    if start < cutoff:
        for (before, low), (after, high) in zip(samples, samples[1:]):
            if before <= cutoff <= after:
                # A long observation gap cannot tell us when the usage actually happened.
                if after - before > 6 * HOUR:
                    start, baseline = after, high
                else:
                    start = cutoff
                    baseline = low + (high - low) * (cutoff - before) / (after - before)
                break
    if measured - start < 6 * HOUR:
        return None
    return max(0, used - baseline) * HOUR / (measured - start)


def window_samples(readings, measured, used, reset):
    samples = sorted((at, value) for at, value in readings.items() if at < measured)
    samples.append((measured, used))
    drops = []
    segment = 0
    for index, ((before, high), (after, low)) in enumerate(zip(samples, samples[1:]), 1):
        if high - low >= 25:
            segment = index
            if high >= 60 and low <= 10 and after - before <= 2 * HOUR:
                drops.append((index, (before + after) / 2))
    inferred = False
    start = reset - WEEK if reset else None
    if reset is None and len(drops) >= 2:
        (_, prior), (index, latest) = drops[-2:]
        if index == segment and abs(latest - prior - WEEK) <= HOUR and measured < latest + WEEK:
            start, reset, inferred = latest, latest + WEEK, True
    start_conflicts = segment and start is not None and samples[segment - 1][0] > start + 2 * HOUR
    current = [point for point in samples[segment:] if start is None or point[0] >= start]
    return current, (None if start_conflicts else start), reset, inferred


def plan_change(config, now):
    try:
        change = config.get("plan_change") or {}
        midnight = datetime.combine(date.fromisoformat(change["date"]), time.min)
        at = eastern_instants(midnight)[0].timestamp()
        return at if now < at else None
    except (IndexError, KeyError, TypeError, ValueError):
        return None


@dataclass
class Pace:
    pool: str
    used: float | None
    measured: float | None
    ceiling: float
    reset: float | None
    deadline: float | None
    inferred: bool = False
    recent: float | None = None
    window: float | None = None
    required: float | None = None
    reset_projection: float | None = None
    deadline_projection: float | None = None
    early_hours: float = 0
    verdict: str = "pace unknown"
    reason: str = ""


def assess(pool, reading, readings, config, now):
    used, reset = weekly_reading(pool, reading)
    measured = stamp(reading.get("at"))
    ceiling = {"claude": 100, "gemini": 100 - GEMINI_STOP_AT_LEFT}.get(pool)
    if ceiling is None:
        ceiling = percent(config.get("stop_at_used_percent", DEFAULT_STOP_AT_USED))
        if ceiling is None:
            ceiling = DEFAULT_STOP_AT_USED
    change = plan_change(config, now) if pool == "codex" else None
    pace = Pace(pool, used, measured, ceiling, reset, None)
    start = None
    if used is not None and measured and measured <= now:
        samples, start, pace.reset, pace.inferred = window_samples(readings, measured, used, reset)
        pace.recent = recent_rate(samples, measured, used)
        if start is not None and start < measured < pace.reset:
            pace.window = used * HOUR / (measured - start)
    deadlines = [at for at in (pace.reset, change) if at is not None]
    pace.deadline = min(deadlines, default=None)
    if used is None or not measured or measured > now:
        pace.reason = "missing reading"
    elif pace.reset is not None and pace.reset <= now:
        pace.reason = "awaiting post-reset reading"
    elif now - measured > MAX_AGE:
        pace.reason = "stale reading"
    elif pace.deadline is None:
        pace.reason = "reset unknown"
    else:
        target = min(95, ceiling)
        hours_left = (pace.deadline - now) / HOUR
        goal_hours = hours_left - TARGET_LEAD / HOUR
        remaining = max(0, target - used)
        pace.required = remaining / goal_hours if goal_hours > 0 else (0 if not remaining else None)
        rate = pace.recent
        if rate is None and used < ceiling:
            pace.reason = "less than 6h of recent samples"
            return pace
        rate = rate or 0
        pace.deadline_projection = used + rate * hours_left
        if pace.reset is not None:
            pace.reset_projection = used + rate * (pace.reset - now) / HOUR
        if used >= ceiling:
            pace.early_hours = (pace.deadline - measured) / HOUR
        elif rate:
            pace.early_hours = hours_left - (ceiling - used) / rate
        if pace.early_hours > TARGET_LEAD / HOUR:
            pace.verdict = "over pace"
        elif used + rate * (goal_hours if goal_hours > 0 else hours_left) < target:
            pace.verdict = "under pace"
        else:
            pace.verdict = "on pace"
    return pace


def read_paces(state, now):
    usage = read_json(state / "usage.json")
    samples = history(state / "usage-history.jsonl")
    codex = _config().get("codex") or {}
    paces = []
    for pool in POOLS:
        reading = usage.get(pool)
        paces.append(assess(pool, reading if isinstance(reading, dict) else {}, samples[pool], codex, now))
    return paces, usage


def fmt_rate(rate):
    return "unknown" if rate is None else f"{rate * 24:.1f} points/day"


def fmt_percent(value):
    return "unknown" if value is None else f"{min(value, 100):.1f}%"


def describe(pace, now, usage):
    reset = fmt_local(pace.reset, date=True) if pace.reset is not None else "unknown"
    if pace.inferred:
        reset += " (inferred)"
    left = "unknown" if pace.reset is None else f"{max(0, (pace.reset - now) / HOUR):.1f}h"
    verdict = f"{pace.verdict} ({pace.reason})" if pace.reason else pace.verdict
    details = [f"{LABELS[pace.pool]}: {fmt_percent(pace.used)} used", f"reset {reset}, {left} left",
               f"~24h {fmt_rate(pace.recent)}", f"since start {fmt_rate(pace.window)}",
               f"at reset {fmt_percent(pace.reset_projection)}"]
    if pace.deadline is not None and pace.deadline != pace.reset:
        details.append(f"plan change spend-by {fmt_local(pace.deadline, date=True)} "
                       f"({(pace.deadline - now) / HOUR:.1f}h left), at spend-by "
                       f"{fmt_percent(pace.deadline_projection)}")
    details.append(f"need {fmt_rate(pace.required)} to reach {min(95, pace.ceiling):g}% "
                   f"3h early (ceiling {pace.ceiling:g}%)")
    if pace.pool == "claude":
        reading = usage.get("claude")
        short = percent(reading.get("five_hour")) if isinstance(reading, dict) else None
        details.append(f"5h {fmt_percent(short)} used, keep headroom for shared sessions")
    return " | ".join([*details, verdict])


def notice(state, now):
    """Claim at most one combined advisory per four hours across wait and health."""
    marker = state / "pacing-notice.json"
    try:
        if now - (stamp(read_json(marker).get("at")) or 0) < NOTICE_INTERVAL:
            return None
        paces, _ = read_paces(state, now)
        alerts = []
        for pace in paces:
            if pace.early_hours > 12:
                alerts.append(f"{LABELS[pace.pool]} over pace ({pace.early_hours:.0f}h early)")
            elif pace.deadline_projection is not None and pace.ceiling - pace.deadline_projection > 15:
                unused = pace.ceiling - pace.deadline_projection
                alerts.append(f"{LABELS[pace.pool]} under pace ({unused:.0f} points unused)")
        if alerts:
            with (state / "pacing-notice.lock").open("a+b") as lock:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                if now - (stamp(read_json(marker).get("at")) or 0) >= NOTICE_INTERVAL:
                    atomic_write(marker, json.dumps({"at": now}) + "\n", state / "tmp")
                    return "Subscription pacing: " + ", ".join(alerts) + " | python autarch/pacing.py"
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        pass  # An unavailable advisory should not interrupt either caller.
    return None


if __name__ == "__main__":
    now = datetime.now(timezone.utc).timestamp()
    paces, usage = read_paces(STATE, now)
    for pace in paces:
        print(describe(pace, now, usage))
