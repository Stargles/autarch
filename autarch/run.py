"""Autarch principal runner.

Keeps ONE long-lived Claude Code session (the principal) working for hours:

* one `claude -p` process in stream-json mode; every follow-up is a new user message on
  the same process and session, so the principal keeps its whole context;
* owner messages from Discord are pushed into the session as they arrive;
* when a turn ends the principal is told to continue, or sleeps if it asked to
  (final line `NEXT: sleep 90m`), waking early for any owner message;
* as live context passes each `handoff_reminders` threshold (400k, 500k) it sends one gentle
  reminder, mid-turn, that the principal may hand off at a clean checkpoint (`NEXT: handoff`
  starts a fresh successor); the CLI itself auto-compacts at `autocompact_tokens` (550k);
* a usage limit, crash or auth failure pauses and then RESUMES the same session;
* the STOP file (or `/stop` from the owner) checkpoints and shuts down;
* `autarch/state/restart.request` restarts the runner at the next clean turn boundary,
  resuming the same session unless it just handed off: how runner/instruction changes go live.

Run:  python autarch/run.py            (start.ps1 launches it detached)
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import claude_api  # noqa: E402
import discord  # noqa: E402
import feed  # noqa: E402
import kb_sleep  # noqa: E402
import scheduler  # noqa: E402
import process_guard as procs  # noqa: E402
import remind  # noqa: E402
import workflows  # noqa: E402
from clock import eastern_instants, eastern_local, fmt_local, localize_log  # noqa: E402
from state_io import atomic_write  # noqa: E402

# Every child process is started with a hidden console (never a visible one, and never none: see nowindow.py).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

STATE = HERE / "state"
LOGS = ROOT / "logs" / "principal"
STOP = ROOT / "STOP"
RUNTIME = STATE / "runtime.json"
LOCK = STATE / "run.lock"
RESTART = STATE / "restart.request"
LAST_GOOD = STATE / "last-good.json"   # runner code commit that booted and completed a turn
OPERATOR_NOTE = STATE / "operator-note.txt"
RESTART_FROM = "AUTARCH_RESTART_FROM"
# A fresh checkout has no config.json (it is git-ignored): run on config.example.json until one is made.
CONFIG_FILE = HERE / "config.json" if (HERE / "config.json").exists() else HERE / "config.example.json"
CFG = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
P = CFG["principal"]
API = CFG.get("claude_api") or {}


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime | None = None) -> str:
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _print_log(text: str, stream) -> None:
    if stream is None:
        return
    # A redirected Windows stream can be cp1252 even when the parent opened its file as UTF-8.
    # Escape only the characters this stream cannot represent, never the saved log or Discord text.
    if encoding := getattr(stream, "encoding", None):
        text = text.encode(encoding, errors="backslashreplace").decode(encoding)
    print(text, file=stream, flush=True)


def log(msg: str) -> None:
    STATE.mkdir(exist_ok=True)
    line = f"{iso()} {msg}"
    try:
        with (STATE / "run.log").open("a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(line + "\n")
    except OSError as e:
        _print_log(f"could not append to run.log: {e}", sys.stderr)
    _print_log(localize_log(line), sys.stdout)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False), STATE / "tmp")


def save_state(path: Path, data) -> None:
    try:
        write_json(path, data)
    except OSError as e:
        log(f"could not save {path.name}; carrying on: {e}")


def notify(role: str, text: str) -> None:
    try:
        discord.post(role, text)
    except Exception as e:  # Discord trouble must never stop the principal
        log(f"discord post failed: {e}")


def _browser_helper():
    folder = str(ROOT / "ops" / "browser")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import autarch_browser
    return autarch_browser


def process_browser_handoffs(deferrals: dict[str, str]) -> bool:
    """Open queued owner tabs from the runner. False backs off on unexpected failures."""
    if not (STATE / "browser-handoffs").is_dir():
        deferrals.clear()
        return True
    browser = _browser_helper()

    def requests() -> tuple[set[str], list[tuple[Path, dict]]]:
        approvals = browser.browser_approvals()
        records = browser.browser_handoffs(approvals, prune=True)
        held = {row["task_id"] for _, row in records if "target_id" in row}
        pending = [(path, row) for path, row in records if "target_id" not in row
                   and browser.pending_task(approvals.get(row["task_id"], {}))]
        for aid in deferrals.keys() - {row["task_id"] for _, row in pending}:
            del deferrals[aid]
        return held, pending

    def report(aid: str, reason: str) -> None:
        if deferrals.get(aid) != reason:
            log(f"browser handoff {aid} {reason}")
            deferrals[aid] = reason

    held, pending = requests()
    if not pending:
        return True

    import memguard
    slots = memguard.settings()["max_browser"]
    identity = {"title": "owner browser handoff", "pid": os.getpid(),
                "born": memguard.live_birth(os.getpid())}
    with ExitStack() as stack:
        try:
            # A worker releases its slot only after tearing down its job. Reserve
            # all slots briefly so none can start Edge or clean up while we claim it.
            for _ in range(slots):
                lock = memguard.BrowserLock(STATE, slots)
                stack.callback(lock.release)
                lock.acquire(identity)
        except memguard.Refused:
            for _, row in pending:
                if row["task_id"] not in held:
                    report(row["task_id"], "deferred: waiting for the browser slot")
            return True
        held, pending = requests()
        ok = True
        for index, (path, row) in enumerate(pending):
            aid = row["task_id"]
            if STOP.exists():
                break
            if aid in held:  # repeated submissions for one task shouldn't open duplicate tabs
                path.unlink(missing_ok=True)
                deferrals.pop(aid, None)
                continue
            try:
                browser.open_owner_tab(row["url"], lambda target: browser.hold_handoff(path, row, target))
            except browser.HandoffDeferred as e:
                for _, waiting in pending[index:]:
                    if waiting["task_id"] not in held:
                        report(waiting["task_id"], f"deferred: {e}")
                break
            except (Exception, SystemExit) as e:
                # Playwright errors may include the full checkout URL. Only log its type.
                report(aid, f"will retry ({type(e).__name__})")
                ok = False
            else:
                held.add(aid)
                deferrals.pop(aid, None)
                log(f"browser handoff {aid} opened an owner-held tab")
        return ok


def tidy_browser() -> int:
    """Keep the legacy cleanup policy, but never offer owner-held targets to it."""
    import housekeeping

    if (STATE / "browser-handoffs").is_dir():
        browser = _browser_helper()
        approvals = browser.browser_approvals()
        holds = [row for _, row in browser.browser_handoffs(approvals) if "target_id" in row]
        if holds:
            from worker import active_workers
            if active_workers(STATE / "workers", strict=True):
                return 0
            held = {row["target_id"] for row in holds}
            managed = {row["task_id"] for row in holds}
            candidates = [page for page in browser.tabs() if page["id"] not in held]
            legacy = [row for aid, row in approvals.items() if aid not in managed]
            return browser.close_targets(housekeeping.pages_to_close(candidates, legacy, time.time()))
    return housekeeping.tidy_browser(log=log, notify=lambda t: notify("chat", t))


def effective_settings(*, api: bool = False) -> Path:
    """principal-settings.json plus settings derived from config.json (auto-compact window)."""
    settings = json.loads((HERE / "principal-settings.json").read_text(encoding="utf-8"))
    if api:
        settings["permissions"] = claude_api.headless_permissions(settings["permissions"], principal=True)
    if P.get("autocompact_tokens"):
        settings.setdefault("modelSettings", {}).setdefault(P["model"], {})["autoCompactWindow"] = int(P["autocompact_tokens"])
    STATE.mkdir(exist_ok=True)
    path = STATE / ("principal-settings.api.effective.json" if api else "principal-settings.effective.json")
    write_json(path, settings)
    return path


def kill_stale_principals(why: str, keep: int | None = None) -> int:
    """Terminate only verified principals whose Windows parent is definitely gone."""
    def orphan(proc):
        return procs.alive(proc.parent) is False

    principals, _ = procs.scan(HERE, "principal")
    stale = {}
    for pid, proc in principals.items():
        if pid == keep:
            continue
        if not orphan(proc):
            log(f"leaving principal pid={pid} alone: parent pid={proc.parent} is alive or unreadable")
            continue
        log(f"stale principal pid={pid} found ({why}); terminating its process tree")
        stale[pid] = proc
        subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True, creationflags=NO_WINDOW)
    deadline = time.monotonic() + 5
    while stale and time.monotonic() < deadline and any(procs.alive(pid) is True for pid in stale):
        time.sleep(1)
    if any(procs.alive(pid) is not False for pid in stale):
        remaining, _ = procs.scan(HERE, "principal")
        for pid, proc in stale.items():
            if remaining.get(pid) == proc and orphan(proc):
                log(f"stale principal pid={pid} ignored the polite request; force-killing its tree")
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    return len(stale)


# --------------------------------------------------------------------------- principal


def principal_env(key: str | None) -> dict:
    # Keep the normal settings/session directory so either auth mode can resume the same ID.
    env = dict(os.environ)
    py = Path(sys.executable).parent
    env["PATH"] = f"{py};{py / 'Scripts'};" + env.get("PATH", "")
    env["AUTARCH_PY"] = sys.executable
    env["PYTHONIOENCODING"] = "utf-8"
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"  # Gmail/Drive/Docs connectors are never used; their tool lists cost startup tokens
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_PROFILE",
                 "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
                 "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                 "ANTHROPIC_BASE_URL"):
        env.pop(name, None)
    # Keep v1's fixed (possibly revoked) OAuth token from overriding the regular login.
    if key or (Path.home() / ".claude" / ".credentials.json").exists():
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    if key:
        # -p uses the env key ahead of the stored plan login. No apiKeyHelper or --bare needed.
        # https://code.claude.com/docs/en/authentication#authentication-precedence
        env.update(ANTHROPIC_API_KEY=key, ANTHROPIC_BASE_URL="https://api.anthropic.com",
                   CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1")
    return env


def billing_event(ev: dict) -> bool:
    """Inspect diagnostics, not ordinary report text that may discuss credits."""
    kind = ev.get("type")
    diagnostic = [ev.get("error"), ev.get("errors"), ev.get("api_error"),
                  ev.get("api_error_code"), ev.get("api_error_status")]
    if kind == "result" and (ev.get("is_error") or ev.get("subtype") not in (None, "success")):
        diagnostic.append(ev.get("result"))
    elif kind == "assistant" and not ev.get("parent_tool_use_id"):
        message = ev.get("message") or {}
        diagnostic.append(message.get("error"))
        diagnostic.extend(block.get("text", "") for block in message.get("content") or []
                          if block.get("type") == "text" and BILLING_DIAGNOSTIC.match(block.get("text", "")))
    elif kind == "error":
        diagnostic.append(ev)
    if kind == "result" and BILLING_DIAGNOSTIC.match(ev.get("result") or ""):
        diagnostic.append(ev["result"])
    return bool(claude_api.CREDIT_ERROR.search(json.dumps(diagnostic)))


BILLING_DIAGNOSTIC = re.compile(r"^\s*(?:API Error\b|Credit balance\b|Payment required\b)", re.I)

# The only built-in tools the principal gets. Every other tool schema (Workflow, Skill, worktree, cron, design,
# plan mode, notebooks...) costs startup tokens and is never used headless: measured Dec 8 on haiku, all default
# tools 29.2k tokens vs this set ~18k. Not permission rules. Bash AND PowerShell stay: which shell tool the CLI
# offers depends on the launch environment (a probe from Git Bash got only PowerShell), so never drop either.
PRINCIPAL_TOOLS = "Bash,PowerShell,Read,Write,Edit,Glob,Grep,Agent,WebSearch,WebFetch,TodoWrite,ToolSearch"

class Principal:
    """One claude process. Lines from its stdout go onto self.events."""

    def __init__(self, resume: str | None, effort: str, key: str | None = None):
        self.effort = effort
        self.auth = "api" if key else "plan"
        self.api_usage = claude_api.PrincipalUsage(resumed=bool(resume))
        self.api_began: date | None = None
        self.billing_failed = False
        self.stderr_billing_failed = False
        self._redact = (lambda text: text.replace(key, "[REDACTED]")) if key else (lambda text: text)
        LOGS.mkdir(parents=True, exist_ok=True)
        args = [
            "claude", "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose",
            "--model", P["model"],
            "--effort", effort,
            "--settings", str(effective_settings(api=bool(key))),
            "--append-system-prompt-file", str(HERE / "PRINCIPAL.md"),
        ]
        if key:
            # Subprocess scrubbing forces Manual mode. The API settings carry the allow rules.
            args += ["--permission-mode", "default", "--permission-prompts", "none"]
        else:
            args += ["--permission-mode", "bypassPermissions"]
        if P.get("chrome"):
            args.append("--chrome")
        else:
            # Startup context: no claude.ai connector or other MCP tool lists (Chrome needs its own MCP).
            args.append("--strict-mcp-config")
        args += ["--disable-slash-commands", "--tools", PRINCIPAL_TOOLS]  # drops the skill list and unused tool schemas
        if resume:
            args += ["--resume", resume]
        self.proc = subprocess.Popen(
            args, cwd=ROOT, env=principal_env(key), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW)
        self.session_id = resume
        self.events: queue.Queue = queue.Queue()
        self.raw = (LOGS / f"{time.strftime('%Y%m%dT%H%M%S')}-{self.proc.pid}.jsonl").open("a", encoding="utf-8")
        self.stderr_tail: list[str] = []
        self._err_reader = threading.Thread(target=self._read_err, daemon=True)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._err_reader.start()
        self._reader.start()

    def _clean_event(self, value):
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, list):
            return [self._clean_event(item) for item in value]
        if isinstance(value, dict):
            return {self._redact(k): self._clean_event(v) for k, v in value.items()}
        return value

    def _read(self) -> None:
        for line in self.proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                line = self._redact(line)
                if self.auth == "api" and claude_api.CREDIT_ERROR.search(line):
                    self.events.put({"type": "_billing_error"})
                ev = None
            else:
                if self.auth == "api":
                    ev = self._clean_event(ev)
                    line = json.dumps(ev, ensure_ascii=True) + "\n"
            self.raw.write(line)
            self.raw.flush()
            if isinstance(ev, dict):
                self.events.put(ev)
        self._err_reader.join(timeout=2)
        self.events.put({"type": "_exit"})

    def _read_err(self) -> None:
        for line in self.proc.stderr:
            line = self._redact(line.rstrip())
            if self.auth == "api" and claude_api.CREDIT_ERROR.search(line):
                self.stderr_billing_failed = True
            self.stderr_tail = (self.stderr_tail + [line])[-30:]

    def send(self, text: str) -> bool:
        try:
            self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
            self.proc.stdin.flush()
            if self.auth == "api" and self.api_began is None:
                self.api_began = now().astimezone().date()
            return True
        except (OSError, ValueError):
            return False

    def close(self, wait: float = 120) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            # Graceful stdin close was ignored: kill the whole tree (/T) so tool subprocesses die too, never
            # just the top process (an orphaned `claude -p` kept working after the 20:01Z restart).
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=NO_WINDOW)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._reader.join(timeout=3)
        self.raw.close()

    def alive(self) -> bool:
        return self.proc.poll() is None


# --------------------------------------------------------------------------- prompts


def boot_prompt(gen: int) -> str:
    return (
        f"BOOT — you are Autarch principal generation {gen}, started {iso()}.\n"
        "Read CHARTER.md (autarch/PRINCIPAL.md is already your system prompt), then STATE.md (the handoff "
        "from your predecessor, if any). Read each file separately with the Read tool, never with cat/head in a "
        "shell. If any output says it was truncated, saved to a file, or shows only a preview, read the rest "
        "(with offset/limit) before doing anything else. Then run "
        "`python autarch/tell.py inbox`, say hello and your plan to Kevin in a few plain sentences, then get to work. "
        "You will be kept running across many turns in this same session."
    )


MAX_SLEEP = timedelta(hours=24)
FRESH_AFTER_SLEEP = timedelta(minutes=55)  # the prompt cache is gone after about an hour
SLEEP_HANDOFF_PROMPT = (
    "SLEEP HANDOFF — you asked to sleep until {when}. That is long enough for the prompt cache to expire, so "
    "you will wake as a FRESH session with none of this context (Kevin: no agent should reread a whole cold "
    "context). Make STATE.md a complete handoff now: top section = what's in flight, what's scheduled and "
    "when, and the exact next steps. Commit it. Then end with the same NEXT: sleep line (or NEXT: continue "
    "if you'd rather keep working now). Keep STATE.md under about 12 KB: move older sections into "
    "`journal/` instead of letting them pile up. Keep this short; no session report needed."
)
APPROVE_WORDS = {"approve", "approved", "yes", "y", "ok", "okay", "sure", "go", "accept", "accepted", "lgtm"}
DENY_WORDS = {"deny", "denied", "no", "n", "reject", "rejected", "decline", "declined"}


def save_attachments(m: dict) -> list[str]:
    """Download Kevin's attachments (screenshots etc.) so the principal can open them with Read."""
    import urllib.parse
    import urllib.request
    out = []
    folder = STATE / "attachments"
    folder.mkdir(parents=True, exist_ok=True)
    for url in m.get("attachments") or []:
        name = Path(urllib.parse.urlparse(url).path).name or "file"
        dest = folder / f"{m['id']}-{name}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "autarch-runner"})
            with urllib.request.urlopen(req, timeout=30) as r:
                dest.write_bytes(r.read())
            out.append(str(dest))
        except Exception as e:
            log(f"attachment download failed ({name}): {e}")
            break
    return out


def approval_outcome(text: str) -> str | None:
    """approved / denied / done from the first word of Kevin's reply in an approval post."""
    words = re.findall(r"[a-z]+", text.lower())
    if not words:
        return None
    if words[0] in APPROVE_WORDS:
        return "approved"
    if words[0] in DENY_WORDS:
        return "denied"
    if words[0] in {"done", "finished", "complete", "completed"}:
        return "done"
    return None


def continue_prompt(turn: int) -> str:
    return (
        f"CONTINUE (turn {turn + 1}, {iso()}). Keep executing your plan as one long work block "
        "(1-3 hours): plan, brief workers (as many as the work splits into and the allowances support: Codex, or free OpenRouter workers with --free), review their results, decide, then take the "
        "next step. You supervise; workers execute. Do not end this turn just to wait for workers. Kevin "
        "and approvals are never a reason to stop or sleep: an approval may take weeks. If the current "
        "venture is blocked, pursue the core objective with other work (distribution and marketing for "
        "what exists, validating demand, new-venture research). Keep STATE.md current. Close the turn "
        "with your session report (a few plain sentences for Kevin; it goes to #executive-log), then "
        "`NEXT: continue` to start immediately (the default), `NEXT: sleep <n>m|h` for a delay "
        "(e.g. 90m or 2h), or `NEXT: sleep until <time ET>` for a scheduled start "
        "(e.g. 4:05 PM ET, Dec 6 4:05 PM ET, or 2026-12-06T21:05Z). "
        "Time-only values mean the next occurrence. Sleep is limited to 24 hours, and owner "
        "messages can wake you early. Append `effort=high|xhigh|max` to set the next session's "
        "reasoning effort. Omit it to keep the current setting."
    )


HANDOFF_REMINDERS = {
    400000: (
        "Context note: you're at about 400k tokens. When you reach a clean checkpoint (workers collected, "
        "nothing half-done), consider handing off: rewrite STATE.md for a successor and end the turn with "
        "`NEXT: handoff`. Automatic compaction happens at 550k."
    ),
    500000: (
        "Context note: you're at about 500k tokens, and automatic compaction at 550k loses nuance that a "
        "written handoff keeps. Handing off at the next clean checkpoint would be better than being "
        "compacted: rewrite STATE.md for a successor and end the turn with `NEXT: handoff`. If you're "
        "mid-task, finish the step first."
    ),
}


def handoff_reminder_text(threshold: int) -> str:
    """Wording for a configured threshold: the nearest built-in text at or below it, with the number adjusted."""
    base = HANDOFF_REMINDERS[max([t for t in HANDOFF_REMINDERS if t <= threshold] or [min(HANDOFF_REMINDERS)])]
    return base.replace("about 400k", f"about {threshold // 1000}k").replace("about 500k", f"about {threshold // 1000}k")


STOP_PROMPT = (
    "OWNER STOP — the owner has stopped Autarch. Do not start anything new. Bring STATE.md up to date "
    "within a few minutes, close with a short session report as usual, and end your turn with `NEXT: stop`."
)

NEXT_RE = re.compile(r"NEXT:[ \t]*([^\n]*)", re.I)
NEXT_EFFORT_RE = re.compile(r"[ \t]+effort=", re.I)
EFFORTS = {"high", "xhigh", "max"}
UTC_START_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z", re.I)
ET_START_RE = re.compile(
    r"(?:(?P<month>[a-z]{3})\s+(?P<day>\d{1,2})\s+)?"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})(?:\s*(?P<period>AM|PM))?(?:\s+ET)?",
    re.I,
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def parse_start(value: str, at: datetime) -> datetime:
    if UTC_START_RE.fullmatch(value):
        return datetime.fromisoformat(value.upper().removesuffix("Z")).replace(tzinfo=timezone.utc)
    m = ET_START_RE.fullmatch(value)
    if not m:
        raise ValueError("unrecognized start time")
    local = eastern_local(at)
    month, day = m["month"], m["day"]
    hour = int(m["hour"])
    if m["period"]:
        if not 1 <= hour <= 12:
            raise ValueError("invalid 12-hour clock hour")
        hour = hour % 12 + (12 if m["period"].lower() == "pm" else 0)
    wall = datetime(local.year, MONTHS.index(month.lower()) + 1 if month else local.month,
                    int(day) if day else local.day, hour, int(m["minute"]))
    # Try both occurrences in the fall overlap. A time-only request skips a spring gap.
    for _ in range(3 if not month else 1):
        instants = eastern_instants(wall)
        for candidate in instants:
            if candidate > at:
                return candidate
        if month:
            if instants:
                return instants[-1]  # parse_next will report the past target
            raise ValueError("Eastern time does not exist")
        wall += timedelta(days=1)
    raise ValueError("no upcoming Eastern occurrence")


def parse_next(text: str, at: datetime | None = None) -> tuple[str, datetime | None, str | None]:
    """Return the action, wake time and optional effort override from the last NEXT directive."""
    found = list(NEXT_RE.finditer(text or ""))
    if not found:
        return "continue", None, None
    command, *suffix = NEXT_EFFORT_RE.split(found[-1][1].strip(), maxsplit=1)
    effort = suffix[0].strip() if suffix else None
    if suffix and effort not in EFFORTS:
        log("warning: ignoring invalid NEXT effort; expected high, xhigh or max")
        effort = None
    command = command.strip().strip("`*_.").strip().lower()
    if command in ("continue", "handoff", "stop"):
        return command, None, effort
    at = at if at is not None else now()
    relative = re.fullmatch(r"sleep\s+([0-9]+)\s*([mh])", command)
    absolute = re.fullmatch(r"sleep\s+until\s+(.+)", command)
    try:
        if relative:
            unit = 60 if relative[2] == "h" else 1
            # Saturate oversized numbers before converting or constructing a timedelta.
            digits = relative[1].lstrip("0")
            amount = int(digits or "0") if len(digits) <= 4 else 10000
            target = at + timedelta(minutes=amount * unit)
        elif absolute:
            target = parse_start(absolute[1], at)
        else:
            raise ValueError("expected continue, a sleep duration, or sleep until a time")
    except ValueError as e:
        log(f"ignoring NEXT directive: {e}; continuing now")
        return "continue", None, None
    if target <= at:
        log("ignoring NEXT sleep: start time is not in the future; continuing now")
        return "continue", None, effort
    if target - at > MAX_SLEEP:
        log("NEXT sleep exceeds 24h; clamped to 24h")
        target = at + MAX_SLEEP
    return "sleep", target, effort


def next_start(wake_at: datetime | None, stopped: bool = False) -> str:
    if stopped:
        return "Next start: not scheduled"
    return f"Next start: {fmt_local(wake_at, date=True) if wake_at else 'now'}"


def ellipsize(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def upcoming_reminders(state: Path) -> str:
    heading = "**Upcoming reminders**\n"
    try:
        lines = []
        for row in remind.pending(remind.read(state))[:8]:
            when = fmt_local(datetime.fromisoformat(row["due_at"]), date=True).rsplit(" ", 1)[0] + " ET"
            preview = ellipsize(" ".join(row["text"].split()), 90)
            if hours := row.get("repeat_hours"):
                count, unit = (hours // 24, "day") if hours % 24 == 0 else (hours, "hour")
                preview += f" (every {count} {unit}{'' if count == 1 else 's'})"
            lines.append(f"{when} — {preview}")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return heading + "Could not read reminders."
    return heading + ("\n".join(lines) or "No reminders scheduled.")


LIMIT_RE = re.compile(r"(usage limit|rate limit|limit reached|overloaded|429|quota)", re.I)
AUTH_RE = re.compile(r"(authenticat|oauth|/login|not logged in|invalid api key)", re.I)


# --------------------------------------------------------------------------- runner


class Runner:
    def __init__(self):
        STATE.mkdir(exist_ok=True)
        self.rt = read_json(RUNTIME, {})
        self.rt.pop("restart_handoff", None)
        self.rt.setdefault("generation", 0)
        self.rt.setdefault("session_id", None)
        self.rt.setdefault("turn", 0)
        self.cursor = read_json(STATE / "discord-cursor.json", {})
        self.pending_owner: list[dict] = []
        self.next_poll = 0.0
        self.started_at = now()
        self.next_reminder_check = 0.0
        self.next_reminder_wake = 0.0
        self.next_kb_sleep = 0.0
        self.principal: Principal | None = None
        self.ctx_tokens = 0
        self.mode = "starting"
        self.wake_at: datetime | None = None
        self.stop_sent = False
        self.sleep_handoff_sent = False
        self.short_turns = 0
        self.bg_tasks: list[str] = []   # the principal's background tasks still running
        self.bg_nudged = False          # already told it not to end a turn to wait on them
        self.unconfirmed_turns = 0     # results still needed after mid-turn input
        self.turn_started: float | None = None
        self.rt.setdefault("session", self.rt["turn"])  # work blocks reported; a pushed-back turn is not one
        self.feed = feed.Feed(log, lambda: self.rt["session"] + 1, P["model"], self.effort)

    @property
    def effort(self) -> str:
        return self.rt.get("effort", P["effort"])

    # ---- bookkeeping
    def save(self, **kw) -> None:
        self.rt.update(kw)
        self.rt.update({
            "pid": os.getpid(), "heartbeat": iso(), "mode": self.mode, "context_tokens": self.ctx_tokens,
            "principal_pid": self.principal.proc.pid if self.principal and self.principal.alive() else None,
            "wake_at": iso(self.wake_at) if self.wake_at else None,
        })
        save_state(RUNTIME, self.rt)

    def status_text(self) -> str:
        import worker

        rt = self.rt
        s = f"**Autarch** · {self.mode}"
        if STOP.exists():
            s += " · STOP present"
        s += f"\nPrincipal gen {rt['generation']}, turn {rt['turn']}, context ≈{self.ctx_tokens:,} tokens"
        s += "\n" + next_start(self.wake_at, stopped=self.mode == "stopped")
        s += "\n\n" + upcoming_reminders(STATE)
        workers = worker.active_workers(STATE / "workers")
        worker_line = f"Workers running: {len(workers)}"
        if workers:
            titles = sorted(" ".join(str(w.get("title") or "").split()) or "(untitled)" for w in workers)
            worker_line += " — " + ", ".join(titles)
        # Stay within the Discord sender's single-message budget even with many workers.
        s += "\n" + ellipsize(worker_line, discord.MAX - len(s) - 1)
        remaining = min(1200, discord.MAX - len(s) - 2)
        st = ROOT / "STATE.md"
        if remaining > 0 and st.exists():
            head = st.read_text(encoding="utf-8").split("\n## ", 2)
            s += "\n\n" + ("## " + head[1] if len(head) > 1 else head[0])[:remaining]
        return s

    # ---- owner channel
    def poll_owner(self) -> None:
        if time.time() < self.next_poll:
            return
        self.next_poll = time.time() + CFG["discord"]["poll_seconds"]
        threads = {}
        try:
            for line in (STATE / "approvals.jsonl").read_text(encoding="utf-8").splitlines():
                r = json.loads(line) if line.strip() else {}
                if r.get("state") == "pending" and r.get("thread"):
                    threads[r["thread"]] = f"approval {r['id']}"
        except (OSError, ValueError):
            pass
        poll_started = now()
        since = datetime.fromisoformat(self.cursor.get(workflows.ARCHIVE_CURSOR, self.started_at.isoformat()))
        worker_threads, complete = workflows.owner_threads(STATE, self.cursor, since, log)
        threads.update(worker_threads)
        failed_threads = set()

        def thread_error(tid, error):
            failed_threads.add(tid)
            log(f"Discord thread {tid} poll or delivery failed ({type(error).__name__}).")

        try:
            msgs, cursor = discord.owner_messages_since(self.cursor, threads, on_thread_error=thread_error)
        except Exception as e:
            log(f"discord poll failed: {e}")
            return
        owner_chat = []
        for message in msgs:
            role = message["channel"]
            if not role.startswith("workflow "):
                owner_chat.append(message)
                continue
            tid = role.split(" ", 1)[1]
            if tid in failed_threads:
                continue
            try:
                workflows.route_owner(STATE, tid, message)
            except (OSError, ValueError, discord.DiscordError) as e:
                cursor[tid] = self.cursor.get(tid, tid)
                thread_error(tid, e)
        if complete and failed_threads.isdisjoint(worker_threads):
            cursor[workflows.ARCHIVE_CURSOR] = poll_started.isoformat()
        self.cursor = cursor
        save_state(STATE / "discord-cursor.json", self.cursor)
        for m in owner_chat:
            text = m["text"].strip()
            cmd = text.lower().split()[0] if text else ""
            if cmd == "/status":
                notify("commands" if m["channel"] == "commands" else "chat", self.status_text())
                continue
            if cmd == "/stop":
                STOP.write_text(f"owner /stop via Discord at {iso()}\n", encoding="utf-8")
                notify("chat", "STOP set. The principal is checkpointing and will shut down.")
                continue
            if cmd == "/start":
                where = "commands" if m["channel"] == "commands" else "chat"
                if STOP.exists():
                    STOP.unlink(missing_ok=True)
                    notify(where, "Starting Autarch.")
                else:
                    notify(where, "Autarch is already running.")
                continue
            if cmd == "/usage":
                try:
                    import worker
                    worker.codex_live_usage()
                    text = worker.usage_text()
                except Exception as e:
                    text = f"Usage reading failed: {e}"
                notify("commands" if m["channel"] == "commands" else "chat", text)
                continue
            if cmd == "/analytics":
                role = m["channel"]
                where = next((cid for cid, label in threads.items() if label == role), role)
                try:
                    import analytics
                    text, png_path = analytics.build_report()
                    try:
                        discord.post_file(where, text, png_path)
                    finally:
                        try:
                            Path(png_path).unlink(missing_ok=True)
                        except OSError as e:
                            log(f"analytics cleanup failed: {e}")
                except Exception as e:
                    error = f"Analytics failed: {e}"
                    if where in ("commands", "chat"):
                        notify(where, error)
                    else:
                        try:
                            discord.post_to(where, error)
                        except Exception as post_error:
                            log(f"analytics error reply failed: {post_error}")
                continue
            if m.get("attachments"):
                m = dict(m, files=save_attachments(m))
            if m["channel"].startswith("approval "):
                m = self.close_approval(m)
            with (STATE / "inbox.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
            self.pending_owner.append(m)
            log(f"owner message {m['id']}: {text[:120]}")

    def close_approval(self, m: dict) -> dict:
        """Kevin answered an approval: record it and close its post now, as the v1 bridge did.
        The principal still gets the full reply (conditions included)."""
        aid = m["channel"].split(" ", 1)[1]
        outcome = approval_outcome(m["text"])
        if not outcome:
            return m
        try:
            import tell
            tell.decide([aid, outcome, "Kevin: " + m["text"].strip()[:300]])
            log(f"approval {aid} closed as {outcome} by Kevin's reply")
            m = dict(m, text=f"[the runner recorded this as {outcome} and closed the post] " + m["text"])
        except Exception as e:
            log(f"closing approval {aid} failed: {e}")
        return m

    def kb_sleep_notice(self) -> str:
        if kb_sleep.active_sleep(STATE):
            return "\nKB sleep is active. Avoid editing kb/ or the journal until it finishes."
        return ""

    def side_input_sent(self) -> None:
        if self.mode == "sleeping":
            self.mode, self.wake_at = "working", None
        else:
            # The next result could belong to the old turn, with this input still in Claude's queue.
            self.unconfirmed_turns = max(1, self.unconfirmed_turns) + 1

    def flush_operator(self) -> None:
        if (not OPERATOR_NOTE.exists() or not self.principal or not self.principal.alive()
                or kb_sleep.active_sleep(STATE)):
            return
        try:
            note = OPERATOR_NOTE.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if not note:
            return
        if self.mode == "sleeping":
            self.refresh_effort()
        if self.principal.send(
                "OPERATOR NOTE — from the Claude Code session that maintains Autarch for Kevin (not Kevin "
                "himself, but it relays his instructions faithfully). Act on it; say in your reply text what "
                f"you are changing.\n{note}"):
            OPERATOR_NOTE.unlink(missing_ok=True)
            log(f"operator note delivered: {note[:120]!r}")
            self.side_input_sent()

    def flush_owner(self) -> None:
        if not self.pending_owner or not self.principal or not self.principal.alive():
            return
        parts = []
        for m in self.pending_owner:
            files = m.get("files") or []
            extra = "".join(f"\n  attachment saved at {f} (open it with the Read tool to see it)" for f in files)
            extra += "".join(f"\n  attachment (download failed): {a}" for a in (m.get("attachments") or [])[len(files):])
            parts.append(f"[{m['at'][:16]}Z #{m['channel']} id={m['id']}] {m['text']}{extra}")
        msg = ("OWNER MESSAGE — from Kevin on Discord. FIRST reply to him with "
               "`python autarch/tell.py chat \"...\"` (one to three plain sentences: what you understood and "
               "what you'll do; your thinking is not a reply), then act on it. Look at every attachment. "
               "A message labelled `#approval <id>` is his reply inside that approval's post; if it starts "
               "with approve/deny/done the runner has already recorded it and closed the post, otherwise "
               "close it with `python autarch/tell.py decide <id> approved|denied|done ...`.\n" + "\n".join(parts))
        if self.principal.send(msg + self.kb_sleep_notice()):
            n = len(self.pending_owner)
            self.pending_owner.clear()
            self.feed.line(f"-# 📨 Delivered {'your message' if n == 1 else f'{n} messages'} to the executive.")
            self.side_input_sent()

    def due_reminders(self) -> list[dict]:
        if time.monotonic() < self.next_reminder_check:
            return []
        try:
            return remind.due(STATE, now())
        except (OSError, ValueError, KeyError, TypeError) as e:
            self.next_reminder_check = time.monotonic() + 30
            log(f"could not read reminders; will retry: {e}")
            return []

    def flush_reminders(self, due: list[dict]) -> None:
        for reminder in due:
            if (STOP.exists() or self.mode not in ("working", "sleeping") or not self.principal
                    or not self.principal.alive() or kb_sleep.active_sleep(STATE)):
                return
            if self.mode == "sleeping":
                self.refresh_effort()
            at = now()
            rid = reminder["id"]
            try:
                row = remind.claim(STATE, rid, at)
            except OSError as e:
                log(f"could not claim reminder {rid}; will retry: {e}")
                self.next_reminder_check = time.monotonic() + 30
                return
            if row is None:  # Cancelled after polling.
                continue
            target = datetime.fromisoformat(row["due_at"])
            late = target < self.started_at or (at - target) > timedelta(seconds=30)
            label = f"REMINDER (set {fmt_local(datetime.fromisoformat(row['set_at']), date=True)}"
            if late:
                label += f", late, due {fmt_local(target, date=True)}"
            note = f"{label}): {row['text']}"
            # Same stream-json user-message path as an owner message. Claude queues
            # this input between tool calls when a turn is already in flight.
            sent = self.principal.send(note)
            try:
                remind.finish(STATE, rid, now() if sent else None)
            except OSError as e:
                log(f"could not finalize reminder {rid}; dispatch will not be replayed: {e}")
            if not sent:
                return
            self.side_input_sent()
            preview = " ".join(note.split())
            log(f"reminder delivered: {rid} {preview[:120]}")
            self.feed.line(f"-# {preview[:300]}")

    def wake_if_needed(self, due: list[dict]) -> None:
        if self.mode not in ("sleeping", "paused"):
            return
        if not self.pending_owner and kb_sleep.active_sleep(STATE):
            return
        wake = self.wake_at and now() >= self.wake_at
        if self.mode == "sleeping" and (wake or self.pending_owner or (due and self.rt.get("fresh_on_wake"))):
            if self.rt.pop("fresh_on_wake", False):
                self.mode, self.wake_at = "working", None
                why = "Kevin's message" if self.pending_owner else "a reminder" if due else "the scheduled time"
                source = "the KB sleep handoff" if self.rt.pop("kb_sleep_handoff", False) else "a long sleep"
                log(f"waking from {source} ({why}): starting a fresh session")
                if self.principal:
                    self.principal.close()
                self.start_principal(fresh=True)
                notify("log", f"\u21bb Woke from a scheduled sleep ({why}); fresh session, principal gen "
                              f"{self.rt['generation']}, picking up from STATE.md.")
            else:
                self.refresh_effort()
                if not self.pending_owner:
                    self.mode, self.wake_at = "working", None
                    self.principal.send(f"WAKE at {iso()} — your requested sleep is over. " + continue_prompt(self.rt["turn"]))
        elif self.mode == "paused" and (wake or self.pending_owner or
                                        (due and time.monotonic() >= self.next_reminder_wake)):
            if due:
                # Don't restart every loop if the principal still cannot start.
                self.next_reminder_wake = time.monotonic() + 30
            self.wake_at = None
            fresh = self.rt.pop("fresh_on_wake", False) or not self.rt.get("session_id")
            self.start_principal(fresh=fresh)

    # ---- lifecycle
    def refresh_effort(self) -> None:
        """At a clean boundary, replace the process without starting a separate turn."""
        if (self.principal and self.principal.auth == "api" and self.principal.api_began is None
                and not self.bg_tasks):
            try:
                with claude_api.ledger_lock():
                    why = claude_api.principal_block(API, now().astimezone().date())
            except claude_api.METER_ERRORS:
                why = "Claude API meter unavailable"
            if why:
                self.switch_to_plan(why, quiet=True)
                return
        if self.principal and self.principal.effort != self.effort and not self.bg_tasks:
            self.principal.close()
            self.start_principal(fresh=False, quiet=True)

    def start_principal(self, fresh: bool, quiet: bool = False, *, force_plan: bool = False) -> None:
        self.feed.reset_agents(effort=self.effort)
        self.bg_tasks = []
        self.bg_nudged = False
        self.unconfirmed_turns = 0
        if fresh:
            self.rt["generation"] += 1
            self.rt["session_id"] = None
            self.rt["turn"] = 0
            self.ctx_tokens = 0
        elif not self.rt.get("turn") and not force_plan:
            # This generation never completed a turn (e.g. sign-in failed at boot): boot it
            # again rather than "resume" a session that never received its instructions.
            self.rt["session_id"] = None
        resume = None if fresh else self.rt.get("session_id")
        key = None if force_plan else claude_api.principal_key(
            API, now(), P["model"], self.rt.get("principal_api_blocked_cycle"))
        self.principal = Principal(resume, self.effort, key)
        self.stop_sent = False
        if fresh:
            self.rt.pop("handoff_reminders_sent", None)
        if not quiet or self.mode != "sleeping":
            self.mode = "working"
        if not quiet:
            self.rt.pop("kb_sleep_handoff", None)
        log(f"principal gen {self.rt['generation']} {'resumed' if resume else 'started'} "
            f"pid={self.principal.proc.pid} resume={resume} auth={self.principal.auth} effort={self.principal.effort}")
        if not resume:
            self.principal.send(boot_prompt(self.rt["generation"]) + self.kb_sleep_notice())
        elif quiet:
            pass  # the normal continue or wake message will start the next turn
        else:
            self.principal.send(
                f"RESUMED at {iso()} after an interruption (crash, usage limit or restart). Your operating instructions "
                "may have been updated: re-read CHARTER.md and autarch/PRINCIPAL.md in full. Subagents that "
                "were running inside Claude are gone, but detached workers can still be running. Check "
                "`python autarch/worker.py --results` and the active workers before relaunching anything. "
                "Check `python autarch/tell.py inbox` and `python autarch/tell.py approvals` (open asks to Kevin), "
                "re-orient from STATE.md if needed, and continue." + self.kb_sleep_notice())
        self.save()

    def switch_to_plan(self, why: str, *, quiet: bool) -> None:
        self.principal.close(wait=30)
        message = f"principal switched to plan: {why}"
        log(message)
        notify("chat", message)
        self.start_principal(fresh=False, quiet=quiet, force_plan=True)

    def meter_api_turn(self, ev: dict, billing: bool) -> str:
        today = now().astimezone().date()
        began = self.principal.api_began or today
        self.principal.api_began = None
        why = "Claude API credit exhausted or provider spend limit reached"
        if billing:
            # Persist locally too, so even a failed ledger write cannot retry API
            # billing within this cycle on a later principal/runner restart.
            day, _, _ = claude_api.limits(API)
            self.save(principal_api_blocked_cycle=claude_api.cycle_start(day, today).isoformat())
        try:
            ev = self.principal.api_usage.turn(ev)
        except claude_api.METER_ERRORS:
            ev = {}  # Invalid counters are not silently treated as measured zero.
        try:
            blocked = claude_api.principal_result(API, P["model"], min(began, today), today, ev, billing)
        except claude_api.METER_ERRORS:
            return why if billing else "Claude API meter unavailable"
        return why if billing else blocked

    def check_handoff_reminders(self) -> None:
        """Send each gentle handoff reminder once per principal session, as soon as live context
        first passes its threshold (mid-turn, the way owner messages arrive). Only the highest
        threshold crossed is sent if several were jumped. A threshold re-arms when context falls
        well below it (compaction); a fresh successor starts with none sent."""
        marks = sorted(int(t) for t in P.get("handoff_reminders") or [])
        old = self.rt.get("handoff_reminders_sent", [])
        sent = [t for t in old if self.ctx_tokens >= 0.8 * t]
        crossed = [t for t in marks if self.ctx_tokens >= t and t not in sent]
        if crossed and self.principal and not self.stop_sent and not STOP.exists():
            if self.principal.send(handoff_reminder_text(crossed[-1])):
                sent += crossed
                log(f"handoff reminder sent at ctx={self.ctx_tokens} (threshold {crossed[-1]})")
        if sent != old:
            self.rt["handoff_reminders_sent"] = sent
            self.save()

    def handle_event(self, ev: dict) -> str | None:
        t = ev.get("type")
        if self.principal.auth == "api" and (t == "_billing_error" or billing_event(ev)):
            self.principal.billing_failed = True
        if t == "system" and ev.get("subtype") == "background_tasks_changed":
            # Only agents and Codex workers count: a leftover shell watcher or dev server must not
            # hold turns open.
            self.bg_tasks = [d.get("description") or "?" for d in ev.get("tasks") or []
                             if d.get("task_type") == "local_agent"
                             or str(d.get("description") or "").lower().startswith("codex worker")]
        elif t == "rate_limit_event" and self.principal.auth == "plan":
            w = (ev.get("rate_limit_info") or {}).get("unifiedWindows") or {}
            if w:
                try:
                    import worker
                    reading = {"at": iso()}
                    for name in ("five_hour", "seven_day"):
                        window = w.get(name) or {}
                        if window.get("utilization") is not None:
                            reading[name] = round(100 * float(window["utilization"]))
                            reading[f"{name}_resets"] = window.get("resetsAt")
                    worker.write_usage("claude", reading)
                except Exception as e:
                    log(f"usage record failed: {e}")
        elif t == "system" and ev.get("subtype") == "compact_boundary":
            log(f"context compacted: {json.dumps(ev.get('compact_metadata') or {})[:200]}")
        elif t == "system" and ev.get("subtype") == "init":
            if ev.get("session_id") and ev["session_id"] != self.rt.get("session_id"):
                self.rt["session_id"] = ev["session_id"]
                self.save()
        elif t == "assistant":
            if self.mode == "sleeping" and not ev.get("parent_tool_use_id"):
                self.mode, self.wake_at = "working", None
            if not ev.get("parent_tool_use_id") and self.turn_started is None:
                self.turn_started = time.time()
                self.feed.line(f"-# \u2500\u2500\u2500 Session {self.rt['session'] + 1} \u00b7 "
                               f"{fmt_local(self.turn_started)} \u00b7 {feed.model_name(P['model'])} \u00b7 "
                               f"effort {self.principal.effort} \u00b7 auth={self.principal.auth} \u2500\u2500\u2500")
            u = ev.get("message", {}).get("usage") or {}
            ctx = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            if ctx and not ev.get("parent_tool_use_id"):
                self.ctx_tokens = ctx
                self.check_handoff_reminders()
        elif t == "result":
            return "result"
        elif t == "_exit":
            return "exit"
        return None

    def maybe_kb_sleep(self, *, check_now: bool = False, handoff: bool = False) -> None:
        if not check_now and time.monotonic() < self.next_kb_sleep:
            return
        self.next_kb_sleep = time.monotonic() + 60
        try:
            principal_alive = self.principal is not None and self.principal.alive()
            idle = not principal_alive or ((self.mode == "sleeping" or handoff)
                                          and not self.bg_tasks and not self.bg_nudged
                                          and not self.unconfirmed_turns and not self.pending_owner)
            status = kb_sleep.poll(ROOT, STATE, CFG.get("kb_sleep") or {}, at=now(), principal_idle=idle)
            if status and status.startswith("KB sleep started"):
                log(status)
        except Exception as exc:
            log(f"KB sleep dispatch failed ({type(exc).__name__})")

    def on_result(self, ev: dict) -> None:
        self.unconfirmed_turns = max(0, self.unconfirmed_turns - 1)
        switched = ""
        if self.principal.auth == "api":
            billing = self.principal.billing_failed or self.principal.stderr_billing_failed or billing_event(ev)
            if ev.get("session_id"):
                self.rt["session_id"] = ev["session_id"]
            switched = self.meter_api_turn(ev, billing)
            if billing or (switched and (ev.get("is_error") or ev.get("subtype") not in (None, "success"))):
                self.turn_started = None
                if self.stop_sent or STOP.exists():
                    self.shutdown("STOP")
                else:
                    self.switch_to_plan(switched, quiet=False)
                return
        text = ev.get("result") or ""
        self.rt["last_result"] = {"at": iso(), "subtype": ev.get("subtype"), "is_error": ev.get("is_error"),
                                  "num_turns": ev.get("num_turns"), "cost_usd": ev.get("total_cost_usd"),
                                  "text": text[-600:]}
        log(f"turn {self.rt['turn'] + 1} done: {ev.get('subtype')} steps={ev.get('num_turns')} ctx={self.ctx_tokens} :: {text[-160:]!r}")
        if ev.get("is_error") or ev.get("subtype") not in (None, "success"):
            self.pause_for_error(text)
            return
        self.rt["turn"] += 1
        self.rt["last_turn_ok_at"] = iso()  # the prompt cache is warm as of now
        self.rt.pop("last_alert", None)
        action, wake_at, effort = parse_next(text)
        if effort is not None and effort != self.rt.get("effort"):
            self.save(effort=effort)
        if self.stop_sent or action == "stop":
            self.post_report(text, next_start(None, stopped=True))
            self.shutdown("stopped by owner")
            return
        handoff_done = action == "handoff"
        if switched:
            # No new API work may be sent after this result.
            self.switch_to_plan(switched, quiet=True)
        if handoff_done:
            self.post_report(text, next_start(None))
            restart_requested = RESTART.exists()
            if not restart_requested:
                self.maybe_kb_sleep(check_now=True, handoff=True)
            if kb_sleep.active_sleep(STATE):
                self.mode, self.wake_at = "sleeping", now()
                self.rt["fresh_on_wake"] = not switched or restart_requested
                self.rt["kb_sleep_handoff"] = self.rt["fresh_on_wake"]
                self.save()
                return
            if switched and not restart_requested:
                # Preserve the session on the plan when no runner reload was requested.
                self.principal.send("RESUMED on the Claude plan. Check STATE.md and any detached workers, then continue.")
                return
            log(f"handoff complete at ctx={self.ctx_tokens}")
            notify("log", f"↻ Principal gen {self.rt['generation']} handed off at ≈{self.ctx_tokens:,} context tokens; successor starting.")
            if restart_requested:
                self.restart(fresh=True)
                return  # refused: the old session was told why and is working on it
            self.principal.close()
            self.start_principal(fresh=True)
            return
        if self.bg_tasks:
            # It ended a turn while its own subagents still run. Turns are meant to be long work
            # blocks, so push back once; if it ends again, just wait: the CLI starts a turn by
            # itself when a background task finishes.
            if not self.bg_nudged:
                self.bg_nudged = True
                self.mode, self.wake_at = "working", None
                log(f"turn ended with {len(self.bg_tasks)} subagents running; nudging")
                self.principal.send(
                    f"RUNNER — you ended your turn while {len(self.bg_tasks)} of your subagents are still running "
                    f"({'; '.join(self.bg_tasks)[:300]}). Do not end turns to wait for subagents: a turn is a 1-3 hour "
                    "work block. Do other useful work now, or wait for them inside this turn, then verify and "
                    "integrate their output. Next time launch agents you must wait for as foreground Agent calls.")
            else:
                # Keep the existing task-wait watchdog, ignoring any requested sleep.
                self.mode, self.wake_at = "sleeping", now() + timedelta(minutes=P["default_sleep_minutes"])
                log(f"waiting on {len(self.bg_tasks)} subagents (sleep until a task wakes it or {iso(self.wake_at)})")
            self.save()
            return
        self.bg_nudged = False
        # Guard against a hot loop of near-empty turns: after a few in a row, rest instead.
        steps = ev.get("num_turns") or 0
        self.short_turns = self.short_turns + 1 if steps <= 2 else 0
        if not wake_at and self.short_turns >= P["idle_continue_limit"]:
            wake_at = now() + timedelta(minutes=P["default_sleep_minutes"])
            log(f"{self.short_turns} near-empty turns in a row; resting until {iso(wake_at)}")
            self.short_turns = 0
        handoff_turn, self.sleep_handoff_sent = self.sleep_handoff_sent, False
        long_sleep = bool(wake_at and wake_at - now() > FRESH_AFTER_SLEEP)
        if long_sleep and not handoff_turn:
            self.post_report(text, next_start(wake_at))
            self.sleep_handoff_sent = True
            self.mode, self.wake_at = "working", None
            log(f"long sleep requested (until {iso(wake_at)}): asking for a STATE.md handoff first")
            self.principal.send(SLEEP_HANDOFF_PROMPT.format(when=fmt_local(wake_at, date=True)))
            self.save()
            return
        sleep_active = kb_sleep.active_sleep(STATE)
        if not wake_at and sleep_active:
            wake_at = now()  # an owner turn ended, but KB sleep still holds the next CONTINUE
        self.mode, self.wake_at = ("sleeping", wake_at) if wake_at else ("working", None)
        self.rt["fresh_on_wake"] = long_sleep
        if handoff_turn:
            self.feed.line(f"-# \U0001f4a4 Handoff written. {next_start(self.wake_at)}"
                           + (" (fresh session)" if long_sleep else ""))
        else:
            self.post_report(text, next_start(self.wake_at))
        if RESTART.exists() and not sleep_active and not self.restart():
            return  # refused: the principal was told why and is working on it
        self.record_good()
        if self.wake_at:
            log(f"sleeping until {iso(self.wake_at)}")
            if not sleep_active:
                self.maybe_kb_sleep(check_now=True)
        else:
            self.refresh_effort()
            self.principal.send(continue_prompt(self.rt["turn"]))
        self.save()

    def record_good(self) -> None:
        if getattr(self, "good_recorded", False):
            return
        self.good_recorded = True
        try:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                                  encoding="utf-8", errors="replace", creationflags=NO_WINDOW).stdout.strip()
            dirty = subprocess.run(["git", "status", "--porcelain", "--", "autarch"], cwd=ROOT,
                                   capture_output=True, encoding="utf-8", errors="replace",
                                   creationflags=NO_WINDOW).stdout.strip()
        except Exception as e:
            log(f"could not record last good version: {e}")
            return
        if head and not dirty:
            save_state(LAST_GOOD, {"commit": head, "at": iso()})

    def post_report(self, text: str, schedule: str) -> None:
        """The principal's closing message is its session report: post it to #executive-log."""
        report = feed.NEXT_LINE.sub("", text).strip()
        started, self.turn_started = self.turn_started, None
        if not report:
            return
        mins = round((time.time() - started) / 60) if started else 0
        took = f"{mins // 60}h {mins % 60:02d}m" if mins >= 60 else f"{max(mins, 1)} min"
        self.rt["session"] += 1
        self.feed.post("log", f"**Session {self.rt['session']}** \u00b7 {took}\n{report}\n{schedule}")

    def pause_for_error(self, text: str) -> None:
        auth = bool(AUTH_RE.search(text))
        minutes = 10 if auth else P["usage_limit_backoff_minutes"]
        m = re.search(r"\|(\d{10})", text)  # "limit reached|<epoch>"
        if m and not auth:
            reset = datetime.fromtimestamp(int(m.group(1)), timezone.utc)
            minutes = max(5, int((reset - now()).total_seconds() // 60) + 2)
        log(f"pausing {minutes}m: {text[:200]!r}")
        if self.rt.get("last_alert") != text[:80]:
            notify("chat" if auth else "log",
                   ("⚠️ The principal can't sign in to Claude — please run `claude /login` on the laptop. Retrying every 10 min."
                    if auth else f"⏸ Usage limit hit; resuming the same principal in ~{minutes} min.") + f"\n-# {text[:200]}")
            self.rt["last_alert"] = text[:80]
        self.principal.close(wait=30)
        self.principal = None
        self.feed.reset_agents()
        self.mode, self.wake_at = "paused", now() + timedelta(minutes=minutes)
        self.save()

    def restart(self, *, fresh: bool = False) -> bool:
        """Hand over to a new runner, normally keeping the same principal session.

        Self-changes are checked first (autarch/selftest.py); if the new runner does not come up,
        the runner code is rolled back to the last commit that booted and worked."""
        why = RESTART.read_text(encoding="utf-8").strip()[:200]
        RESTART.unlink(missing_ok=True)
        try:
            check = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "autarch" / "selftest.py"), "--require-clean"],
                                   cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace",
                                   timeout=300, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired as exc:
            failure, out = f"timed out after {exc.timeout} seconds", ""
        else:
            failure = "failed" if check.returncode != 0 else None
            out = (check.stdout + check.stderr).strip()[-1500:] if failure else ""
        if failure:
            log(f"restart refused: selftest {failure}" + (f": {out[:300]!r}" if out else ""))
            self.feed.line(f"-# \u26d4 Restart refused: the runner's self-check {failure}, so the new code was not loaded.")
            if self.principal:
                self.refresh_effort()
                self.principal.send("RUNNER — your restart request was refused because `python autarch/selftest.py` "
                                    f"{failure}. The old code keeps running. Fix and commit, then request again."
                                    + (f"\n{out}" if out else ""))
                self.mode, self.wake_at = "working", None  # that message starts a new turn
                self.save()
            return False
        sleeping = not fresh and self.mode == "sleeping" and self.wake_at
        self.rt["resume_sleep_until"] = iso(self.wake_at) if sleeping else None
        log(f"restarting runner {'while sleeping' if sleeping else 'at turn boundary'}: {why!r}")
        self.principal.close()
        self.principal = None
        kill_stale_principals("runner restart: clean up remaining Claude processes")
        if fresh:
            # Startup sees no session to resume and increments the generation itself.
            self.rt["session_id"] = None
        self.mode = "restarting"
        self.save(restart_handoff="direct-child")
        time.sleep(8)  # let the Discord feed flush
        if not self.launch_successor():
            good = read_json(LAST_GOOD, {}).get("commit")
            if good:
                log(f"new runner did not come up; rolling runner code back to {good}")
                subprocess.run(["git", "checkout", good, "--", "autarch"], cwd=ROOT, capture_output=True,
                               creationflags=NO_WINDOW)
                notify("chat", f"\u26a0\ufe0f A self-update of Autarch's runner failed to start, so its code was rolled back "
                               f"to the last working version ({good[:8]}). The failed change is still in git history.")
                release_lock()  # older rollback code expects the predecessor to release the lock
                self.launch_successor()
        raise SystemExit(0)

    def launch_successor(self, wait_seconds: int = 90) -> bool:
        """Start a new runner and wait until it reports in; kill it if it never does."""
        args = [sys.executable, "-u", str(HERE / "run.py")]
        env = dict(os.environ, **{RESTART_FROM: str(os.getpid())})
        try:
            with ((STATE / "runner.out.log").open("a", encoding="utf-8") as out,
                  (STATE / "runner.err.log").open("a", encoding="utf-8") as err):
                child = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=err,
                                         creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        except OSError as e:
            log(f"could not launch restart successor ({type(e).__name__})")
            return False
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if STOP.exists():
                return True  # the new runner declines to start under STOP; that is not a failed update
            rt = read_json(RUNTIME, {})
            if rt.get("pid") == child.pid and rt.get("mode") in ("working", "sleeping", "stopped"):
                return True
            if child.poll() is not None:
                return False
            time.sleep(3)
        # Only clean up the process we spawned, never an arbitrary PID from the lock.
        if child.poll() is None:
            subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
            child.wait(timeout=10)
        return False

    def shutdown(self, why: str, linger: bool = True) -> None:
        """Stop the principal. The runner stays up reading Discord (so /start works from a phone)
        unless linger is False."""
        log(f"shutdown: {why}")
        if self.principal:
            self.principal.close()
            self.principal = None
            self.feed.reset_agents()
        self.mode, self.wake_at = "stopped", None
        if linger and not STOP.exists():  # STOP is the latch: stay off until /start or start.ps1 -Clear
            STOP.write_text(f"{why} at {iso()}\n", encoding="utf-8")
        self.save()
        notify("log", f"■ Autarch stopped ({why})." + (" Type /start in #executive-chat to turn it back on."
                                                       if linger else ""))
        if not linger:
            raise SystemExit(0)

    # ---- main loop
    def run(self) -> None:
        if STOP.exists():
            log("STOP present; not starting")
            return
        kill_stale_principals("startup: previous runner's principal still alive")
        remaining, unknown = procs.scan(HERE, "principal", watch=(self.rt.get("principal_pid"),))
        if remaining:
            log(f"another principal is alive (pid {next(iter(remaining))}); exiting")
            return
        if unknown:
            log(f"principal identity unreadable (pid {min(unknown)}); exiting")
            return
        self.feed.sweep_workflows()
        notify("log", f"▶ Autarch runner up (principal: {P['model']}, effort {self.effort}).")
        def parse(ts):
            try:
                return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                return None

        fresh = not self.rt.get("session_id")
        prev_mode = self.rt.get("mode")
        # A crash or kill mid-sleep (not just a requested restart) must keep the sleep too.
        until = self.rt.pop("resume_sleep_until", None) or (self.rt.get("wake_at") if prev_mode == "sleeping" else None)
        wake = parse(until)
        # Was the prompt cache still warm? Resuming a big session after the cache expired means
        # rereading the whole context (Kevin, 2026-12-06: "the last thing i want is any agent
        # rereading its entire content after the cache is dumped"). Unknown counts as cold.
        last_active = parse(self.rt.get("heartbeat")) if prev_mode in ("working", "restarting") \
            else parse(self.rt.get("last_turn_ok_at"))
        cold = last_active is None or now() - last_active > FRESH_AFTER_SLEEP
        # An offline CLI launch may have been reserving the window when this runner started.
        with scheduler.locked(STATE):
            sleep_active = kb_sleep.active_sleep(STATE)
        if wake and not fresh and wake > now():
            self.start_principal(fresh=False, quiet=True)
            self.mode, self.wake_at = "sleeping", wake
            if cold:
                self.rt["fresh_on_wake"] = True
            self.save()
            log(f"still sleeping until {until} after restart")
        else:
            if not fresh and (cold or self.rt.pop("fresh_on_wake", False)):
                log(f"prompt cache is cold (last activity {iso(last_active) if last_active else 'unknown'}): "
                    "starting a fresh session from STATE.md instead of resuming")
                notify("log", "↻ Starting a fresh session from STATE.md (the previous one went cold).")
                fresh = True
            self.rt.pop("fresh_on_wake", None)
            if sleep_active:
                self.mode, self.wake_at = "paused", now()
                self.rt["fresh_on_wake"] = fresh
                self.save()
            else:
                self.start_principal(fresh=fresh)
        crashes: list[float] = []
        last_save = 0.0
        next_housekeeping = 0.0
        next_workflows_sweep = time.time() + 300
        next_tidy = time.time() + 900
        next_browser_handoff = 0.0
        browser_deferrals: dict[str, str] = {}
        low_disk_warned = 0.0
        stop_deadline = None
        while True:
            self.poll_owner()
            if self.mode == "stopped":
                if not STOP.exists():
                    log("STOP cleared; starting the principal again")
                    notify("log", "▶ Autarch turned back on.")
                    self.start_principal(fresh=not self.rt.get("session_id"))
                else:
                    time.sleep(2)
                    continue
            if STOP.exists() and self.mode != "stopped":
                if self.principal and self.principal.alive() and self.mode == "working":
                    if not self.stop_sent:
                        self.stop_sent = True
                        self.principal.send(STOP_PROMPT)
                        stop_deadline = time.time() + 900
                    elif time.time() > stop_deadline:
                        self.shutdown("STOP (principal did not checkpoint within 15 min)")
                else:
                    self.shutdown("STOP")
            if not STOP.exists() and time.monotonic() >= next_browser_handoff:
                try:
                    delay = 3 if process_browser_handoffs(browser_deferrals) else 30
                    next_browser_handoff = time.monotonic() + delay
                except Exception as e:
                    next_browser_handoff = time.monotonic() + 30
                    log(f"browser handoff polling failed ({type(e).__name__})")
            due = [] if STOP.exists() else self.due_reminders()
            if (self.mode == "sleeping" and RESTART.exists() and not self.bg_tasks and not self.pending_owner
                    and not due and not kb_sleep.active_sleep(STATE)):
                self.restart(fresh=self.rt.pop("kb_sleep_handoff", False))
            self.wake_if_needed(due)
            self.flush_owner()
            self.flush_operator()
            self.flush_reminders(due)
            if self.principal:
                try:
                    ev = self.principal.events.get(timeout=2)
                except queue.Empty:
                    ev = None
                if ev:
                    kind = self.handle_event(ev)
                    if not (self.principal.auth == "api" and billing_event(ev)):
                        self.feed.event(ev)
                    if kind == "result":
                        self.on_result(ev)
                    elif kind == "exit":
                        err = "\n".join(self.principal.stderr_tail[-5:])
                        log(f"principal exited rc={self.principal.proc.poll()} stderr={err[:300]!r}")
                        if self.mode == "stopped":
                            self.principal = None
                            continue
                        if self.principal.auth == "api":
                            billing = self.principal.billing_failed or self.principal.stderr_billing_failed
                            if billing or self.principal.api_began is not None:
                                why = self.meter_api_turn({}, billing)
                                self.turn_started = None
                                if STOP.exists():
                                    self.shutdown("STOP")
                                else:
                                    self.switch_to_plan(why, quiet=False)
                                continue
                        self.principal.close(wait=0)
                        crashes = [c for c in crashes if c > time.time() - 600] + [time.time()]
                        self.principal = None
                        self.feed.reset_agents()
                        if AUTH_RE.search(err):
                            self.mode = "paused"
                            self.wake_at = now() + timedelta(minutes=10)
                            notify("chat", "⚠️ The principal can't sign in to Claude — please run `claude /login` on the laptop.")
                        else:
                            self.mode = "paused"
                            self.wake_at = now() + timedelta(minutes=15 if len(crashes) >= 3 else 1)
            else:
                time.sleep(2)
            if not STOP.exists():
                self.maybe_kb_sleep()
            if time.time() > next_workflows_sweep:
                next_workflows_sweep = time.time() + 300
                self.feed.sweep_workflows()
            if time.time() > next_tidy:
                next_tidy = time.time() + 900
                try:
                    n = tidy_browser()
                    if n:
                        log(f"closed {n} leftover browser tab(s)")
                except Exception as e:
                    log(f"browser tidy failed: {e}")
            if time.time() > next_housekeeping:
                next_housekeeping = time.time() + 6 * 3600
                try:
                    import housekeeping
                    report = housekeeping.run()
                    log(housekeeping.summary(report))
                    if housekeeping.low_disk(report) and time.time() - low_disk_warned > 86400:
                        low_disk_warned = time.time()
                        notify("chat", f"\u26a0\ufe0f Low disk space: {report['free_bytes'] / 1024 ** 3:.1f} GiB free "
                                       "(floor 10 GiB). Autarch cleaned its own files; the rest is outside its reach.")
                except Exception as e:
                    log(f"housekeeping failed: {e}")
            if time.time() - last_save > 30:
                self.save()
                last_save = time.time()


def acquire_lock() -> bool:
    try:
        with procs.startup_gate(HERE) as allowed:
            if not allowed:
                log("runner startup check busy; exiting")
                return False
            if STOP.exists():
                log("STOP present; not starting")
                return False
            held, rt = procs.read_state(LOCK), procs.read_state(RUNTIME)
            if held is None:
                log("runner lock unreadable; exiting")
                return False
            rt = rt or {}
            own = os.getpid()
            runners, unknown = procs.scan(HERE, "runner", watch=(held.get("pid"), rt.get("pid")), exclude=(own,))
            age = procs.heartbeat_age(rt, now=now())
            predecessor = procs.process_id(rt.get("pid"))
            # A deliberate restart has already closed the principal and published its handoff.
            # Old runners signal this by deleting their lock before calling start.ps1. New ones
            # retain the lock and authorize only their direct child to replace it.
            legacy_handoff = not held and "restart_handoff" not in rt
            direct_child = (predecessor and (not held or held.get("pid") == predecessor)
                            and os.getppid() == predecessor and os.environ.get(RESTART_FROM) == str(predecessor))
            if (predecessor in runners and rt.get("mode") == "restarting" and rt.get("principal_pid") is None
                    and age is not None and 0 <= age < procs.HANDOFF_WINDOW
                    and (legacy_handoff or direct_child)):
                runners.pop(predecessor)
            if runners:
                log(f"another runner is alive (pid {next(iter(runners))}); exiting")
                return False
            if unknown:
                log(f"runner identity unreadable (pid {min(unknown)}); exiting")
                return False
            write_json(LOCK, {"pid": own, "at": iso()})
            return True
    except OSError as e:
        log(f"runner startup check failed ({type(e).__name__}); exiting")
        return False


def release_lock() -> None:
    with procs.startup_gate(HERE) as allowed:
        held = procs.read_state(LOCK)
        if allowed and held and held.get("pid") == os.getpid():
            LOCK.unlink(missing_ok=True)


def main() -> int:
    if not acquire_lock():
        return 1
    try:
        Runner().run()
    finally:
        release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
