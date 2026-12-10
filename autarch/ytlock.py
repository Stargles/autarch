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


def _youtube_config(config):
    try:
        return json.loads(Path(config).read_text(encoding="utf-8")).get("youtube", {})
    except FileNotFoundError:
        return {}


def _settings(config):
    youtube = _youtube_config(config)
    gap = float(youtube.get("min_gap_seconds", 8))
    cooldown = 60 * float(youtube.get("cooldown_minutes", 30))
    ceiling = 60 * float(youtube.get("max_cooldown_minutes", 120))
    if not all(math.isfinite(value) and value >= 0 for value in (gap, cooldown, ceiling)):
        raise ValueError("YouTube gap and cooldown must be finite and nonnegative")
    return gap, cooldown, max(cooldown, ceiling)


def _with_defaults(command, config):
    """Prepend yt-dlp defaults so explicit command-line options still win."""
    executable = Path(command[0]).name.lower().removesuffix(".exe")
    if executable in {"yt-dlp", "yt-dlp_x86", "yt-dlp_arm64"}:
        end = 1
    elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", executable):
        end = next((i + 2 for i, arg in enumerate(command[:-1])
                    if arg == "-m" and command[i + 1] == "yt_dlp"
                    and all(flag in {"-B", "-I", "-s", "-S", "-u", "-E"} for flag in command[1:i])), 0)
    else:
        end = 0
    if not end:
        return command
    youtube = _youtube_config(config)
    defaults = []
    if runtime := youtube.get("js_runtime"):
        defaults += ["--js-runtimes", runtime]
    if client := youtube.get("player_client"):
        # yt-dlp replaces an earlier whole extractor-args block for the same key.
        defaults += ["--extractor-args", f"youtube:player_client={client}"]
    return [*command[:end], *defaults, *command[end:]]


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
        for line in (output or "").splitlines():
            folded = line.lstrip().casefold()
            # Debug logs may report a rejected player client before another works.
            if folded.startswith("[debug]"):
                continue
            for marker in CHALLENGES:
                if marker.casefold() in folded:
                    return marker
    return None


class CooldownActive(RuntimeError):
    """A local refusal. No command ran and the pacing ledger was not changed."""

    def __init__(self, remaining):
        super().__init__(f"YouTube cooldown active. Try again in {math.ceil(remaining)}s.")


class _Slot:
    reason = None

    def observe(self, *outputs):
        """Record a challenge from diagnostics, not from video metadata or subtitles."""
        self.reason = self.reason or challenge_reason(*outputs)


@contextmanager
def slot(*, state=STATE, config=CONFIG, checkpoint=lambda: None):
    """Hold the shared slot for one command and pace from the preceding command's end.

    For custom Python callers, pass captured output to the yielded slot's observe()
    before exiting. run() does this automatically and is preferable for subprocesses.
    """
    state = Path(state)
    gap, cooldown, ceiling = _settings(config)
    ledger = state / "pacing.json"
    reported_until = None
    while True:
        with _locked(state, checkpoint):
            try:
                pacing = json.loads(ledger.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pacing = {}
            now = time.time()
            cool_until = pacing.get("cooldown_until", 0)
            if cool_until > now:
                raise CooldownActive(cool_until - now)
            gap_until = pacing.get("finished_at", 0) + gap
            if now >= gap_until:
                checkpoint()
                lease = _Slot()
                try:
                    yield lease
                finally:
                    end = time.time()
                    next_pacing = {"finished_at": end}
                    if lease.reason and cooldown:
                        previous = (round(cool_until - pacing.get("finished_at", 0), 3)
                                    if cool_until else 0)
                        delay = min(ceiling, max(cooldown, 2 * previous))
                        next_pacing.update(cooldown_until=end + delay, reason=lease.reason)
                    scratch = state.parent / "tmp" if state == STATE else state
                    atomic_write(ledger, json.dumps(next_pacing) + "\n", scratch)
                    if lease.reason and cooldown:
                        _say(f"cooldown set for {delay:g}s ({lease.reason}).")
                return
        # Do not hold the file lock during pacing. Each waiting process can see why.
        if gap_until != reported_until:
            _say(f"waiting {gap_until - now:.1f}s for YouTube minimum gap.")
            reported_until = gap_until
        # Check for worker wrap-up while waiting without keeping other callers out.
        time.sleep(min(1, max(0, gap_until - time.time())))


def run(command, *, timeout=None, **slot_options):
    """Run a command with captured UTF-8 output, without a new Windows console."""
    command = _with_defaults(command, slot_options.get("config", CONFIG))
    with slot(**slot_options) as lease:
        try:
            result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                    timeout=timeout, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired as exc:
            lease.observe(exc.stderr)
            raise
        lease.observe(result.stderr)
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
    except CooldownActive as exc:
        _say(str(exc))
        return 75
    except (OSError, ValueError, _Wrapup) as exc:
        _say(str(exc))
        return 1
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
