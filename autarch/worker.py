"""Run one task on a worker, with its own #workflows post.

Codex (ChatGPT subscription) is Autarch's main worker. Free OpenRouter models run the same
Codex agent (files, shell, web) at no cost and draw on no subscription. Claude subagents are
only for necessary heavier thinking.

  python autarch/worker.py --title "Build the January pack" [--effort low|medium|high] --file brief.md
  python autarch/worker.py --title "..." "the brief as text"
  python autarch/worker.py --free [--model vendor/name:free] --title "..." --file brief.md
  python autarch/worker.py --gemini [--model gemini-4-hydrogen-high] --title "..." --file brief.md
  python autarch/worker.py --zen [--model <id>] --title "..." --file brief.md
  python autarch/worker.py --claude-api [--model sonnet|haiku|opus] --title "..." --file brief.md
  python autarch/worker.py --heavy [--cap-mb N] ...   a heavy media job (render, TTS, ffmpeg, Blender): see below
  python autarch/worker.py --usage          worker allowance and Claude API credit readings
  python autarch/worker.py --stop TARGET    stop a worker by run ID, PID or exact title (also cleans up dead runs)
  python autarch/worker.py --wrap-up TARGET|all|clear [--reason "..."]   ask a worker (or all) to stop at its next
                                            clean point and hand off; nothing is killed. `clear` removes the flags.
  python autarch/worker.py --results [N]    recent finished reports (default 10)
  python autarch/worker.py --free-models    the free OpenRouter models available right now
  python autarch/worker.py --zen-models     the free OpenCode Zen models right now, and which may run

There is no cap on how many workers run at once (Kevin, 2026-12-06): pace on the allowance
readings instead. A Codex worker refuses to start when its allowance is used up to config.json
codex.stop_at_used_percent (default 95, currently 100 per Kevin) or no fresh reading exists. An OpenRouter worker accepts only `:free` models, checks the account's
spend before and after, and blocks all further OpenRouter runs if spend ever rises. Free
models may log prompts: never give an OpenRouter or Zen worker secrets, account logins or browser
work. A Zen worker (OpenCode Zen, pay-as-you-go for its paid models) accepts only models that are
on the allow-list in config.json ("zen.free_models") AND priced $0 in and out on Zen's live model
list AND run through one of two routes: Responses-API models through the Codex CLI, chat-completions models
(most of the free ones) through the opencode CLI pinned to that single model with every other provider
disabled. `--go` (OpenCode Go) is
deliberately refused: Go can fall back to the pay-as-you-go balance. A Gemini worker runs Google's Antigravity agent on Kevin's Gemini plan (signed in once,
paid AI-credit overages forced off) and refuses when 5% or less of its weekly allowance is left.
Memory guard (memguard.py, after the Dec 8 freeze): every worker's whole process tree runs in a Windows Job Object
with a memory cap (light 2 GB; heavy up to 5 GB, lowered to fit), below-normal CPU and low memory priority, and
kill-on-close; when the worker ends for any reason the job is terminated, checked empty and swept for orphans.
A worker starts only if available memory minus its cap stays >= guard.min_free_mb; only one heavy worker at a time
(--heavy, or the title/brief mentions render/TTS/ffmpeg/Blender). Cap hits go into the report and guard.log.
Long tasks: run it with the Bash tool's run_in_background and a description starting
"Codex worker:", "Free worker:", "Gemini worker:" or "Claude API worker:".
"""
from __future__ import annotations

import argparse
import _winapi
import base64
import calendar
import contextlib
import io
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE = HERE / "state"
WORKERS = STATE / "workers"
WORKER_RUNS = WORKERS / "runs"
RESULTS = WORKER_RUNS / "results"
USAGE = STATE / "usage.json"
USAGE_HISTORY = STATE / "usage-history.jsonl"
sys.path.insert(0, str(HERE))
import discord  # noqa: E402
import claude_api  # noqa: E402
import feed  # noqa: E402
import memguard  # noqa: E402
import nowindow  # noqa: E402
from clock import fmt_local  # noqa: E402
from state_io import atomic_write  # noqa: E402

DEFAULT_STOP_AT_USED = 95.0   # config.json codex.stop_at_used_percent overrides it (Kevin 2026-12-06: 100)
OPENROUTER = "https://openrouter.ai/api/v1"
OR_BLOCK = STATE / "openrouter.blocked"   # written if OpenRouter spend ever rises; Kevin removes it
OR_DEFAULT = "nvidia/nemotron-3-ultra-550b-a55b:free"
ZEN = "https://opencode.ai/inference"
ZEN_ENV = "OPENCODE_ZEN_API_KEY"
ZEN_KEY_FILE = Path.home() / ".autarch-secrets" / "opencode_zen_key.txt"   # Kevin saves a fresh Zen key here
ZEN_AUTH = Path.home() / ".local" / "share" / "opencode" / "auth.json"   # only its "opencode" (Zen) entry is used
ZEN_DEFAULT = "tinsel-alpha-free"
OPENCODE_HOME = STATE / "opencode-home"   # private XDG dirs for the opencode CLI: no auth.json, no global config, no key
OPENCODE_TIMEOUT_MIN = 120                # wall clock for one opencode worker run; config zen.timeout_minutes overrides
RATE_RE = re.compile(r"429|too many requests|rate.?limit|FreeUsageLimit|free usage limit", re.I)
AGY = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
GEMINI_DEFAULT = "gemini-4-hydrogen-high"
GEMINI_STOP_AT_LEFT = 5.0
GEMINI_NOTE = """
You are running in Google's Antigravity agent. Do not use your browser_* tools: Autarch's
browser belongs to one Codex worker at a time. Work with files and shell commands only.
"""
FREE_NOTE = f"""
This worker runs on a free model whose provider may log prompts. Do not open, read or print
anything in the repo's secrets\\ folder (also reachable as {Path.home() / '.autarch-secrets'}),
do not search or list inside it, do not sign in to any account, and do not drive
a browser. If the task needs any of those, stop and say so in your report.
"""
FLUSH = 6
STOP_LINE = "Stopped by the principal."
THREAD_ID = re.compile(r"[0-9]{17,20}")

PREAMBLE = """You are a worker for Autarch, an AI-run business owned by Kevin. The repository is
{root}. Do the task below completely before you finish: no background processes left running,
no "I'll wait for..." endings. Rules: never spend money and never enter Kevin's bank, tax or
identity details; create accounts or change account settings only when the task says so; edit
autarch/ only when the task is Autarch maintenance (any file there, selftest.py included), and
never edit CHARTER.md (the principal changes it on Kevin's word) or STOP; do not git
commit, push or publish anything unless the task says so; never print secrets. Put scratch files
(screenshots, test output, temporary scripts) in {root}\\autarch\\state\\tmp, which is cleaned
automatically, not in the repo or %TEMP%. Clean up before you finish: close every browser tab and
window you opened (unless the task says to leave one open for Kevin) and shut Autarch's browser only
with `python ops/browser/autarch_browser.py stop` or by closing its pages, never taskkill/Stop-Process on
msedge (force-killing leaves ghost windows in Alt+Tab), stop every process you
started, and delete your scratch files. Verify load-bearing facts against primary sources. Finish with a short plain report: what you did, which files you changed or
created, and anything you could not verify.
Customer-facing text (listings, pages, guides, posts, emails, video scripts) follows docs/WRITING.md (no AI-sounding phrasing); check your text against its banned list before you finish.
If you put anything live or start an open loop outside this repo (a new account, channel, listing, page, post, comment, submission for review, message awaiting a reply), add or update its row in ops/WATCHLIST.md before you finish (follow that file's format), and say so in your report.
A very long job may stop at a clean point instead of running out of room. If you do, end your final report with a line `HANDOFF NOTE` followed by what is done, what is left and which files you touched; one continuation worker will pick it up from there. If the job is nearly finished, just finish it.
Between steps (after each file you finish, each command, each page), check whether {root}\\autarch\\state\\wrapup\\ALL or {root}\\autarch\\state\\wrapup\\{run_id} exists. If either does, start nothing new: finish or undo only the step in hand, save your work to files, clean up as above, and end your report with `HANDOFF NOTE` and what is done, what is left and the files you touched.

TASK
"""

MAX_CONTINUATIONS = 2
HANDOFF_NOTE = re.compile(r"^[ \t>*#_-]*HANDOFF NOTE[ \t*_]*:?[ \t]*\n(.+)\Z", re.M | re.S)
CLAUDE_REMINDER = (
    "Context note: this session is at about {k}k tokens. When you reach a clean point (nothing half-done, "
    "scratch files and browser tabs cleaned up), consider wrapping up. If work remains, end your final "
    "report with a line `HANDOFF NOTE` followed by what's done, what's left and the files you touched; "
    "a continuation worker will pick it up. If you're nearly finished, just finish normally."
)


def codex_binary() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
    found = sorted(root.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime)
    if not found:
        raise SystemExit("Codex CLI not found under %LOCALAPPDATA%\\OpenAI\\Codex\\bin")
    return found[-1]


def codex_defaults() -> tuple[str, str]:
    model, effort = "codex default", "default"
    try:
        for line in (Path.home() / ".codex" / "config.toml").read_text(encoding="utf-8").splitlines():
            m = re.match(r'\s*(model|model_reasoning_effort)\s*=\s*"([^"]+)"', line)
            if m and m.group(1) == "model":
                model = m.group(2)
            elif m:
                effort = m.group(2)
    except OSError:
        pass
    return model, effort


def read_usage() -> dict:
    try:
        return json.loads(USAGE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _atomic_write(path: Path, text: str) -> None:
    atomic_write(path, text, STATE / "tmp")


def _append_usage_history(key: str, u: dict) -> None:
    now_ts = time.time()
    cutoff = now_ts - 30 * 86400
    c = u.get("claude") or {}
    x = u.get("codex") or {}
    g = u.get("gemini") or {}
    o = u.get("openrouter") or {}
    z = u.get("zen") or {}
    gemini_used = None
    if g.get("left_percent") is not None:
        try:
            gemini_used = round(100.0 - float(g["left_percent"]), 2)
        except (TypeError, ValueError):
            gemini_used = None
    rec = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts)),
        "source": key,
        "claude_5h": c.get("five_hour"),
        "claude_7d": c.get("seven_day"),
        "codex_used": x.get("used_percent"),
        "codex_weekly": x.get("weekly_used_percent",
                              x.get("used_percent") if x.get("window") == "7-day" else None),
        "gemini_used": gemini_used,
        "openrouter_runs": o.get("runs_today"),
        "openrouter_spend": o.get("spend"),
        "zen_runs": z.get("runs_today"),
    }
    lines: list[str] = []
    if USAGE_HISTORY.exists():
        try:
            for raw in USAGE_HISTORY.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                    at = calendar.timegm(time.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ"))
                    if at >= cutoff:
                        lines.append(json.dumps(row, ensure_ascii=False))
                except (ValueError, KeyError, TypeError):
                    continue
        except FileNotFoundError:
            pass
    lines.append(json.dumps(rec, ensure_ascii=False))
    _atomic_write(USAGE_HISTORY, "\n".join(lines) + "\n")


def write_usage(key: str, value: dict) -> None:
    STATE.mkdir(exist_ok=True)
    # The runner and independent worker processes can update both files concurrently.
    with (STATE / "usage.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        u = read_usage()
        u[key] = value
        _atomic_write(USAGE, json.dumps(u, indent=2))
        try:
            _append_usage_history(key, u)
        except OSError as e:
            print(f"[worker] usage history write failed: {e}", file=sys.stderr)


def _record_worker_start(pool: str, started: float) -> None:
    """Keep a minimal record after the active-worker PID file is removed."""
    try:
        WORKER_RUNS.mkdir(exist_ok=True)
        path = WORKER_RUNS / f"{uuid.uuid4().hex}.json"
        _atomic_write(path, json.dumps({"pool": pool, "started": started}))
        for old in WORKER_RUNS.glob("*.json"):
            try:
                if old.stat().st_mtime < started - 30 * 86400:
                    old.unlink(missing_ok=True)
            except FileNotFoundError:
                pass  # another worker pruned it
    except OSError as e:
        print(f"[worker] run history write failed: {e}", file=sys.stderr)


def _codex_weekly(limits: dict, window_key: str, used_key: str, reset_key: str) -> dict:
    for name in ("primary", "secondary"):
        window = limits.get(name) or {}
        if window.get(window_key) == 7 * 1440 and window.get(used_key) is not None:
            return {"weekly_used_percent": window[used_key], "weekly_resets": window.get(reset_key)}
    return {}


def codex_rate_limits(thread_id: str) -> dict | None:
    """The latest allowance reading Codex logged for this run."""
    files = list((Path.home() / ".codex" / "sessions").rglob(f"rollout-*{thread_id}.jsonl"))
    if not files:
        return None
    last = None
    for line in files[0].read_text(encoding="utf-8", errors="replace").splitlines():
        if '"rate_limits"' in line:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            stack = [ev]
            while stack:  # the reading sits a few levels down; find it without pinning the shape
                o = stack.pop()
                if isinstance(o, dict):
                    if isinstance(o.get("rate_limits"), dict):
                        last = o["rate_limits"]
                    stack.extend(o.values())
                elif isinstance(o, list):
                    stack.extend(o)
    return last


def codex_live_usage(timeout: float = 25) -> dict | None:
    """A fresh Codex allowance reading from the app-server (account/rateLimits/read); starts no model.

    Records it in usage.json and returns it, or None if the reading could not be taken."""
    try:
        proc = subprocess.Popen([str(codex_binary()), "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, SystemExit):
        return None
    result: dict = {}

    def talk() -> None:
        def send(o: dict) -> None:
            proc.stdin.write(json.dumps(o) + "\n")
            proc.stdin.flush()

        def wait(i: int) -> dict:
            for line in proc.stdout:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("id") == i:
                    return o
            return {}

        send({"id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "autarch_usage", "version": "1"}, "capabilities": {"experimentalApi": True}}})
        wait(1)
        send({"method": "initialized", "params": {}})
        send({"id": 2, "method": "account/rateLimits/read",
              "params": {"excludeResetCreditDetails": True, "supportsLunaReserve": False}})
        result.update(wait(2).get("result") or {})

    t = threading.Thread(target=talk, daemon=True)
    t.start()
    t.join(timeout)
    proc.kill()
    proc.wait()
    limits = result.get("rateLimits") or {}
    prim = limits.get("primary") or {}
    if prim.get("usedPercent") is None:
        return None
    win = prim.get("windowDurationMins")
    reading = {
        "used_percent": float(prim["usedPercent"]),
        "window": f"{round(win / 1440)}-day" if win and win >= 1440 else f"{win}-minute",
        "resets": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(prim["resetsAt"])) if prim.get("resetsAt") else None,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "live",
        **_codex_weekly(limits, "windowDurationMins", "usedPercent", "resetsAt"),
    }
    write_usage("codex", reading)
    return reading


def reading_age_minutes(reading: dict | None) -> float:
    try:
        at = calendar.timegm(time.strptime(reading["at"], "%Y-%m-%dT%H:%M:%SZ"))
        return (time.time() - at) / 60
    except (TypeError, KeyError, ValueError):
        return float("inf")


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError as e:
        if e.winerror == 87:  # ERROR_INVALID_PARAMETER: no such PID
            return False
        if e.winerror == 5:  # access denied: conservatively treat it as live
            return True
        raise
    try:
        return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
    finally:
        _winapi.CloseHandle(handle)


def active_workers(folder: Path | None = None, *, strict: bool = False) -> list[dict]:
    live = []
    try:
        paths = list((WORKERS if folder is None else folder).iterdir())
    except FileNotFoundError:
        return live
    except OSError:
        if strict:
            raise
        return live
    for f in paths:
        if f.suffix != ".json":
            continue
        try:
            w = json.loads(f.read_text(encoding="utf-8"))
            if alive(int(w["pid"])):
                live.append(dict(w, registry=f.name))
        except FileNotFoundError:
            continue  # it finished and removed the record while we scanned
        except (OSError, ValueError, TypeError, KeyError):
            if strict:
                raise
    return live


def usage_time(value: str | None, pattern: str = "%Y-%m-%dT%H:%M:%SZ") -> str:
    try:
        return fmt_local(datetime.strptime(value, pattern), date=True)
    except (TypeError, ValueError):
        return "unknown"


def reset_time(reading: dict) -> str:
    return usage_time(reading.get("resets"), "%Y-%m-%d %H:%M UTC")


def usage_text() -> str:
    u = read_usage()
    lines = []
    c = u.get("claude")
    if c:
        lines.append(f"Claude: 5-hour {c.get('five_hour', '?')}% used, 7-day {c.get('seven_day', '?')}% used "
                     f"(read {usage_time(c.get('at'))})")
    else:
        lines.append("Claude: no reading yet")
    lines.append(claude_api.reading(_config().get("claude_api") or {}))
    x = u.get("codex")
    if x:
        lines.append(f"Codex: {x.get('used_percent', '?')}% of its {x.get('window', '?')} window used, resets "
                     f"{reset_time(x)} (read {usage_time(x.get('at'))}); workers refuse at {codex_stop_at_used():g}% used")
    else:
        lines.append("Codex: no reading yet")
    g = u.get("gemini")
    if g:
        lines.append(f"Gemini (Kevin's plan, Antigravity): {g.get('left_percent', '?')}% of the weekly allowance left, "
                     f"resets {usage_time(g.get('resets'))} (read {usage_time(g.get('at'))})")
    else:
        lines.append("Gemini: no reading yet")
    o = u.get("openrouter")
    if OR_BLOCK.exists():
        lines.append("OpenRouter: BLOCKED (spend rose; see autarch/state/openrouter.blocked)")
    elif o:
        lines.append(f"OpenRouter free models: {o.get('runs_today', 0)} worker run(s) today (UTC {o.get('date')}), "
                     f"spend ${o.get('spend', '?')}"
                     + (f", rate-limited until {o['limited_until']}" if o.get("limited_until") else ""))
    else:
        lines.append("OpenRouter free models: not used yet")
    z = u.get("zen")
    if z:
        lines.append(f"OpenCode Zen free models: {z.get('runs_today', 0)} worker run(s) today (UTC {z.get('date')})"
                     + (f", rate-limited until {z['limited_until']}" if z.get("limited_until") else ""))
    else:
        lines.append("OpenCode Zen free models: not used yet")
    lines.append(f"Workers running: {len(active_workers())} (no fixed cap; pace on the readings above)")
    return "\n".join(lines)


def gemini_usage() -> dict | None:
    """A fresh reading of Kevin's Gemini plan allowance from `agy usage` (starts no model)."""
    try:
        out = subprocess.run([str(AGY), "usage"], capture_output=True, text=True, timeout=60,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Weekly Limit Remaining\s+(\d+(?:\.\d+)?)%\s+(\S+)", out)
    if not m:
        return None
    reading = {"left_percent": float(m.group(1)), "resets": m.group(2),
               "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    write_usage("gemini", reading)
    return reading


def or_get(path: str) -> dict:
    import urllib.request
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    req = urllib.request.Request(OPENROUTER + path, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def or_spend() -> float:
    """Total dollars this OpenRouter key has ever spent. Free models must leave it unchanged."""
    return float(or_get("/key")["data"].get("usage") or 0)


def _config() -> dict:
    try:
        # A fresh checkout has no config.json (git-ignored): fall back to config.example.json.
        config = HERE / "config.json" if (HERE / "config.json").exists() else HERE / "config.example.json"
        return json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def codex_stop_at_used() -> float:
    """Percent of the Codex allowance used at which worker.py refuses (config.json codex.stop_at_used_percent)."""
    try:
        return float((_config().get("codex") or {}).get("stop_at_used_percent", DEFAULT_STOP_AT_USED))
    except (TypeError, ValueError):
        return DEFAULT_STOP_AT_USED


def zen_allowed() -> list[str]:
    """The only Zen models a worker may run: ids Kevin approved, from config.json."""
    return [str(m) for m in (_config().get("zen") or {}).get("free_models") or []]


def zen_key() -> str | None:
    """The Zen API key (the "opencode" entry only; never "anthropic" or "opencode-go"). Read at runtime, never printed."""
    key = os.environ.get(ZEN_ENV, "").strip()
    if key:
        return key
    try:
        key = ZEN_KEY_FILE.read_text(encoding="utf-8").strip()
        if key:
            return key
    except OSError:
        pass
    try:
        entry = json.loads(ZEN_AUTH.read_text(encoding="utf-8")).get("opencode") or {}
        return str(entry.get("key") or "").strip() or None
    except (OSError, ValueError, AttributeError):
        return None


def zen_get(path: str, key: str | None = None) -> dict:
    req = urllib.request.Request(ZEN + path, headers={"User-Agent": "autarch-worker"})
    if key:
        req.add_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def zen_free_models() -> list[dict]:
    """Zen chat models whose live list price is $0 for input and output (the list itself is public)."""
    out = []
    for m in zen_get("/v1/models")["data"]:
        text = (m.get("cost") or {}).get("text") or {}
        if (m.get("type") == "chat" and (text.get("input") or {}).get("price") == 0
                and (text.get("output") or {}).get("price") == 0):
            out.append(m)
    return sorted(out, key=lambda m: -((m.get("limit") or {}).get("context") or 0))


def taskkill_tree(pid: int, timeout: float | None = None) -> int:
    return subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                          creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout).returncode


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill a child and everything it started (taskkill /T), so no tool subprocess is left running."""
    taskkill_tree(proc.pid)
    try:
        proc.kill()
    except OSError:
        pass


def zen_route(m: dict) -> tuple[str | None, str]:
    """How a live Zen model can run: ("codex", responses base url), ("opencode", chat-completions base url)
    or (None, why). Both base urls must sit under Zen's own host."""
    apis = m.get("api") or {}
    resp = str((apis.get("responses") or {}).get("base_url") or "")
    chat = str((apis.get("chat-completions") or {}).get("base_url") or "")
    if resp.startswith(ZEN + "/"):
        return "codex", resp
    if chat.startswith(ZEN + "/"):
        return "opencode", chat
    return None, f"offers neither the Responses nor the chat-completions API on Zen (api: {', '.join(apis) or 'none'})"


def zen_preflight(model: str, base: str, key: str) -> float | None:
    """One tiny request straight to Zen (Responses wire). Returns the seconds to wait if Zen answers 429, else None.
    Any other answer (including an error about the request itself) means the pool is not rate-limited."""
    body = json.dumps({"model": model, "input": "ok", "max_output_tokens": 16}).encode()
    req = urllib.request.Request(base.rstrip("/") + "/responses", body, {
        "Content-Type": "application/json", "Authorization": "Bearer " + key, "User-Agent": "autarch-worker"})
    try:
        urllib.request.urlopen(req, timeout=40).read()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                return max(60.0, float(e.headers.get("Retry-After") or 3600))
            except ValueError:
                return 3600.0
    except Exception:
        pass
    return None


def free_models() -> list[dict]:
    models = [m for m in or_get("/models")["data"] if m["id"].endswith(":free")
              and "tools" in (m.get("supported_parameters") or [])
              and all(str(v) in ("0", "0.0") for v in (m.get("pricing") or {}).values() if v is not None)]
    return sorted(models, key=lambda m: -(m.get("context_length") or 0))


class Thread:
    """Batches lines into the worker's #workflows post."""

    def __init__(self, tid: str | None):
        self.tid, self.buf, self.last = tid, [], 0.0

    def add(self, line: str) -> None:
        if line.strip():
            self.buf.append(line.strip())
        if time.time() - self.last >= FLUSH:
            self.flush()

    def flush(self) -> None:
        if not self.buf or not self.tid:
            self.buf = []
            return
        text, self.buf, self.last = "\n".join(self.buf), [], time.time()
        try:
            discord.post_to(self.tid, text)
        except Exception as e:
            print(f"[worker] discord post failed: {e}", file=sys.stderr)


def note(item: dict) -> str | None:
    kind = item.get("type")
    if kind == "command_execution":
        cmd = str(item.get("command") or "").strip().splitlines()
        return f"-# \U0001f527 {cmd[0][:110]}" if cmd else None
    if kind == "file_change":
        paths = [os.path.basename(c.get("path", "")) for c in item.get("changes") or [] if isinstance(c, dict)]
        return f"-# ✏️ edit {', '.join(p for p in paths if p)[:110] or 'files'}"
    if kind == "web_search":
        return f"-# \U0001f50e {str(item.get('query') or '')[:110]}"
    if kind == "mcp_tool_call":
        return f"-# \U0001f527 {item.get('server', '')}:{item.get('tool', '')}"
    return None


class WorkerRun:
    def __init__(self, run_id: str, title: str):
        self.registry = WORKERS / f"{run_id}.json"
        self.record = {"pid": os.getpid(), "title": title, "started": time.time(), "stop_protocol": 1}
        self.proc = None
        self.job = self.lock = None     # the memory guard: every process this run starts lives in self.job
        self.guard_result = None

    def register(self) -> None:
        _atomic_write(self.registry, json.dumps(self.record, ensure_ascii=False))

    def bind_thread(self, thread_id: str) -> None:
        self.record["thread_id"] = thread_id
        self.register()

    def stop_requested(self) -> bool:
        return stop_path(self.registry.stem).exists()

    def check_stop(self) -> None:
        if self.stop_requested():
            raise SystemExit(130)

    def save_claude_cost(self, metering: dict | None) -> None:
        if metering is None:
            self.record.pop("claude_cost", None)
        else:
            self.record["claude_cost"] = metering
        self.register()

    def save_claude_estimate(self, estimate: dict | None) -> None:
        """Persist streamed token counts (priced, labelled estimated) so a stop or crash settles near the truth."""
        if estimate is None:
            self.record.pop("claude_estimate", None)
        else:
            self.record["claude_estimate"] = estimate
        self.register()

    def guard(self, a, brief: str) -> str | None:
        """Memory admission and this run's Job Object. Returns the refusal reason, or None when admitted."""
        heavy = bool(getattr(a, "heavy", False)) or memguard.looks_heavy(a.title, brief)
        try:
            self.job, self.lock = memguard.admit(f"worker {a.title}", heavy=heavy, cap_mb=getattr(a, "cap_mb", None))
        except memguard.Refused as e:
            return str(e)
        self.record["guard"] = {"heavy": heavy, "cap_mb": self.job.cap_mb}
        self.register()
        return None

    def end_guard(self) -> str:
        """Terminate the run's job (everything the agent started, background processes included), check it is
        empty, sweep for orphans, release the heavy lock. Idempotent. Returns a report line ("" if nothing to say)."""
        if self.job is not None:
            job, lock, self.job, self.lock = self.job, self.lock, None, None
            self.guard_result = memguard.finish(job, lock)
        note = (self.guard_result or {}).get("note")
        return f"[guard] {note}." if note else ""

    def spawn(self, cmd, **kw):
        self.check_stop()
        if (ROOT / "STOP").exists():
            raise SystemExit("REFUSED: STOP is set.")
        if self.job is None:
            raise RuntimeError("no memory-guard job: WorkerRun.guard() must admit the run before it starts anything")
        proc = self.proc = self.job.spawn(cmd, **kw)   # created suspended, put in the job, then resumed

        def watch_stop():
            while proc.poll() is None:
                if self.stop_requested() or (ROOT / "STOP").exists():
                    kill_tree(proc)
                    return
                time.sleep(1)

        threading.Thread(target=watch_stop, daemon=True).start()
        return proc

    def cleanup(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            kill_tree(self.proc)
            self.proc.wait()
        try:
            self.end_guard()
        except Exception as e:   # kill-on-close still ends the job when this process exits
            print(f"[worker] memory guard cleanup failed: {e}", file=sys.stderr)
        (WRAPUP / self.registry.stem).unlink(missing_ok=True)   # never ALL: that is cleared with --wrap-up clear
        try:
            if not self.stop_requested():
                self.registry.unlink(missing_ok=True)
        except OSError as e:
            print(f"[worker] could not remove registry: {e}", file=sys.stderr)


# WMI is the creator, so Windows tree kills and the principal's console/job do not
# own this process. Win32_ProcessStartup accepts DETACHED_PROCESS but not CREATE_NO_WINDOW (WMI status 21), so
# the worker itself has NO console, and every console program it starts would get a new visible console (a
# Windows Terminal tab on Windows 11). Hence run_detached() calls nowindow.install() first, and every child the
# worker starts passes creationflags=CREATE_NO_WINDOW (selftest.py checks that). Preserve the
# caller's environment via PowerShell stdin, never its arguments or a disk file.
WMI_CREATE = r"""
$ErrorActionPreference = 'Stop'
$p = [Console]::In.ReadToEnd() | ConvertFrom-Json
$startup = ([wmiclass]'Win32_ProcessStartup').CreateInstance()
$startup.CreateFlags = [uint32] $p.flags
$startup.EnvironmentVariables = [string[]] @($p.environment)
$r = ([wmiclass]'Win32_Process').Create($p.command, $p.cwd, $startup)
Write-Output "$($r.ReturnValue) $($r.ProcessId)"
"""


def spawn_detached(cmd: list[str]) -> int:
    data = json.dumps({
        "command": subprocess.list2cmdline(cmd), "cwd": str(Path.cwd()),
        "flags": subprocess.DETACHED_PROCESS, "environment": [f"{k}={v}" for k, v in os.environ.items()],
    }).encode("ascii")
    command = base64.b64encode(WMI_CREATE.encode("utf-16-le")).decode("ascii")
    p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                       input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    status = p.stdout.split()
    if p.returncode or len(status) != 2 or status[0] != b"0" or not status[1].isdigit():
        raise RuntimeError("local Windows process creation failed" +
                           (f" (WMI status {int(status[0])})" if status and status[0].isdigit() else ""))
    return int(status[1])


def request_path(run_id: str) -> Path:
    return STATE / "tmp" / f"worker-{run_id}.json"


WRAPUP = STATE / "wrapup"   # ALL or <run_id>: stop at the next clean point and hand off (see PREAMBLE)


def preamble(run: "WorkerRun") -> str:
    return PREAMBLE.format(root=ROOT, run_id=run.registry.stem)


def wrap_up_requested(run_id: str) -> bool:
    return (WRAPUP / "ALL").exists() or (WRAPUP / run_id).exists()


def wrap_up(target: str, reason: str | None) -> int:
    """Flag workers to wrap up at a clean point (nothing is killed): a run ID/PID/title, `all`, or `clear`."""
    WRAPUP.mkdir(parents=True, exist_ok=True)
    if target.lower() == "clear":
        flags = list(WRAPUP.glob("*"))
        for flag in flags:
            flag.unlink(missing_ok=True)
        print(f"Cleared {len(flags)} wrap-up flag(s).")
        return 0
    text = (reason or "wrap up requested by the principal") + "\n"
    if target.lower() == "all":
        _atomic_write(WRAPUP / "ALL", text)
        print(f"Asked every worker to wrap up ({len(list(WORKERS.glob('*.json')))} registered).")
        return 0
    matches = stop_matches(target)
    if len(matches) != 1:
        print(f"REFUSED: {target!r} matches {len(matches)} workers; use a run ID." if matches
              else f"No worker registration matches {target!r}.")
        for path, row in matches:
            print(f"  {path.stem} | PID {row['pid']} | {row['title']}")
        return 2
    path, row = matches[0]
    _atomic_write(WRAPUP / path.stem, text)
    print(f"Asked {path.stem} | PID {row['pid']} | {row['title']} to wrap up.")
    return 0


def stop_path(run_id: str) -> Path:
    return STATE / "tmp" / f"worker-{run_id}.stop"


def registration(path: Path) -> dict:
    row = json.loads(path.read_text(encoding="utf-8"))
    if type(row["pid"]) is not int or not 0 < row["pid"] < 2**32 or not isinstance(row["title"], str):
        raise ValueError("invalid worker registration")
    return row


def registration_thread(row: dict) -> str:
    return str(row.get("thread_id") or row.get("discord_thread_id") or row.get("tid") or "")


def stop_matches(target: str) -> list[tuple[Path, dict]]:
    if re.fullmatch(r"[0-9a-f]{32}", target):
        path = WORKERS / f"{target}.json"
        try:
            return [(path, registration(path))]
        except FileNotFoundError:
            pass
    matches = []
    for path in sorted(WORKERS.glob("*.json")):
        try:
            row = registration(path)
        except FileNotFoundError:
            continue
        if target in (str(row["pid"]), row["title"], registration_thread(row)):
            matches.append((path, row))
    return matches


def stop_process(path: Path, row: dict) -> str:
    """Request a cooperative stop or end only the verified detached worker tree."""
    pid = row["pid"]
    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError as e:
        if e.winerror == 87:  # PID no longer exists.
            return "already dead"
        raise
    try:
        def exited(wait_ms: int = 0) -> bool:
            return _winapi.WaitForSingleObject(handle, wait_ms) == _winapi.WAIT_OBJECT_0

        if exited():
            return "already dead"
        script = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                  f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction Stop).CommandLine")
        probe = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                               check=True, capture_output=True, encoding="utf-8", timeout=8,
                               creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
        if exited():
            return "already dead"
        if not probe:
            raise RuntimeError("could not verify the live worker's command line")
        expected = subprocess.list2cmdline([str(Path(__file__).resolve()), "--_run", path.stem])
        executable, separator, tail = probe.rpartition(" -B -X utf8 ")
        if (not separator or not executable or tail.casefold() != expected.casefold()):
            return "already dead (registered PID belongs to another process)"
        if not path.exists():
            return "already finishing"
        stop = stop_path(path.stem)
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.touch(exist_ok=True)
        if row.get("stop_protocol") == 1 and exited(20_000):
            return "stopped cooperatively"
        # Hold the Windows handle throughout so a reused PID cannot become the target.
        if not exited():
            rc = taskkill_tree(pid, timeout=10)
            if not exited(5_000) or rc:
                raise RuntimeError("could not confirm the worker tree stopped; registration retained")
            return "stopped by terminating the verified worker tree"
        return "already exited"
    finally:
        _winapi.CloseHandle(handle)


def close_stopped_post(tid: str, message: str) -> None:
    """Verify ownership and leave the forum post archived and locked, including on retry."""
    if not THREAD_ID.fullmatch(tid):
        raise ValueError("invalid #workflows thread ID")
    thread = discord.get_thread(tid)
    if str(thread["parent_id"]) != str(discord.settings()["channels"]["workflows"]):
        raise ValueError("the thread is not in #workflows")
    meta = thread["thread_metadata"]
    posted = any(m.get("content") == message for m in discord.recent(tid, limit=20))
    if posted and meta["archived"] and meta["locked"]:
        return
    name = "❌" + (thread["name"][1:] if thread["name"].startswith(("🛠", "✅", "❌"))
                   else " " + thread["name"])
    try:
        if not posted:
            if meta["archived"] or meta["locked"]:
                discord.edit_thread(tid, archived=False, locked=False)
            discord.post_to(tid, message, nonce=f"stop-{tid}")
    finally:
        discord.edit_thread(tid, name=fit_name(name), archived=True, locked=True)


def stop_worker(target: str, *, estimate: Decimal | None = None, message: str = STOP_LINE) -> int:
    try:
        matches = stop_matches(target)
        if len(matches) > 1:
            print(f"REFUSED: {target!r} matches multiple workers. Use a run ID:")
            for path, row in matches:
                print(f"  {path.stem} | PID {row['pid']} | {row['title']}")
            return 2
        if not matches:
            if THREAD_ID.fullmatch(target):
                close_stopped_post(target, message)
                print(f"Archived and locked orphan #workflows post {target}.")
                return 0
            print(f"No worker registration matches {target!r}.")
            return 2
        path, row = matches[0]
        state = stop_process(path, row)
        print(f"{path.stem} | PID {row['pid']} | {row['title']}: {state}.")
        try:
            row = registration(path)  # Capture any result or thread ID saved while stopping.
        except FileNotFoundError:
            stop_path(path.stem).unlink(missing_ok=True)
            print("Worker already removed its registration.")
            return 0
        settlement = claude_api.settle_stopped(path.stem, row.get("claude_cost"), estimate=estimate,
                                                observed=row.get("claude_estimate"))
        if settlement is not None:
            status, cost = settlement
            print(f"Claude API reservation settled at ${cost:.2f} ({status}).")
        if tid := registration_thread(row):
            close_stopped_post(tid, message)
            print(f"Archived and locked #workflows post {tid}.")
        else:
            print("No #workflows post recorded.")
        path.unlink(missing_ok=True)
        stop_path(path.stem).unlink(missing_ok=True)
        print("Removed worker registration.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"Stop incomplete: {e}", file=sys.stderr)
        return 1


def handoff_note(report: str) -> str | None:
    """The note a worker left after a `HANDOFF NOTE` line at the end of its final report, if any."""
    m = HANDOFF_NOTE.search(report or "")
    note = m.group(1).strip() if m else ""
    return note if len(note) >= 20 else None


def continue_after_handoff(a: argparse.Namespace, run_id: str, report: str) -> str:
    """If the finished worker handed off, save its note and start ONE continuation worker (same pool and
    model, title + " (cont.)", brief = original brief + note), at most MAX_CONTINUATIONS per original brief.
    The note is deleted as soon as the continuation has started. Returns a line for the report ("" = no
    handoff)."""
    note = handoff_note(report)
    if note is None:
        return ""
    folder = WORKERS / "handoffs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run_id}.md"
    _atomic_write(path, note + "\n")
    done = int(getattr(a, "cont", 0) or 0)
    if done >= MAX_CONTINUATIONS:
        return (f"[handoff] The worker handed off again but this brief already has {done} continuations; "
                f"no new worker was started. Note kept at autarch/state/workers/handoffs/{path.name}.")
    if (ROOT / "STOP").exists():
        return f"[handoff] STOP is set; no continuation started. Note kept at autarch/state/workers/handoffs/{path.name}."
    original = getattr(a, "original_brief", None) or a.brief
    base = getattr(a, "original_title", None) or a.title
    new_id = uuid.uuid4().hex
    row = dict(vars(a), cont=done + 1, original_brief=original, original_title=base,
               title=base + (" (cont.)" if done == 0 else f" (cont. {done + 1})"),
               brief=original + "\n\n## Handoff note from the previous worker\n"
               "An earlier worker on this brief stopped at a clean point and left the note below. Continue from "
               f"there and do not redo finished work. This is continuation {done + 1} of at most {MAX_CONTINUATIONS}.\n\n"
               + note)
    request = request_path(new_id)
    try:
        _atomic_write(request, json.dumps(row, ensure_ascii=False))
        spawn_detached([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--_run", new_id])
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        request.unlink(missing_ok=True)
        return f"[handoff] Could not start the continuation ({e}). Note kept at autarch/state/workers/handoffs/{path.name}."
    path.unlink(missing_ok=True)
    return f"[handoff] Continuation started as \"{row['title']}\" (run {new_id}); it has the original brief plus the note."


def run_detached(run_id: str) -> int:
    nowindow.install()  # this process has no console: any child started without CREATE_NO_WINDOW would open one
    request = request_path(run_id)
    a = argparse.Namespace(**json.loads(request.read_text(encoding="utf-8")))
    request.unlink()
    run = WorkerRun(run_id, a.title)
    out, err = io.StringIO(), io.StringIO()
    rc = 1
    handoff_line = guard_line = ""
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            WORKERS.mkdir(parents=True, exist_ok=True)
            run.register()
            run.check_stop()
            if (ROOT / "STOP").exists():
                raise SystemExit("REFUSED: STOP is set.")
            refusal = run.guard(a, a.brief)
            if refusal:
                print(f"REFUSED (memory guard): {refusal}")
                rc = 4
            else:
                rc = perform(a, a.brief, run)
            guard_line = run.end_guard()   # before any continuation starts, so it can take the heavy lock
            if rc == 0 and wrap_up_requested(run_id):
                handoff_line = "[handoff] Wrapped up on request; continuation not started."
            elif rc == 0 and not run.stop_requested():
                try:
                    handoff_line = continue_after_handoff(a, run_id, out.getvalue().partition("\n[usage] ")[0])
                except Exception as e:  # a failed handoff must never lose the finished report
                    handoff_line = f"[handoff] could not process the handoff note: {type(e).__name__}: {e}"
        except SystemExit as e:
            if isinstance(e.code, int):
                rc = e.code
            else:
                print(e.code, file=sys.stderr)
        except Exception as e:
            print(f"[worker] {type(e).__name__}: {e}", file=sys.stderr)
        finally:
            try:
                try:
                    guard_line = run.end_guard() or guard_line   # also after a crash or a stop
                except Exception as e:
                    print(f"[worker] memory guard cleanup failed: {e}", file=sys.stderr)
                if run.stop_requested():
                    rc = 130
                    print(STOP_LINE)
                RESULTS.mkdir(parents=True, exist_ok=True)
                output, stderr = out.getvalue(), err.getvalue()
                for line in (handoff_line, guard_line):
                    if line:
                        head, sep, tail = output.partition("\n[usage] ")
                        output = head.rstrip("\n") + "\n\n" + line + "\n" + (sep + tail if sep else "")
                _atomic_write(RESULTS / f"{run_id}.json", json.dumps({
                    "title": a.title, "finished": time.time(), "ok": rc == 0, "code": rc,
                    "memory_cap_hit": bool((run.guard_result or {}).get("cap_hit")),
                    "report": output.rpartition("\n[usage] ")[0].rstrip()
                    if "\n[usage] " in output else (output or stderr).rstrip(),
                    "stdout": output, "stderr": stderr,
                }, ensure_ascii=False))
            finally:
                run.cleanup()
    return rc


def launch_and_wait(a: argparse.Namespace, brief: str) -> int:
    run_id = uuid.uuid4().hex
    request = request_path(run_id)
    result = RESULTS / f"{run_id}.json"
    try:
        _atomic_write(request, json.dumps(dict(vars(a), brief=brief), ensure_ascii=False))
        pid = spawn_detached([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()),
                              "--_run", run_id])
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        print(f"[worker] could not start detached worker: {e}", file=sys.stderr)
        request.unlink(missing_ok=True)
        return 1
    try:
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except OSError as e:
        if e.winerror != 87:
            raise
        # A very short run can finish before WMI returns its pid.
    else:
        try:
            _winapi.WaitForSingleObject(handle, _winapi.INFINITE)
        finally:
            _winapi.CloseHandle(handle)
    request.unlink(missing_ok=True)
    try:
        row = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("[worker] detached worker ended without a saved report", file=sys.stderr)
        return 1
    print(row["stdout"], end="")
    print(row["stderr"], end="", file=sys.stderr)
    return row["code"]


def show_results(limit: int) -> None:
    rows = []
    for path in RESULTS.glob("*.json"):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            rows.append((float(row["finished"]), row["title"], row["ok"], row["report"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not rows:
        print("No finished worker reports.")
    for finished, title, ok, report in sorted(rows, reverse=True)[:limit]:
        print(f"{fmt_local(finished, date=True)} | {'ok' if ok else 'failed'} | {title}\n{report or '(no final message)'}\n")


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--_run" and re.fullmatch(r"[0-9a-f]{32}", sys.argv[2]):
        return run_detached(sys.argv[2])
    ap = argparse.ArgumentParser()
    ap.add_argument("--title")
    ap.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--model")
    ap.add_argument("--file")
    ap.add_argument("--usage", action="store_true")
    ap.add_argument("--stop", metavar="TARGET", help="stop or clean up one worker by run ID, PID or exact title")
    ap.add_argument("--wrap-up", metavar="TARGET", help="ask a worker (run ID, PID, title) or `all` to stop at its "
                                                        "next clean point and hand off; `clear` removes the flags")
    ap.add_argument("--reason", help="why, for --wrap-up")
    ap.add_argument("--results", nargs="?", const=10, type=int, metavar="N", help="show recent finished workers")
    pool = ap.add_mutually_exclusive_group()
    pool.add_argument("--free", action="store_true", help="run on a free OpenRouter model")
    ap.add_argument("--free-models", action="store_true")
    pool.add_argument("--zen", action="store_true", help="run on a free OpenCode Zen model (allow-listed in config.json)")
    ap.add_argument("--zen-models", action="store_true")
    pool.add_argument("--go", action="store_true", help="OpenCode Go: refused (can fall back to paid balance)")
    pool.add_argument("--gemini", action="store_true", help="run on Kevin's Gemini plan (Antigravity CLI)")
    pool.add_argument("--claude-api", action="store_true", help="run on Kevin's free monthly Claude Console credits")
    ap.add_argument("--heavy", action="store_true", help="heavy media job (render, TTS, ffmpeg, Blender): one at a "
                                                         "time, memory cap up to guard.worker_job_memory_mb")
    ap.add_argument("--cap-mb", type=int, help="memory cap for this worker's whole process tree, in MB")
    ap.add_argument("brief", nargs="*")
    a = ap.parse_args()
    if a.stop is not None:
        return stop_worker(a.stop)
    if a.wrap_up is not None:
        return wrap_up(a.wrap_up, a.reason)
    if a.cap_mb is not None and a.cap_mb < 512:
        ap.error("--cap-mb must be at least 512 (an agent needs room to run)")
    if a.effort == "max" and not a.claude_api:
        ap.error("--effort max is only supported by --claude-api")
    if a.results is not None:
        if a.results < 1:
            ap.error("--results N requires a positive N")
        show_results(a.results)
        return 0
    if a.usage:
        codex_live_usage()
        if AGY.exists():
            gemini_usage()
        print(usage_text())
        return 0
    if a.free_models:
        for m in free_models():
            print(f"{m['id']}  context {m.get('context_length')}")
        return 0
    if a.zen_models:
        try:
            free = zen_free_models()
        except Exception as e:
            print(f"could not read the Zen model list ({e})")
            return 1
        allowed = set(zen_allowed())
        have_oc = opencode_binary() is not None
        for m in free:
            route, _ = zen_route(m)
            api = next(iter(m.get("api") or {}), "?")
            if route == "opencode" and not have_oc:
                verdict = "not runnable (needs the opencode CLI: npm i -g opencode-ai)"
            elif route is None:
                verdict = "not runnable (no Responses or chat-completions API)"
            elif m["id"] not in allowed:
                verdict = "not runnable (not on the config.json allow-list)"
            else:
                verdict = f"ALLOWED for --zen (via {route})"
            print(f"{m['id']}  context {(m.get('limit') or {}).get('context')}  api {api}  {verdict}")
        print("allow-list (config.json zen.free_models): " + ", ".join(sorted(allowed)))
        return 0
    brief = Path(a.file).read_text(encoding="utf-8") if a.file else " ".join(a.brief)
    if not a.title or not brief.strip():
        print(__doc__)
        return 2

    if a.go:
        print("REFUSED: --go (OpenCode Go) is not implemented. Go is a $10/month plan, but its \"Extra Usage\" setting "
              "falls back to the pay-as-you-go balance after the limits, and a run cannot verify that it is off. "
              "Use --zen, Codex or --free.")
        return 4
    if a.claude_api and not claude_api.KEY_FILE.is_file():
        print("REFUSED: Claude API key missing. Save the free-credit Console key in secrets/anthropic_api_key.txt.")
        return 4
    return launch_and_wait(a, brief)


def perform(a, brief: str, run: WorkerRun) -> int:
    if getattr(a, "claude_api", False):
        return run_claude_api(a, brief, run)
    if a.zen:
        return run_zen(a, brief, run)
    if a.free:
        return run_free(a, brief, run)
    if a.gemini:
        return run_gemini(a, brief, run)
    cx = codex_live_usage() or read_usage().get("codex")
    if reading_age_minutes(cx) > 30:  # unknown or stale capacity is not available capacity
        print("REFUSED: no fresh Codex allowance reading (the app-server check failed and the last reading is "
              f"{'missing' if not cx else 'from ' + usage_time(cx.get('at'))}). Try again in a few minutes.")
        return 4
    stop_at = codex_stop_at_used()
    if float(cx.get("used_percent") or 0) >= stop_at:
        print(f"REFUSED: Codex allowance is {cx['used_percent']}% used, at or past the {stop_at:g}% stop point "
              f"(config codex.stop_at_used_percent; resets {reset_time(cx)}). "
              "Park this work, or use a Claude subagent only if it is necessary heavier thinking.")
        return 4

    dmodel, deffort = codex_defaults()
    model, effort = a.model or dmodel, a.effort or deffort
    cmd = [str(codex_binary()), "exec", "--json", "--color", "never", "--skip-git-repo-check", "--cd", str(ROOT)]
    if a.model:
        cmd += ["--model", a.model]
    if a.effort:
        cmd += ["-c", f'model_reasoning_effort="{a.effort}"']
    ok, final, err, thread_id = run_codex(cmd, brief, a.title, f"Codex {model}", effort, run)
    print(final or "(no final message)")
    if not ok:
        print("\n[worker failed] " + err[-800:])
    if thread_id:
        rl = codex_rate_limits(thread_id)
        prim = (rl or {}).get("primary") or {}
        if prim:
            win = prim.get("window_minutes")
            write_usage("codex", {
                "used_percent": prim.get("used_percent"),
                "window": f"{round(win / 1440)}-day" if win and win >= 1440 else f"{win}-minute",
                "resets": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(prim["resets_at"])) if prim.get("resets_at") else None,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **_codex_weekly(rl, "window_minutes", "used_percent", "resets_at"),
            })
    print("\n[usage] " + usage_text().replace("\n", " | "))
    return 0 if ok else 1


def run_codex(cmd: list[str], brief: str, task: str, label: str, effort: str, run: WorkerRun,
              *, pool: str = "codex", env: dict | None = None) -> tuple[bool, str, str, str | None]:
    """Run one `codex exec` with the worker preamble, streaming to its own #workflows post.
    Returns (ok, final report, error tail, Codex thread id). On a free pool (not "codex") an error event or
    stderr line showing HTTP 429 / "Too Many Requests" (Codex reconnects 5 times, then stalls) stops the run
    at once: the child tree is killed, the post is archived with that reason, and err carries the 429 text."""
    tid, title = open_post(task, label, effort, brief, run)
    post = Thread(tid)
    out_file = WORKERS / f"{os.getpid()}.last.txt"
    cmd = cmd + ["-o", str(out_file), "-"]
    started = time.time()
    proc = run.spawn(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     text=True, encoding="utf-8", errors="replace", env=env,
                     creationflags=subprocess.CREATE_NO_WINDOW)
    _record_worker_start(pool, started)
    proc.stdin.write(preamble(run) + brief)
    proc.stdin.close()
    err_tail: list[str] = []
    thread_id, failed, last_text, errors = None, False, "", []
    limited: list[str] = []

    def hit_limit(msg: str) -> None:
        if pool != "codex" and not limited and RATE_RE.search(msg):
            limited.append(msg.strip()[:200])
            errors.append(f"rate limited (HTTP 429): {msg.strip()[:200]}")
            kill_tree(proc)

    def read_stderr() -> None:
        for l in proc.stderr:
            err_tail.append(l)
            hit_limit(l)

    threading.Thread(target=read_stderr, daemon=True).start()
    for line in proc.stdout:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            thread_id = ev.get("thread_id")
        elif t == "turn.failed" or t == "error":
            failed = True
            msg = str(ev.get("message") or ev.get("error") or "Codex reported an error")
            errors.append(msg)
            post.add(f"⚠️ {msg}")
            hit_limit(msg)
            if limited:
                break
        elif t in ("item.started", "item.completed"):
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and t == "item.completed":
                last_text = str(item.get("text") or "")
                post.add(last_text)
            elif t == "item.started" or item.get("type") in ("file_change", "web_search"):
                n = note(item)
                if n:
                    post.add(n)
    rc = proc.wait()
    if limited:
        failed = True
        post.add("⛔ Stopped: the free pool answered HTTP 429 (Too Many Requests), so the run was cancelled "
                 "and the pool is parked until its limit resets.")
    post.flush()
    try:
        final = out_file.read_text(encoding="utf-8").strip() or last_text
        out_file.unlink(missing_ok=True)
    except OSError:
        final = last_text
    ok = rc == 0 and not failed
    detail = " (rate limited, HTTP 429)" if limited else ""
    close_post(tid, title, ok, started, run, detail=detail)
    err = f"rc={rc} " + " | ".join(errors[-3:]) + " " + "".join(err_tail[-5:])
    return ok, final, err, thread_id


def fit_name(name: str, limit: int = 100) -> str:
    """Fit a Discord thread name into `limit` characters: shorten the title part (before the first ' \u00b7 ') with an
    ellipsis and keep the ' \u00b7 label \u00b7 effort' suffix; hard-cut only if the suffix alone is too long."""
    if len(name) <= limit:
        return name
    head, sep, rest = name.partition(" \u00b7 ")
    tail = sep + rest
    room = limit - len(tail) - 1
    if sep and room >= 8:
        return head[:room].rstrip() + "\u2026" + tail
    return name[:limit - 1].rstrip() + "\u2026"


def open_post(task: str, label: str, effort: str, brief: str, run: WorkerRun):
    run.check_stop()
    title = f"\U0001f6e0 {task.strip()[:60]} · {label} · {effort}"
    shown = brief.strip() if len(brief) <= 3300 else brief.strip()[:3300] + " …"
    opening = (f"**Worker** · **{label}** · effort **{effort}**\n"
               f"-# started {fmt_local(time.time())}\n**Brief**\n{shown}")
    run.record["post_started"] = time.time()
    run.register()
    try:
        discord.new_thread("workflows", fit_name(title), opening, on_create=run.bind_thread)
    except Exception as e:
        print(f"[worker] could not open a #workflows post: {e}", file=sys.stderr)
    return run.record.get("thread_id"), title


def close_post(tid, title: str, ok: bool, started: float, run: WorkerRun, *, detail: str = "") -> None:
    if not tid or run.stop_requested():
        return
    mins = max(1, round((time.time() - started) / 60))
    try:
        mark = "✅" if ok else "❌"
        discord.post_to(tid, f"{mark} **{'Finished' if ok else 'Failed'}** after {mins} min{detail}")
        discord.edit_thread(tid, name=fit_name(mark + title[1:]), archived=True, locked=True)
    except Exception as e:
        print(f"[worker] discord update failed: {e}", file=sys.stderr)


def claude_lines(ev) -> list[str]:
    """Post lines for one Claude stream-json event, as the principal's feed renders them: assistant text,
    and one `-# tool` line per tool call. Results and bookkeeping events add nothing."""
    out: list[str] = []
    if not isinstance(ev, dict) or ev.get("type") != "assistant":
        return out
    content = (ev.get("message") or {}).get("content")
    for c in content if isinstance(content, list) else []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "text" and str(c.get("text") or "").strip():
            out.append(feed.NEXT_LINE.sub("", c["text"]).strip())
        elif c.get("type") == "tool_use":
            inp = c.get("input") if isinstance(c.get("input"), dict) else {}
            n = feed.tool_note(str(c.get("name") or ""), inp)
            if n:
                out.append(f"-# \U0001f527 {n}")
    return out


WRAPPER_LOG = "claude-api-wrapper.log"


def log_wrapper_failure(run_id: str, where: str, redact) -> str:
    """Full traceback of the current exception: appended to autarch/state/workers/claude-api-wrapper.log and
    returned for the run record. Tracebacks hold code lines, not values; redact() covers the key anyway."""
    text = redact(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] run {run_id} {where}\n"
                  + traceback.format_exc())
    try:
        WORKERS.mkdir(parents=True, exist_ok=True)
        with (WORKERS / WRAPPER_LOG).open("a", encoding="utf-8", errors="replace") as f:
            f.write(text + "\n")
    except OSError:
        pass
    return text


def run_claude_api(a, brief: str, run: WorkerRun) -> int:
    """Run a fresh Claude Code turn, with no subscription or paid-overflow route."""
    cfg = _config().get("claude_api") or {}
    try:
        key = claude_api.read_key()
        if cfg.get("free_only_confirmed") is not True:
            raise claude_api.Refused("Claude API free-only billing is unconfirmed. The key must belong to the "
                                    "linked Console organization with no payment method, purchased credits, "
                                    "auto-reload or invoicing. See claude_api.free_only_confirmed in config.json.")
        alias = a.model or cfg.get("default", "sonnet")
        if alias not in {"sonnet", "haiku", "opus"} or alias not in cfg["models"]:
            raise claude_api.Refused("Claude API model must be sonnet, haiku or opus and enabled in config.json.")
        model = cfg["models"][alias]
        if model != f"claude-{alias}-5-5":
            raise claude_api.Refused("Claude API model ID is not an approved 5.5 model.")
        executable = shutil.which("claude.exe")
        if not executable:
            raise claude_api.Refused("Claude Code native CLI (claude.exe) is not on PATH.")
        run_id = run.registry.stem
        run.check_stop()
        cap, held = claude_api.reserve(cfg, run_id, model)
    except claude_api.Refused as e:
        print(f"REFUSED: {e}")
        return 4
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        print("REFUSED: Claude API meter or configuration is unavailable or invalid.")
        return 4

    def redact(s: str) -> str:
        return s.replace(key, "[REDACTED]")

    started = time.time()
    status, spent, usage = "cancelled", Decimal(0), None
    tid, title, ok = None, "", False
    final, streamed = "", ""
    failure = "Claude Code did not start."
    proc = None
    result, metering, exhausted, multiple = {}, None, False, False
    tally = claude_api.UsageTally()
    prices = cfg.get("prices_per_mtok") or {}
    reconciled = False
    killed_by_wrapper = False
    wrapper_note = ""
    remind_at = int(cfg.get("handoff_reminder_tokens") or 0)
    reminded = False         # the one context reminder was sent into the session
    result_texts: list[str] = []
    stdin_lock = threading.Lock()

    def stop_agent() -> str:
        """Kill the agent's whole process tree if it is still alive; say which it was."""
        if proc is None:
            return "no agent had started"
        try:
            if proc.poll() is None:
                kill_tree(proc)
                proc.wait()
                return "stopped by the wrapper"
        except Exception:
            log_wrapper_failure(run_id, "while stopping the agent", redact)
            try:
                kill_tree(proc)
            except Exception:
                pass
            return "stop attempted (could not confirm)"
        return "had already finished"

    def reconcile() -> None:
        """Turn what the stream showed (a result event, else streamed token counts) into the settlement and report."""
        nonlocal status, spent, usage, failure, ok, final, reconciled
        reconciled = True
        if metering is not None:
            spent, usage = Decimal(metering["usd"]), metering["usage"]
            status = "measured" if spent <= held else "uncertain"
        elif not result:
            snap = tally.snapshot(model, prices)
            if snap is not None:  # no result event: price the tokens that were streamed, and say so
                spent, usage = min(Decimal(snap["usd"]), held), snap["usage"]
                status = "estimated"
        if exhausted:
            status = "exhausted"
            failure = "Claude API credits or provider spend limit exhausted. Pool parked until next cycle."
        elif status == "estimated":
            failure = "Claude Code ended without a final result. Usage is an estimate from streamed token counts."
        elif status != "measured":
            failure = "Claude API usage could not be reconciled. Pool parked until next cycle."
        elif (proc.returncode and not killed_by_wrapper) or result.get("is_error") or result.get("subtype") != "success":
            failure = ("Claude Code reached its per-run budget." if result.get("subtype") == "error_max_budget_usd"
                       else "Claude Code reported a failed run.")
        else:
            ok = True
            final = redact(str(result.get("result") or "")).strip()
            if reminded and len(result_texts) > 1:  # the reminder started its own turn: keep every report
                final = "\n\n".join(redact(t).strip() for t in result_texts if t.strip())

    try:
        tid, title = open_post(redact(a.title), f"Claude API {feed.model_name(model)}", a.effort or "default", redact(brief), run)
        with tempfile.TemporaryDirectory(prefix="claude-api-", dir=STATE / "tmp", ignore_cleanup_errors=True) as temp:
            prompt = (preamble(run) + redact(brief) + "\n\n"
                      "Never access secrets/anthropic_api_key.txt, inspect Claude's process environment, "
                      "or start another model or API client. Do not pass credentials in tool arguments or outputs.")
            args = claude_api.child_command(executable, model, a.effort, cap)
            try:
                proc = run.spawn(args, cwd=ROOT, env=claude_api.child_env(key, Path(temp)),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
                status, spent = "uncertain", held
                _record_worker_start("claude_api", started)
                data = json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n"
                live = Thread(tid)
                timer = threading.Timer(120 * 60, kill_tree, args=(proc,))
                timer.daemon = True
                timer.start()

                def write_stdin(text: str, close: bool = False) -> bool:
                    with stdin_lock:
                        try:
                            if text:
                                proc.stdin.write(text)
                                proc.stdin.flush()
                            if close:
                                proc.stdin.close()
                            return True
                        except (OSError, ValueError):
                            return False

                def feed_stdin() -> None:
                    # With a reminder threshold, stdin stays open until the first result so the wrapper can
                    # push one message into the running session, like the runner does for owner messages.
                    write_stdin(data, close=not remind_at)

                def maybe_remind(ev: dict) -> None:
                    nonlocal reminded
                    if reminded or not remind_at or ev.get("type") != "assistant" or ev.get("parent_tool_use_id"):
                        return
                    use = (ev.get("message") or {}).get("usage") or {}
                    ctx = sum(n for n in (use.get(k) for k in ("input_tokens", "cache_read_input_tokens",
                                                               "cache_creation_input_tokens")) if type(n) is int)
                    if ctx >= remind_at:
                        reminded = True
                        text = CLAUDE_REMINDER.format(k=ctx // 1000)
                        write_stdin(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
                        live.add(f"-# context reminder sent at about {ctx // 1000}k tokens")

                writer = threading.Thread(target=feed_stdin, daemon=True)
                writer.start()
                saved_at, saved = 0.0, None

                def save_estimate(force: bool = False) -> None:
                    nonlocal saved_at, saved
                    if result:
                        return  # the result's own totals replace the running estimate
                    snap = tally.snapshot(model, prices)
                    if snap is None or snap == saved or (not force and time.time() - saved_at < 3):
                        return
                    try:
                        run.save_claude_estimate(snap)
                        saved, saved_at = snap, time.time()
                    except OSError:
                        pass

                def handle(line: str) -> None:
                    nonlocal result, metering, exhausted, multiple, streamed
                    try:
                        ev = json.loads(line)
                    except (ValueError, RecursionError):
                        exhausted |= bool(claude_api.CREDIT_ERROR.search(line))
                        return
                    if not isinstance(ev, dict):
                        return
                    if tally.add(ev):
                        save_estimate()
                    maybe_remind(ev)
                    if ev.get("type") == "result":
                        multiple |= bool(result) and not reminded
                        result_texts.append(str(ev.get("result") or ""))
                        if remind_at:
                            write_stdin("", close=True)  # the session ends after any turn already queued
                        result = ev
                        metering = None
                        if not multiple:
                            try:
                                cost, counts = claude_api.result_cost(result, model, cfg["prices_per_mtok"])
                                metering = {"usd": str(cost), "usage": counts}
                                if reminded:  # more than one turn: never debit less than the streamed total
                                    snap = tally.snapshot(model, prices)
                                    if snap is not None and Decimal(snap["usd"]) > cost:
                                        metering = {"usd": snap["usd"], "usage": snap["usage"]}
                            except claude_api.METER_ERRORS:
                                pass  # A stopped run without reliable totals keeps the hold as its debit.
                        try:
                            run.save_claude_cost(metering)  # Persist only the debit and token counts, never raw output.
                        except OSError:
                            print("[worker] could not checkpoint Claude API cost", file=sys.stderr)
                        if ev.get("is_error") or ev.get("subtype") != "success":
                            exhausted |= bool(claude_api.CREDIT_ERROR.search(json.dumps(
                                [ev.get("errors"), ev.get("error"), ev.get("result")])))
                    elif ev.get("type") == "error" or ev.get("error"):
                        exhausted |= bool(claude_api.CREDIT_ERROR.search(line))
                    for text in claude_lines(ev):
                        live.add(redact(text))
                        if not text.startswith("-# "):
                            streamed = redact(text).strip()

                bad_events = 0
                try:
                    for line in proc.stdout:
                        try:
                            handle(line)
                        except Exception:  # one odd event must never end the supervision loop
                            bad_events += 1
                            if bad_events <= 3:
                                print(log_wrapper_failure(run_id, "while parsing one stream event "
                                                          f"(line of {len(line)} chars; skipped)", redact),
                                      file=sys.stderr)
                except Exception:
                    # The reader itself failed. The agent may still be running: stop it before anything else.
                    print(log_wrapper_failure(run_id, "while reading the agent's output", redact), file=sys.stderr)
                    wrapper_note = stop_agent()
                    killed_by_wrapper = wrapper_note == "stopped by the wrapper"
                    wrapper_note = f"Wrapper error while reading the agent's output; the agent was {wrapper_note}."
                finally:
                    timer.cancel()
                proc.wait()
                writer.join(5)
                save_estimate(force=True)
                run.check_stop()
                live.flush()
                reconcile()
                if wrapper_note and not ok:
                    failure = f"{wrapper_note} {failure} Traceback: autarch/state/workers/{WRAPPER_LOG}"
            finally:
                if proc is not None and proc.poll() is None:
                    kill_tree(proc)
                    proc.wait()
    except Exception:  # not SystemExit: a stop request still ends quietly
        print(log_wrapper_failure(run_id, "in the Claude API wrapper", redact), file=sys.stderr)
        state_note = stop_agent()
        killed_by_wrapper = killed_by_wrapper or state_note == "stopped by the wrapper"
        if result and not reconciled:
            try:
                reconcile()  # a result already arrived: report it, not "[worker failed]"
            except Exception:
                log_wrapper_failure(run_id, "while reporting the result", redact)
        if not ok:
            failure = (f"Claude Code worker could not complete its local run (wrapper error; the agent was "
                       f"{state_note}). Traceback: autarch/state/workers/{WRAPPER_LOG}")
            snap = None if status in ("estimated", "measured", "exhausted") else tally.snapshot(model, prices)
            if snap is not None:
                status, spent, usage = "estimated", min(Decimal(snap["usd"]), held), snap["usage"]
    finally:
        # Settle before posting or reporting, so a Discord failure cannot lose the debit.
        if not run.stop_requested():  # The stop command settles after the wrapper and its agent exit.
            try:
                claude_api.finish(run_id, model, status, spent, usage)
            except (OSError, ValueError):
                ok = False
                failure = "Claude API ledger could not be written. Its reservation remains held."
            post = Thread(tid)
            if not (ok and final and final == streamed):  # the last message was already shown live
                post.add((final or "(no final message)") if ok else failure)
            post.flush()
            close_post(tid, title, ok, started, run)
    print((final or "(no final message)") if ok else f"[worker failed] {failure}")
    print("\n[usage] " + usage_text().replace("\n", " | "))
    return 0 if ok else 1


def run_gemini(a, brief: str, run: WorkerRun) -> int:
    """Run the brief on Kevin's Gemini plan through Google's Antigravity agent, headless."""
    if not AGY.exists():
        print("REFUSED: the Antigravity CLI is not installed (expected at %LOCALAPPDATA%\\agy\\bin\\agy.exe).")
        return 4
    g = gemini_usage()
    if not g:
        print("REFUSED: no Gemini allowance reading (`agy usage` failed; it may need Kevin to sign in again "
              "by running `agy` once). Use Codex or a free worker.")
        return 4
    if g["left_percent"] <= GEMINI_STOP_AT_LEFT:
        print(f"REFUSED: Gemini has {g['left_percent']}% of its weekly allowance left (resets {g['resets']}).")
        return 4
    model = a.model or GEMINI_DEFAULT
    cmd = [str(AGY), "--input-format", "stream-json", "--output-format", "stream-json",
           "--dangerously-skip-permissions", "--model", model,
           "--settings", json.dumps({"useG1Credits": False})]  # never spend paid AI credits
    if a.effort:
        cmd += ["--effort", a.effort]
    tid, title = open_post(a.title, f"Gemini {model}", a.effort or "default", brief, run)
    post = Thread(tid)
    started = time.time()
    proc = run.spawn(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    _record_worker_start("gemini", started)
    prompt = preamble(run) + brief + GEMINI_NOTE
    proc.stdin.write(json.dumps({"event": "user", "message": {"content": prompt}}) + "\n")
    proc.stdin.close()
    err_tail: list[str] = []
    threading.Thread(target=lambda: [err_tail.append(l) for l in proc.stderr], daemon=True).start()
    texts: dict[int, str] = {}
    result: dict = {}
    for line in proc.stdout:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "result":
            result = ev.get("result") or {}
            continue
        st = ev.get("step_update") or {}
        if st.get("step_type") == "agent_response":
            i = st.get("step_index", -1)
            texts[i] = texts.get(i, "") + str(st.get("text_delta") or "")
            if st.get("state") == "DONE" and texts.get(i, "").strip():
                post.add(texts[i].strip())
        elif st.get("step_type") == "tool" and st.get("state") == "ACTIVE":
            info = st.get("tool_info") or {}
            params = info.get("parameters") or {}
            what = params.get("CommandLine") or params.get("TargetFile") or params.get("AbsolutePath") or ""
            post.add(f"-# \u2699 {info.get('name') or st.get('tool_name')}: {str(what)[:150]}")
    rc = proc.wait()
    post.flush()
    ok = rc == 0 and result.get("status") == "SUCCESS"
    close_post(tid, title, ok, started, run)
    run.check_stop()
    print(str(result.get("response") or "").strip() or "(no final message)")
    if not ok:
        print(f"\n[worker failed rc={rc} status={result.get('status')}] {result.get('error') or ''} "
              + "".join(err_tail[-5:])[-800:])
    gemini_usage()
    print("\n[usage] " + usage_text().replace("\n", " | "))
    return 0 if ok else 1


def opencode_binary() -> Path | None:
    """The native opencode.exe that the npm package `opencode-ai` installs next to its .cmd shim."""
    for name in ("opencode.cmd", "opencode"):
        found = shutil.which(name)
        if found:
            exe = Path(found).parent / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
            if exe.exists():
                return exe
    return None


def opencode_env(model: str, base: str, key: str) -> dict:
    """Environment that confines one opencode process to a single Zen model.

    * enabled_providers ["opencode"] and provider.opencode.whitelist [model]: no other provider and no other
      model of Zen's catalogue is loadable, so there is nothing to fall back to (the paid ones included);
      model and small_model (titles) are pinned to the same id.
    * baseURL is pinned to the live-list Zen url; the key is passed only as an env var the config refers to.
    * XDG_* point at a private folder, so opencode never sees Kevin's auth.json (anthropic / opencode-go keys)
      or his global opencode config.
    * permission allow + --auto give the headless run the same file and shell rights the Codex route has."""
    OPENCODE_HOME.mkdir(parents=True, exist_ok=True)
    cfg = {"$schema": "https://opencode.ai/config.json", "enabled_providers": ["opencode"],
           "model": f"opencode/{model}", "small_model": f"opencode/{model}", "autoupdate": False, "share": "disabled",
           "permission": {"*": "allow"},
           "provider": {"opencode": {"whitelist": [model],
                                     "options": {"apiKey": "{env:" + ZEN_ENV + "}", "baseURL": base}}}}
    env = dict(os.environ)
    for k in list(env):   # never hand it other provider keys or a competing config
        if k.upper().startswith(("OPENCODE_", "ANTHROPIC_", "OPENAI_", "OPENROUTER_")):
            env.pop(k)
    env.update({ZEN_ENV: key, "OPENCODE_CONFIG_CONTENT": json.dumps(cfg), "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "XDG_DATA_HOME": str(OPENCODE_HOME / "data"), "XDG_CONFIG_HOME": str(OPENCODE_HOME / "config"),
                "XDG_CACHE_HOME": str(OPENCODE_HOME / "cache"), "XDG_STATE_HOME": str(OPENCODE_HOME / "state")})
    return env


def opencode_note(part: dict) -> str | None:
    tool = str(part.get("tool") or "tool")
    inp = (part.get("state") or {}).get("input") or {}
    what = str(inp.get("command") or inp.get("filePath") or inp.get("path") or inp.get("pattern")
               or inp.get("url") or "").strip().splitlines()
    return f"-# \U0001f527 {tool}: {what[0][:110]}" if what else f"-# \U0001f527 {tool}"


TRANSIENT_NET_RE = re.compile(r"EPROTO|ECONNRESET|ETIMEDOUT|ECONNREFUSED|EAI_AGAIN|socket hang up|"
                              r"TLS handshake|handshake failed|network connection was lost|connection reset", re.I)
AUTH_ERR_RE = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid.{0,12}(api.?)?key|api key|authentication", re.I)
OPENCODE_RETRIES = 3
OPENCODE_BACKOFF = (10, 30, 60)   # seconds before retry 1, 2, 3
CONTINUE_NOTE = ("Continue the task from where you stopped; check the files you already wrote. The connection dropped "
                 "mid-run, so do not start over. When done, reply with your final report.")


def is_transient_net_error(text: str) -> bool:
    """True for a dropped or failed connection that is worth retrying; never for a 429/limit or an auth error."""
    return bool(TRANSIENT_NET_RE.search(text)) and not RATE_RE.search(text) and not AUTH_ERR_RE.search(text)


def run_opencode(cmd: list[str], env: dict, brief: str, task: str, label: str, timeout_min: float,
                 run: WorkerRun) -> tuple[bool, str, str]:
    """Run one `opencode run --format json` with the worker preamble on stdin, streaming to its own #workflows
    post. Returns (ok, final report, error tail). A 429 stops the run at once; a wall-clock timeout kills it.
    A transient network error (EPROTO, ECONNRESET, ETIMEDOUT, TLS handshake) is retried up to OPENCODE_RETRIES
    times with a short backoff, continuing the same opencode session (`--session <id>`) so the agent keeps its
    context; with no session id known, the original brief plus a note is run fresh. The one wall-clock deadline
    covers all attempts."""
    tid, title = open_post(task, label, "default", brief, run)
    post = Thread(tid)
    started = time.time()
    deadline = started + timeout_min * 60
    texts: list[str] = []
    session = ""
    attempt, rc, err = 0, 1, ""
    state = {"limited": False, "timeout": False}
    while True:
        this_cmd, stdin_text = cmd, preamble(run) + brief
        if attempt:
            if session:
                this_cmd, stdin_text = cmd[:-1] + ["--session", session, CONTINUE_NOTE], ""
            else:
                stdin_text += "\n\n" + CONTINUE_NOTE.replace("do not start over", "check what is already done first")
        proc = run.spawn(this_cmd, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                         creationflags=subprocess.CREATE_NO_WINDOW)
        _record_worker_start("zen", time.time())
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except OSError:
            pass
        err_tail: list[str] = []
        errors: list[str] = []

        def stop_for_limit(msg: str, proc=proc, errors=errors) -> None:
            if not state["limited"] and RATE_RE.search(msg):
                state["limited"] = True
                errors.append(f"rate limited (HTTP 429): {msg.strip()[:200]}")
                kill_tree(proc)

        def read_stderr(proc=proc, err_tail=err_tail, stop_for_limit=stop_for_limit) -> None:
            for l in proc.stderr:
                err_tail.append(l)
                stop_for_limit(l)

        def watchdog(proc=proc, errors=errors) -> None:
            while proc.poll() is None:
                if time.time() > deadline:
                    state["timeout"] = True
                    errors.append(f"timed out after {timeout_min:g} minutes")
                    kill_tree(proc)
                    return
                time.sleep(5)

        threading.Thread(target=read_stderr, daemon=True).start()
        threading.Thread(target=watchdog, daemon=True).start()
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t, part = ev.get("type"), ev.get("part") or {}
            sid = ev.get("sessionID") or part.get("sessionID")
            if isinstance(sid, str) and sid.startswith("ses_"):
                session = sid
            if t == "text" and str(part.get("text") or "").strip():
                texts.append(str(part["text"]).strip())
                post.add(texts[-1])
            elif t == "tool_use":
                n = opencode_note(part)
                if n:
                    post.add(n)
            elif t == "error":
                msg = json.dumps(ev.get("error") if ev.get("error") is not None else ev)[:400]
                errors.append(msg)
                post.add(f"\u26a0\ufe0f {msg}")
                stop_for_limit(msg)
                if state["limited"]:
                    break
        rc = proc.wait()
        err = f"rc={rc} " + " | ".join(errors[-3:]) + " " + "".join(err_tail[-5:])
        if (rc == 0 or state["limited"] or state["timeout"] or attempt >= OPENCODE_RETRIES
                or run.stop_requested() or not is_transient_net_error(err)):
            break
        wait = OPENCODE_BACKOFF[min(attempt, len(OPENCODE_BACKOFF) - 1)]
        if time.time() + wait >= deadline:
            break
        attempt += 1
        how = f"continuing session {session}" if session else "no session id seen, rerunning the brief"
        note = f"\U0001f501 Network error, retry {attempt}/{OPENCODE_RETRIES} in {wait}s ({how})."
        print(f"[worker] {note}", flush=True)
        post.add(note)
        post.flush()
        time.sleep(wait)
    if state["limited"]:
        post.add("\u26d4 Stopped: the free pool answered HTTP 429 (Too Many Requests), so the run was cancelled "
                 "and the pool is parked until its limit resets.")
    post.flush()
    ok = rc == 0 and not state["limited"] and not state["timeout"] and bool(texts)
    close_post(tid, title, ok, started, run)
    return ok, (texts[-1] if texts else ""), err


def run_zen(a, brief: str, run: WorkerRun) -> int:
    """Run the brief on a free OpenCode Zen model: Responses-API models through the Codex agent, chat-completions
    models through the opencode CLI.

    Money guard: the model must be on the config.json allow-list AND priced $0 in/out on Zen's live list; the key
    must be accepted. Paid Zen models can never be reached: the Codex route is pinned to one model with a Zen-only
    provider, and the opencode route (see opencode_env) loads one whitelisted model from one provider."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    nowz = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    z = read_usage().get("zen") or {}
    model = a.model or (_config().get("zen") or {}).get("default") or ZEN_DEFAULT
    allowed = zen_allowed()
    if model not in allowed:
        print(f"REFUSED: {model} is not on the Zen allow-list (config.json zen.free_models: "
              f"{', '.join(allowed) or 'empty'}). Only $0 models Kevin approved may run; see --zen-models.")
        return 4
    key = zen_key()
    if not key:
        print(f"REFUSED: no OpenCode Zen key ({ZEN_ENV} is unset, {ZEN_KEY_FILE} is missing and {ZEN_AUTH} has no "
              "\"opencode\" entry).")
        return 4
    try:
        live = {m["id"]: m for m in zen_free_models()}
        zen_get("/v1/models", key)   # a 401 here means the key is expired or invalid
    except urllib.error.HTTPError as e:
        why = ("the key is expired or invalid; Kevin can create a new one at opencode.ai/console/account#api-keys "
               f"and save it in {ZEN_KEY_FILE}" if e.code in (401, 403) else f"HTTP {e.code}")
        print(f"REFUSED: OpenCode Zen rejected the request: {why}.")
        return 4
    except Exception as e:
        print(f"REFUSED: could not check OpenCode Zen's free models ({e}). Try again later.")
        return 4
    m = live.get(model)
    if not m:
        print(f"REFUSED: {model} is not priced $0 on Zen right now (free models: {', '.join(sorted(live))}). "
              "Its free period may have ended.")
        return 4
    route, base = zen_route(m)
    if not route:
        print(f"REFUSED: {model} {base}.")
        return 4
    # Zen limits direct API clients (the Codex route) and the opencode client separately: each parks on its own key.
    lim = "limited_until" if route == "codex" else "opencode_limited_until"
    if z.get(lim) and z[lim] > nowz:
        print(f"REFUSED: OpenCode Zen's free limit was hit ({route} route); it resets at {z[lim]}. "
              "Use Codex or wait.")
        return 4
    if route == "codex":
        wait = zen_preflight(model, base, key)   # one tiny request now beats five reconnects and a stalled worker
        if wait is not None:
            z = z if z.get("date") == today else {"date": today, "runs_today": 0, **{k: v for k, v in z.items() if k.endswith("limited_until")}}
            z[lim] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + wait))
            write_usage("zen", z)
            print(f"REFUSED: OpenCode Zen answers 429 (free limit reached) right now; retry after {z[lim]}. "
                  "Use Codex, the opencode route (a chat-completions model) or wait.")
            return 4
        cmd = [str(codex_binary()), "exec", "--json", "--color", "never", "--skip-git-repo-check", "--cd", str(ROOT),
               "-c", 'model_provider="zen"', "-c", f'model="{model}"',
               "-c", 'model_providers.zen.name="OpenCode Zen"',
               "-c", f'model_providers.zen.base_url="{base}"',
               "-c", f'model_providers.zen.env_key="{ZEN_ENV}"',
               "-c", 'model_providers.zen.wire_api="responses"']
        if a.effort:
            cmd += ["-c", f'model_reasoning_effort="{a.effort}"']
        ok, final, err, _ = run_codex(cmd, brief + FREE_NOTE, a.title, f"Zen {model}", a.effort or "default",
                                     run, pool="zen", env=dict(os.environ, **{ZEN_ENV: key}))
    else:
        exe = opencode_binary()
        if not exe:
            print("REFUSED: the opencode CLI is not installed (run `npm i -g opencode-ai`); chat-completions Zen "
                  "models need it.")
            return 4
        cmd = [str(exe), "run", "--auto", "--format", "json", "-m", f"opencode/{model}",
               "Carry out the task given in full on standard input, then reply with your final report."]
        timeout = float((_config().get("zen") or {}).get("timeout_minutes") or OPENCODE_TIMEOUT_MIN)
        ok, final, err = run_opencode(cmd, opencode_env(model, base, key), brief + FREE_NOTE, a.title,
                                      f"Zen {model} (opencode)", timeout, run)
    print(final or "(no final message)")
    z = read_usage().get("zen") or z   # other workers may have written since the preflight
    z = z if z.get("date") == today else {"date": today, "runs_today": 0, **{k: v for k, v in z.items() if k.endswith("limited_until")}}
    z["runs_today"] = z.get("runs_today", 0) + 1
    z["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if re.search(r"429|rate.?limit|too many requests|quota|free usage limit", err, re.I):
        wait = 3600.0
        if route == "codex":   # ask Zen how long (one more tiny request); otherwise an hour
            probe = zen_preflight(model, base, key)
            wait = probe if probe is not None else wait
        z[lim] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + wait))
        err += f" [Zen limit: parked until {z[lim]}]"
    write_usage("zen", z)
    if not ok:
        print("\n[worker failed] " + err[-800:])
    print("\n[usage] " + usage_text().replace("\n", " | "))
    return 0 if ok else 1


def run_free(a, brief: str, run: WorkerRun) -> int:
    """Run the brief on a free OpenRouter model through the Codex agent; never spends money."""
    if OR_BLOCK.exists():
        print("REFUSED: OpenRouter is blocked because spend rose: " + OR_BLOCK.read_text(encoding="utf-8")[:300])
        return 4
    today = time.strftime("%Y-%m-%d", time.gmtime())
    o = read_usage().get("openrouter") or {}
    if o.get("limited_until") and o["limited_until"] > time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()):
        print(f"REFUSED: OpenRouter's free daily limit was hit; it resets at {o['limited_until']}. Use Codex or wait.")
        return 4
    try:
        offered = {m["id"] for m in free_models()}
        before = or_spend()
    except Exception as e:
        print(f"REFUSED: could not check OpenRouter's free models and spend ({e}). Try again later.")
        return 4
    model = a.model or OR_DEFAULT
    if not model.endswith(":free") or model not in offered:
        print(f"REFUSED: {model} is not a free OpenRouter model right now. Free models: "
              + ", ".join(sorted(offered)))
        return 4
    cmd = [str(codex_binary()), "exec", "--json", "--color", "never", "--skip-git-repo-check", "--cd", str(ROOT),
           "-c", 'model_provider="openrouter"', "-c", f'model="{model}"',
           "-c", 'model_providers.openrouter.name="OpenRouter"',
           "-c", f'model_providers.openrouter.base_url="{OPENROUTER}"',
           "-c", 'model_providers.openrouter.env_key="OPENROUTER_API_KEY"',
           "-c", 'model_providers.openrouter.wire_api="responses"']
    if a.effort:
        cmd += ["-c", f'model_reasoning_effort="{a.effort}"']
    ok, final, err, _ = run_codex(cmd, brief + FREE_NOTE, a.title, f"Free {model}", a.effort or "default",
                                 run, pool="openrouter")
    print(final or "(no final message)")
    if not ok:
        print("\n[worker failed] " + err[-800:])
    try:
        after = or_spend()
    except Exception:
        after = None
    if after is not None and after > before:
        OR_BLOCK.write_text(f"spend rose from ${before} to ${after} during '{a.title}' on {model} at "
                            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}", encoding="utf-8")
        try:
            discord.post("chat", f"\u26a0\ufe0f OpenRouter spend rose from ${before} to ${after} during a free-model "
                                 "worker run, so Autarch has blocked all OpenRouter use. Nothing else changes.")
        except Exception:
            pass
    o = o if o.get("date") == today else {"date": today, "runs_today": 0}
    o["runs_today"] = o.get("runs_today", 0) + 1
    o["spend"] = after if after is not None else before
    o["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if re.search(r"429|rate.?limit|free-models-per-day", err, re.I):
        o["limited_until"] = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() + 86400))
    write_usage("openrouter", o)
    print("\n[usage] " + usage_text().replace("\n", " | "))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
