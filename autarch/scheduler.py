"""Serialize admission across worker processes. Running jobs sample pressure on their existing watcher."""
from __future__ import annotations

import errno
import json
import msvcrt
import os
import time
from contextlib import contextmanager

import memguard
from state_io import atomic_write

RETRY_SECONDS = 15
BURST_SECONDS = 20
HEAVY_WAIT = 600
PRIORITIES = ("high", "normal", "low")


@contextmanager
def locked(state):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "admission.lock").open("a+b") as handle:
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno != errno.EACCES:
                    raise
                time.sleep(0.05)
        yield  # closing the handle releases the lock, including on process exit


def read(state):
    try:
        return json.loads((state / "admission.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save(state, ledger):
    atomic_write(state / "admission.json", json.dumps(ledger), state / "tmp")


def pressure_line(state, now=None):
    now = time.time() if now is None else now
    ledger = read(state)
    if ledger.get("pressure") and now - ledger["sampled"] < 30:
        return (f"Memory pressure: {ledger['available']} MB available, below the {ledger['floor']} MB floor "
                "for over 60 s. Admissions paused.")
    return ""


def sample_pressure(state):
    # All running jobs share one sample stream, even with an empty queue.
    with locked(state):
        now = time.time()
        ledger = read(state)
        elapsed = now - ledger.get("sampled", 0)
        if 0 <= elapsed < 4:
            return
        available = memguard.available_mb()
        floor = memguard.settings()["min_free_mb"]
        since = ledger.get("low_since") if 0 <= elapsed < 30 else None
        low = (since if since is not None else now) if available < floor else None
        pressure = low is not None and now - low >= 60
        if pressure and not ledger.get("pressure"):
            memguard.log("PRESSURE", f"{available} MB available, below {floor} MB for 60 s; admissions paused")
        elif ledger.get("pressure") and available >= floor:
            memguard.log("RECOVERY", f"{available} MB available; admissions resumed")
        ledger.update(sampled=now, low_since=low, available=available, floor=floor, pressure=pressure)
        save(state, ledger)


def order(row):
    return PRIORITIES.index(row["priority"]), row["queued_since"], row["registry"]


def reason(row, queued, available, cfg, now, *, browser_holders=None):
    """The first feasible candidate wins. An aged heavy waiter reserves the next heavy turn."""
    browser_holders = browser_holders or {}
    browser_full = len(browser_holders) >= cfg["max_browser"]

    def browser_blocked(w):
        # Existing queued rows (and memguard run requests) may not have a browser field.
        return browser_full and w.get("browser", False)

    if browser_blocked(row):
        return memguard.BrowserLock.wait_reason(browser_holders)
    queued = [w for w in queued if not browser_blocked(w)]

    def aged(w):
        return w["heavy"] and now - w["queued_since"] > HEAVY_WAIT

    slots = cfg["max_heavy"]
    holders = memguard.HeavyLock.holder(max_heavy=slots)
    full = len(holders) >= slots
    # Drain for an aged heavy waiter only when a slot is free. If all are occupied,
    # withholding light admissions cannot get the waiter started. Nor can it when no heavy
    # job of ours is running: the memory it waits for is the owner's, so light work proceeds.
    draining = not full and bool(holders) and any(aged(w) for w in queued)
    if draining and not row["heavy"]:
        return "waiting for a heavy worker queued over 10 minutes"
    held = memguard.reserved_mb(cfg, holders)
    candidates = (w for w in queued if not draining or w["heavy"])

    def rank(w):
        if aged(w):
            return -1, w["queued_since"], w["registry"]
        return order(w)

    for w in sorted(candidates, key=rank):
        if w["heavy"] and full:
            if w["registry"] == row["registry"]:
                return f"waiting for a heavy slot ({len(holders)}/{slots} in use)"
            continue
        try:
            memguard.plan_cap(w["heavy"], available, cfg, w.get("cap_mb"), held,
                              browser=w.get("browser", False))
        except memguard.Refused as exc:
            if w["registry"] == row["registry"]:
                return f"waiting for memory: {exc}"
            continue
        if w["registry"] == row["registry"]:
            return ""
        return f"waiting for {w['title']} ({w['priority']} priority) to start"
    raise RuntimeError("request missing from admission queue")


def admit_locked(state, row, queued):
    """Caller holds locked(state) until the granted worker's running registration is visible."""
    from kb_sleep import active_run

    if sleep := active_run(state):
        if row["registry"] != f"{sleep['run_id']}.json" or row["pid"] != sleep["pid"]:
            raise memguard.Refused("waiting for KB sleep")
        # These workers arrived after the reservation and cannot compete with it.
        queued = [row]
    now = time.time()
    ledger = read(state)
    recent = [(at, mb) for at, mb in ledger.get("starts", []) if 0 <= now - at < BURST_SECONDS]
    cfg = memguard.settings()
    measured = memguard.available_mb()
    burst = sum(mb for _, mb in recent)
    available = max(0, measured - burst)
    browser_slots = cfg["max_browser"]
    browser_holders = (memguard.BrowserLock.holder(state, browser_slots)
                       if any(w.get("browser") for w in queued) else {})
    why = reason(row, queued, available, cfg, now, browser_holders=browser_holders)
    if why:
        if burst and why.startswith("waiting for memory"):
            why += f" ({measured} MB measured, {burst} MB held for recent starts.)"
        raise memguard.Refused(why)
    browser = row.get("browser", False)
    browser_lock = memguard.BrowserLock(state, browser_slots) if browser else None
    try:
        if browser_lock:
            pid = os.getpid()
            browser_lock.acquire({"pid": pid, "born": memguard.created_at(pid), "title": row["title"][:200]})
        # Persist before allocating a Job Object. A crash can cost at most one burst window.
        cap = row.get("cap_mb")
        headroom = cfg["light_admit_mb"]
        startup = cfg["browser_admit_mb"] if browser else min(cap or headroom, headroom)
        ledger["starts"] = recent + [(now, startup)]
        save(state, ledger)
        try:
            job, heavy_lock = memguard.admit(row["title"], heavy=row["heavy"], cap_mb=cap,
                                            avail=available, browser=browser)
        except BaseException:
            ledger["starts"] = recent
            save(state, ledger)
            raise
    except BaseException:
        if browser_lock:
            browser_lock.release()
        raise
    tick = job.on_tick

    def monitor(job):
        if tick:
            tick(job)
        sample_pressure(state)

    job.on_tick = monitor
    return job, heavy_lock, browser_lock
