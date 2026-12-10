"""One shared yt-dlp slot. CLI: python autarch/ytlock.py run -- <command>."""
from __future__ import annotations

import argparse
import errno
import json
import math
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .state_io import atomic_write
else:
    from state_io import atomic_write

if os.name == "nt":
    import msvcrt
else:
    import fcntl

HERE = Path(__file__).resolve().parent
STATE = HERE / "state" / "youtube"
CONFIG = HERE / "config.json"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CHALLENGES = ("LOGIN_REQUIRED", "HTTP Error 429", "Sign in to confirm")


def _settings(config):
    try:
        youtube = json.loads(config.read_text(encoding="utf-8")).get("youtube", {})
    except FileNotFoundError:
        youtube = {}
    gap = float(youtube.get("min_gap_seconds", 8))
    cooldown = 60 * float(youtube.get("cooldown_minutes", 30))
    if not all(math.isfinite(value) and value >= 0 for value in (gap, cooldown)):
        raise ValueError("YouTube gap and cooldown must be finite and nonnegative")
    return gap, cooldown


def _say(message):
    print(f"ytlock: {message}", file=sys.stderr, flush=True)


@contextmanager
def _locked(state, checkpoint):
    state.mkdir(parents=True, exist_ok=True)
    # Never replace or delete the lock file. All processes must lock the same file.
    with (state / "slot.lock").open("a+b") as handle:
        handle.seek(0)
        while True:
            checkpoint()
            try:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                time.sleep(0.1)
        yield  # Closing the handle releases the OS lock, including on process exit.


def challenge_reason(*outputs):
    for output in outputs:
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        if output:
            folded = output.casefold()
            for marker in CHALLENGES:
                if marker.casefold() in folded:
                    return marker
    return None


class _Slot:
    reason = None

    def observe(self, *outputs):
        """Record a challenge from captured stdout, stderr, or partial timeout output."""
        self.reason = self.reason or challenge_reason(*outputs)


@contextmanager
def slot(*, state=STATE, config=CONFIG, checkpoint=lambda: None):
    """Hold the shared slot for one command and pace from the preceding command's end.

    For custom Python callers, pass captured output to the yielded slot's observe()
    before exiting. run() does this automatically and is preferable for subprocesses.
    """
    state = Path(state)
    gap, cooldown = _settings(Path(config))
    ledger = state / "pacing.json"
    reported = set()
    while True:
        with _locked(state, checkpoint):
            try:
                pacing = json.loads(ledger.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pacing = {}
            now = time.time()
            cool_until = pacing.get("cooldown_until", 0)
            gap_until = pacing.get("finished_at", 0) + gap
            if now >= max(cool_until, gap_until):
                checkpoint()
                lease = _Slot()
                try:
                    yield lease
                finally:
                    end = time.time()
                    next_pacing = {"finished_at": end}
                    if lease.reason and cooldown:
                        next_pacing.update(cooldown_until=end + cooldown, reason=lease.reason)
                    scratch = state.parent / "tmp" if state == STATE else state
                    atomic_write(ledger, json.dumps(next_pacing) + "\n", scratch)
                    if lease.reason and cooldown:
                        _say(f"cooldown set for {cooldown:g}s ({lease.reason}).")
                return
        # Do not hold the file lock during pacing. Each waiting process can see why.
        reason, until = ("cooldown", cool_until) if cool_until > now else ("minimum gap", gap_until)
        if (reason, until) not in reported:
            detail = f" ({pacing['reason']})" if reason == "cooldown" else ""
            _say(f"waiting {until - now:.1f}s for YouTube {reason}{detail}.")
            reported.add((reason, until))
        # Check for worker wrap-up while waiting without keeping other callers out.
        time.sleep(min(1, max(0, until - time.time())))


def run(command, *, timeout=None, **slot_options):
    """Run a command with captured UTF-8 output, without a new Windows console."""
    with slot(**slot_options) as lease:
        try:
            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                    timeout=timeout, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired as exc:
            lease.observe(exc.stdout, exc.stderr)
            raise
        lease.observe(result.stdout, result.stderr)
    return result


class _Wrapup(Exception):
    pass


def wrapup_requested(state=HERE / "state"):
    flags = state / "wrapup"
    names = ("ALL", os.environ.get("AUTARCH_RUN_ID") or "ALL", os.environ.get("AUTARCH_WRAPUP_ID") or "ALL")
    return any((flags / name).exists() for name in names)


def _worker_checkpoint():
    if wrapup_requested():
        raise _Wrapup("worker wrap-up requested")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, usage="%(prog)s run -- <command> [<arg> ...]")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv in (["-h"], ["--help"], ["run", "-h"], ["run", "--help"]):
        parser.print_help()
        return 0
    if argv[:2] != ["run", "--"] or len(argv) < 3:
        parser.error("expected run -- <command>")
    try:
        result = run(argv[2:], checkpoint=_worker_checkpoint)
    except KeyboardInterrupt:
        _say("interrupted")
        return 130
    except (OSError, ValueError, _Wrapup) as exc:
        _say(str(exc))
        return 1
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
