"""Close orphaned #workflows posts. CLI previews by default.

The live feed owns its agent list. For a one-off against an already running runner,
apply only explicitly reviewed thread IDs (`--apply ID ...`).
"""
from __future__ import annotations

import argparse
import time
from collections.abc import Iterable

import discord
from worker import active_workers

ORPHAN_NOTICE = "❌ Ended without a report (its process was stopped)"
STARTUP_GRACE = 120


def _protected(thread: dict, workers: list[dict], keep: set[str], now: float) -> bool:
    tid, name = thread["id"], thread["name"]
    created = ((int(tid) >> 22) + 1420070400000) / 1000
    if tid in keep or now - created < STARTUP_GRACE:
        return True
    for w in workers:
        if w.get("thread_id"):
            if tid == w["thread_id"]:
                return True
        elif w.get("title"):
            # A legacy worker cannot backfill its thread ID. Also covers an in-flight
            # create whose response has not arrived yet.
            prefix = "🛠 " + str(w["title"]).strip()[:60] + " · "
            if name.startswith(prefix) and abs(created - w.get("post_started", w["started"])) < 300:
                return True
    return False


def sweep(*, keep: Iterable[str] = (), only: set[str] | None = None,
          dry_run: bool = False, log=print) -> tuple[list[dict], list[dict]]:
    """Return (previewed/closed, failed). Registry read failures abort before any archive."""
    threads = discord.active_forum_threads("workflows")
    workers = active_workers(strict=True)  # read after the forum snapshot
    keep = set(keep)
    affected, failed = [], []
    for thread in sorted(threads, key=lambda t: int(t["id"])):
        tid, title = thread["id"], thread["name"]
        if _protected(thread, workers, keep, time.time()):
            if dry_run:
                log(f"Kept {tid} {title}")
            continue
        if only is not None and tid not in only:
            continue
        if not dry_run:
            try:
                # It may have finished normally between listing and reading the registry.
                current = discord.get_thread(tid)
                if current["thread_metadata"]["archived"]:
                    continue
                # The archive PATCH can fail after the message succeeded. Don't post it
                # again on the next sweep.
                if not any(m.get("content") == ORPHAN_NOTICE for m in discord.recent(tid, limit=10)):
                    discord.post_to(tid, ORPHAN_NOTICE, nonce=f"o{tid}")
                name = current["name"]
                name = "❌ " + name.removeprefix("🛠 ").removeprefix("🤖 ").removeprefix("❌ ").removeprefix("✅ ")
                discord.edit_thread(tid, name=name[:100], archived=True, locked=True)
            except Exception as e:
                log(f"Could not close {tid} {title}: {e}")
                failed.append(thread)
                continue
        log(f"{'Would close' if dry_run else 'Closed'} {tid} {title}")
        affected.append(thread)
    return affected, failed


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="list candidates (default)")
    mode.add_argument("--apply", nargs="+", metavar="ID", help="close only these reviewed candidates")
    p.add_argument("--keep", action="append", default=[], metavar="ID", help="protect this thread ID")
    a = p.parse_args()
    only = set(a.apply) if a.apply else None
    affected, failed = sweep(keep=a.keep, only=only, dry_run=only is None)
    if only is not None:
        missed = only - {t["id"] for t in affected + failed}
        if missed:
            print("Not closed (protected or not active): " + ", ".join(sorted(missed)))
        return int(bool(failed or missed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
