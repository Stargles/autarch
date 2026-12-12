"""Check Autarch's own code before a restart loads it.

  python autarch/selftest.py

Compiles the Autarch code and runs a scratch copy with Discord and the principal faked.
The copy must boot, complete a turn, report it, and go to sleep. The runner also passes
`--require-clean` before loading an update, so every live update is committed and reversible.

Autarch may change this file too (Kevin, 2026-12-06). Check behaviour that must survive any
change (boots, finishes a turn, reports, honours a sleep), not incidental details; when a
change deliberately alters something checked here, update the check in the same commit.
"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "autarch"

FAKE_CLAUDE = textwrap.dedent('''
    import sys, json, os
    sid = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else "selftest-" + str(os.getpid())
    def out(o): sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    for line in sys.stdin:
        prompt = json.loads(line)["message"]["content"]
        directive = "sleep 45m"
        if "offline effort check" in prompt:
            directive = "continue effort=max"
        elif "CONTINUE (turn 4," in prompt:
            directive = "sleep 45m effort=max"
        elif "CONTINUE (turn 5," in prompt:
            directive = "sleep 45m effort=xhigh"
        elif "CONTINUE (turn 6," in prompt:
            directive = "sleep 90m effort=high"
        elif prompt.startswith("SLEEP HANDOFF"):
            directive = "sleep 90m"
        used = [10]
        if os.path.exists("ctx-test.flag"):  # context grows past both reminder thresholds, then it hands off
            os.remove("ctx-test.flag")
            directive, used = "handoff", [350000, 410000, 420000, 505000]
        out({"type": "system", "subtype": "init", "session_id": sid})
        for n in used:
            out({"type": "assistant", "parent_tool_use_id": None, "message": {"model": "claude-opus-5-5",
                 "content": [{"type": "thinking", "thinking": "checking"}, {"type": "text", "text": "Did the work."}],
                 "usage": {"input_tokens": n}}})
        out({"type": "result", "subtype": "success", "is_error": False,
             "result": "Did a block of work.\\nNEXT: " + directive, "num_turns": 12, "session_id": sid})
''')

DRIVER = textwrap.dedent('''
    import sys, os, time, subprocess, pathlib, json
    from datetime import datetime, timedelta
    work = pathlib.Path(sys.argv[1]); fake = sys.argv[2]
    os.chdir(work); sys.path.insert(0, str(work / "autarch"))
    import run, discord, housekeeping, remind
    state = work / "autarch" / "state"
    assert run.STATE == remind.STATE == state, "offline runner or reminder CLI points outside scratch state"
    clock = datetime.fromisoformat("2026-12-06T23:21:00+00:00")
    run.now = lambda: clock
    housekeeping.run = lambda: {}
    housekeeping.tidy_browser = lambda **kw: 0
    posted = []
    discord.post = lambda role, text: posted.append((role, text)) or ["1"]
    discord.post_to = lambda ch, text: ["1"]
    discord.new_thread = lambda role, title, text, **kw: ("T1", ["T1"])
    discord.edit_thread = lambda ch, **k: None
    discord.edit_message = lambda ch, m, t: None
    discord.active_forum_threads = lambda role: []
    discord.recently_archived_threads = lambda role, since: []
    discord.owner_messages_since = lambda cursor, threads=None, **kw: ([], cursor)
    _Popen = subprocess.Popen
    children = []
    launches = []
    def fake_popen(args, **kw):
        if args[0] == "claude":
            launches.append((args[args.index("--effort") + 1],
                             args[args.index("--resume") + 1] if "--resume" in args else None))
            proc = _Popen([sys.executable, fake] + list(args[1:]), **kw)
            children.append(proc)
            return proc
        if args[0] == "git":
            return _Popen(args, **kw)  # read-only queries
        raise RuntimeError("selftest: unexpected process launch %r" % (args,))
    run.subprocess.Popen = fake_popen
    sent = []
    _send = run.Principal.send
    run.Principal.send = lambda self, text: sent.append(text) or _send(self, text)
    run.procs.scan = lambda *args, **kwargs: ({}, set())
    run.CFG["discord"]["poll_seconds"] = 0
    # The KB sleep fixture exercises dispatch separately, with a controlled checkout and worker pool.
    run.CFG["kb_sleep"] = {"enabled": False}
    run.P["effort"] = "high"  # The scenario must change effort even if the live default changes.
    R = run.Runner()
    poll_owner = R.poll_owner
    deadline = time.monotonic() + 80
    stage = 0
    sid = None

    class ChecksPassed(Exception):
        pass

    def check_at_loop_boundary():
        global clock, deadline, stage, sid
        # Observe complete runner iterations, including its own idle waits.
        # Stop on this thread, before closing the fake principal's stdin.
        poll_owner()
        try:
            log = (state / "run.log").read_text(encoding="utf-8")
        except FileNotFoundError:
            log = ""
        messages = tuple(posted)  # Discord's feed thread posts asynchronously.
        if stage == 0:
            checks = {
                "first turn completed": "turn 1 done" in log,
                "runner entered sleep": R.mode == "sleeping" and "sleeping until" in log,
                "first session report posted with next start": any(
                    r == "log" and "Session 1" in t and "Next start:" in t for r, t in messages),
                "first chat response posted": any(r == "chat" and "Did the work." in t for r, t in messages),
            }
        elif stage == 1:
            checks = {
                "reminder woke runner for turn 2": "turn 2 done" in log,
                "runner returned to sleep": R.mode == "sleeping",
                "exactly one reminder delivered": log.count("reminder delivered:") == 1,
                "reminder posted to chat": any(r == "chat" and "offline wake check" in t for r, t in messages),
            }
        elif stage == 2:
            checks = {
                "continue sent to resumed process": "turn 4 done" in log and R.mode == "sleeping",
                "effort appears in resume log": any("principal gen 1 resumed" in t and t.endswith("effort=max")
                                                    for t in log.splitlines()),
                "effort appears in chat divider": any(r == "chat" and "effort max" in t for r, t in messages),
            }
        elif stage == 3:
            checks = {"short sleep scheduled at new effort": "turn 5 done" in log and R.mode == "sleeping"}
        elif stage == 4:
            checks = {
                "long sleep requested after the short wake": "turn 6 done" in log,
                "long sleep handoff completed by current process": "turn 7 done" in log and R.mode == "sleeping",
            }
        elif stage == 5:
            checks = {
                "long sleep woke fresh": "waking from a long sleep" in log and R.rt["generation"] == 2,
                "fresh turn completed": R.rt["turn"] == 1 and R.mode == "sleeping",
            }
        else:
            notes = [t for t in sent if t.startswith("Context note")]
            checks = {
                "NEXT: handoff started a fresh principal": R.rt["generation"] == 3 and R.rt["turn"] == 1
                and R.mode == "sleeping",
                "each reminder sent exactly once": notes == [run.handoff_reminder_text(400000),
                                                              run.handoff_reminder_text(500000)],
                "handoff noted in the log channel": any(r == "log" and "handed off" in t for r, t in messages),
            }
        missing = [name for name, passed in checks.items() if not passed]
        if not missing:
            if stage == 0:
                # Schedule via the real CLI after sleep. Only its clock is backdated.
                sid = R.rt["session_id"]
                assert sid and launches == [(run.P["effort"], None)], launches
                remind.utc_now = lambda: clock - timedelta(minutes=2)
                assert remind.main(["--state-dir", str(state), "add", "+1m", "offline wake check"]) == 0, (
                    "could not add offline wake reminder"
                )
            elif stage == 1:
                assert launches == [(run.P["effort"], None)], "omitting effort restarted the principal"
                assert remind.main(["--state-dir", str(state), "add", "+1m", "offline effort check"]) == 0
            elif stage == 2:
                assert launches == [(run.P["effort"], None), ("max", sid)], launches
                assert children[0].poll() is not None, "the replaced principal was not closed"
                assert run.read_json(run.RUNTIME, {})["effort"] == "max"
                clock = R.wake_at
            elif stage == 3:
                assert len(launches) == 2, "replaced a sleeping principal before it woke"
                assert run.read_json(run.RUNTIME, {})["effort"] == "xhigh"
                clock = R.wake_at
            elif stage == 4:
                assert launches[2:] == [("xhigh", sid)], launches
                assert run.read_json(run.RUNTIME, {})["effort"] == "high", "handoff lost the chosen effort"
                clock = R.wake_at
            elif stage == 5:
                assert launches[3:] == [("high", None)], launches
                clock = R.wake_at
                (work / "ctx-test.flag").write_text("x", encoding="utf-8")
            else:
                assert launches[4:] == [("high", None)], launches
                assert "handoff_reminders_sent" not in R.rt, "a fresh successor kept the old reminder state"
                notes = [t for t in sent if t.startswith("Context note")]
                assert "about 400k tokens" in notes[0] and "550k" in notes[0] and "about 500k tokens" in notes[1]
                raise ChecksPassed
            stage += 1
            deadline = time.monotonic() + 80
        elif time.monotonic() >= deadline:
            raise AssertionError(", ".join(missing) + f" (mode={R.mode})")

    R.poll_owner = check_at_loop_boundary
    try:
        R.run()
        raise AssertionError("runner exited before completing offline checks")
    except ChecksPassed:
        pass
    finally:
        for proc in children:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
''')


def check_health_processes() -> bool:
    import health

    pids = {1: "codex.exe", 2: "codex.exe", 3: "excel.exe"}
    desktop = r'{"ProcessId":1,"ExecutablePath":"C:\\Program Files\\WindowsApps\\OpenAI.Codex_test\\codex.exe"}'
    expected = [(2, "codex.exe"), (3, "excel.exe")]
    with patch.object(health, "capture", return_value=desktop):
        excludes_desktop = list(health.leftover_processes(pids)) == expected
    with patch.object(health, "capture", side_effect=subprocess.TimeoutExpired("powershell.exe", 3)):
        falls_back = list(health.leftover_processes(pids)) == sorted(pids.items())
    return excludes_desktop and falls_back


def check_runner_guard(tmp: Path) -> None:
    import health
    import process_guard as procs
    import run

    loader = importlib.machinery.SourceFileLoader("watchdog_selftest", str(HERE / "watchdog.pyw"))
    watchdog = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(watchdog)
    lock, runtime, stop = (tmp / name for name in ("run.lock", "runtime.json", "STOP"))
    other = 1000001
    process = procs.Process(other, 1000002, "python.exe")
    argv = ["python.exe", "-u", str(HERE / "run.py")]
    rt = {"mode": "working", "pid": other, "heartbeat": "2026-12-07T01:13:00Z"}
    lock.write_text(f'{{"pid": {other}}}', encoding="utf-8")
    gate = lambda *args, **kwargs: nullcontext(True)
    with (patch.object(watchdog, "LOCK", lock), patch.object(watchdog, "RUNTIME", runtime),
          patch.object(watchdog, "STOP", stop), patch.object(watchdog, "STATE", tmp),
          patch.object(watchdog, "read_state", side_effect=lambda p: {lock: {"pid": other}, runtime: rt}[p]),
          patch.object(watchdog, "log") as log, patch.object(watchdog, "tell") as tell,
          patch.object(watchdog, "start_runner", return_value=1000003) as start,
          patch.object(watchdog, "startup_gate", gate), patch.object(procs, "psutil", None),
          patch.object(procs, "snapshot", return_value={other: process}) as snapshot,
          patch.object(procs, "alive", return_value=True) as alive,
          patch.object(watchdog, "heartbeat_age", return_value=3600) as age,
          patch.object(procs, "cim_arguments", side_effect=subprocess.TimeoutExpired("CIM", 3)) as cim):
        watchdog.tick()
        assert cim.call_count == 2 and not start.called and not tell.called, "CIM timeout allowed a duplicate"
        assert str(other) in log.call_args.args[0] and "unreadable" in log.call_args.args[0]
        cim.reset_mock()
        snapshot.reset_mock()
        alive.return_value = None
        age.return_value = 20
        watchdog.tick()
        assert not snapshot.called and not cim.called and not start.called, "fresh heartbeat did not veto restart"
        age.return_value = 3600
        alive.return_value = False
        snapshot.return_value = {}
        watchdog.tick()
        start.assert_called_once_with()
        tell.assert_called_once()
        assert lock.exists(), "watchdog deleted the runner-owned lock"

    at = datetime.fromisoformat("2026-12-07T01:13:30+00:00")
    with (patch.object(run, "LOCK", lock), patch.object(run, "RUNTIME", runtime), patch.object(run, "STOP", stop),
          patch.object(run, "now", return_value=at), patch.object(run, "log") as log,
          patch.object(run, "Runner") as runner, patch.object(run, "write_json") as write,
          patch.object(procs, "startup_gate", gate), patch.object(procs, "alive", return_value=True),
          patch.object(procs, "snapshot", return_value={other: process}),
          patch.object(procs, "arguments", return_value={other: argv}) as arguments):
        runtime.write_text('{"pid": 1}', encoding="utf-8")
        lock.unlink()  # No lock and no useful runtime record. The full scan must catch the live runner.
        assert run.main() == 1
        log.assert_called_with(f"another runner is alive (pid {other}); exiting")
        runner.assert_not_called()
        write.assert_not_called()
        arguments.return_value = {}
        assert not run.acquire_lock(), "unreadable live process allowed a startup"
        write.assert_not_called()
        arguments.return_value = {other: argv}
        # Compatibility with the already-running runner's restart.request protocol.
        runtime.write_text(f'{{"mode":"restarting","pid":{other},"heartbeat":"{rt["heartbeat"]}"}}', encoding="utf-8")
        assert run.acquire_lock(), "legacy deliberate handoff was refused"
        runtime.write_text(f'{{"mode":"restarting","pid":{other},"heartbeat":"{rt["heartbeat"]}",'
                           '"restart_handoff":"direct-child"}', encoding="utf-8")
        assert not run.acquire_lock(), "a missing lock turned a new handoff into a legacy one"
        lock.write_text(f'{{"pid": {other}}}', encoding="utf-8")
        assert not run.acquire_lock(), "an unrelated start was allowed to take over the handoff"
        with patch.object(run.os, "getppid", return_value=other), patch.dict(os.environ, AUTARCH_RESTART_FROM=str(other)):
            assert run.acquire_lock(), "authorized restart child could not claim the lock"

    successor = 1000003
    child = Mock(pid=successor)
    with (patch.object(run, "STATE", tmp), patch.object(run, "STOP", stop),
          patch.object(run, "read_json", return_value={"pid": successor, "mode": "sleeping"}),
          patch.object(run.subprocess, "Popen", return_value=child) as launch,
          patch.object(run.subprocess, "run") as command):
        assert run.Runner.launch_successor(None), "direct child could not acknowledge the handoff"
        assert launch.call_args.args[0][1:] == ["-u", str(HERE / "run.py")]
        assert launch.call_args.kwargs["env"][run.RESTART_FROM] == str(os.getpid())
        command.assert_not_called()

    orphan, protected, desktop = 1000004, 1000005, 1000006
    table = {orphan: procs.Process(orphan, 1000007, "claude.exe"),
             protected: procs.Process(protected, other, "claude.exe"),
             desktop: procs.Process(desktop, other, "codex.exe")}
    principal_argv = ["claude.exe", "-p", "--append-system-prompt-file", str(HERE / "PRINCIPAL.md")]
    live = {other, orphan, protected, desktop}
    kills = []

    def fake_kill(args, **kwargs):
        assert args[0] == "taskkill"
        pid = int(args[2])
        live.remove(pid)
        kills.append(pid)

    with (patch.object(procs, "snapshot", return_value=table), patch.object(procs, "alive", side_effect=live.__contains__),
          patch.object(procs, "arguments", return_value={pid: principal_argv for pid in table}),
          patch.object(run, "log"), patch.object(run.subprocess, "run", side_effect=fake_kill)):
        assert run.kill_stale_principals("selftest") == 1 and kills == [orphan], "sweep did not protect the live parent"

    findings = []
    with patch.object(health, "scan", return_value=({orphan: None, protected: None}, set())):
        health.autarch_processes(lambda *args: findings.append(args), [])
    assert findings == [(0, f"Two runners alive (PIDs {orphan}, {protected})"),
                        (0, f"Two principals alive (PIDs {orphan}, {protected})")]


def check_effort(tmp: Path) -> None:
    import run

    at = datetime.fromisoformat("2026-12-06T23:21:00+00:00")
    relative = at + timedelta(minutes=90)
    absolute = datetime.fromisoformat("2026-12-07T02:00:00+00:00")
    with patch.object(run, "log") as log:
        assert run.parse_next("Report.\nNEXT: continue effort=max", at) == ("continue", None, "max")
        assert run.parse_next("NEXT: sleep 90m effort=xhigh", at) == ("sleep", relative, "xhigh")
        assert run.parse_next("NEXT: sleep until 9:00 PM ET effort=high", at) == ("sleep", absolute, "high")
        assert run.parse_next("NEXT: continue effort=max\nNEXT: sleep 90m", at) == ("sleep", relative, None)
        log.assert_not_called()
        invalid_values = ("low", "medium", "ultra", "", "max_", "max*", "max extra")
        for invalid in invalid_values:
            assert run.parse_next(f"NEXT: sleep 90m effort={invalid}", at) == ("sleep", relative, None)
        assert log.call_count == len(invalid_values) and all("warning" in c.args[0] for c in log.call_args_list)

    state = tmp / "effort-test"
    with (patch.object(run, "STATE", state), patch.object(run, "RUNTIME", state / "runtime.json"),
          patch.object(run.feed, "Feed")):
        runner = run.Runner()
        assert runner.effort == run.P["effort"]
        runner.save(effort="xhigh")
        assert run.Runner().effort == "xhigh", "runner reload lost the selected effort"


def check_reminders(tmp: Path) -> None:
    import remind
    import run
    import wait

    stamp = datetime.fromisoformat
    at = stamp("2026-12-06T23:10Z")
    cases = {
        "2026-12-07T19:00Z": "2026-12-07T19:00Z",
        "+90m": "2026-12-07T00:40Z",
        "+2h": "2026-12-07T01:10Z",
        "+1d": "2026-12-07T23:10Z",
        "Dec 7 2:00 PM": "2026-12-07T19:00Z",
        "Jan 6 2:00 PM": "2027-01-06T19:00Z",
        "Dec 6 2:00 PM": "2027-12-06T19:00Z",
        "Feb 29 2:00 PM": "2028-02-29T19:00Z",
        "2:00 PM": "2026-12-07T19:00Z",
        "tomorrow 9:30 AM": "2026-12-07T14:30Z",
    }
    for value, expected in cases.items():
        assert remind.parse_when(value, at) == stamp(expected), value
    assert remind.parse_when("1:30 AM", stamp("2026-11-01T05:35Z")) == stamp("2026-11-01T06:30Z")
    assert remind.parse_when("2:30 AM", stamp("2026-03-08T06:30Z")) == stamp("2026-03-09T06:30Z")
    assert remind.parse_when("Nov 1 1:30 AM", stamp("2026-11-01T05:35Z")) == stamp("2026-11-01T06:30Z")
    assert remind.parse_when("Mar 8 2:30 AM", stamp("2026-03-08T06:30Z")) == stamp("2027-03-08T07:30Z")
    for value, relative_to in (("+0m", at), ("Feb 30 2:00 PM", at), ("2026-12-01T00:00Z", at),
                               ("tomorrow 2:30 AM", stamp("2026-03-07T18:00Z"))):
        try:
            remind.parse_when(value, relative_to)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted past or nonexistent time {value}")

    for value, hours in (("3d", 72), ("12h", 12), ("daily", 24), ("weekly", 168)):
        assert remind.parse_every(value) == hours, value
    for value in ("0h", "-1d", "2m"):
        try:
            remind.parse_every(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid repeat interval {value}")

    state = tmp / "reminder-test"

    def cli(*args):
        out = io.StringIO()
        with redirect_stdout(out):
            assert remind.main(["--state-dir", str(state), *args]) == 0
        return out.getvalue()

    with patch.object(remind, "utc_now", return_value=at):
        later = cli("add", "+2h", "later").split()[1]
        added = cli("add", "+2m", "first")
        next_year = cli("add", "Jan 6 2:00 PM", "next year").split()[1]
    assert next(row["due_at"] for row in remind.read(state) if row["id"] == next_year) == "2027-01-06T19:00:00Z"
    cli("cancel", next_year)
    first = added.split()[1]
    assert "Dec 6, 6:12 PM EST" in added
    listing = cli("list")
    assert listing.index(first) < listing.index(later) and "6:12 PM EST" in listing
    assert first in cli("cancel", first) and first not in cli("list")
    cli("cancel", later)
    assert cli("list").strip() == "No pending reminders."

    # Isolate the runner and wait tool from live state, Discord and Claude.
    later = at + timedelta(minutes=3)
    with (patch.object(run, "STATE", state), patch.object(run, "RUNTIME", state / "runtime.json"),
          patch.object(run, "STOP", tmp / "STOP"), patch.object(run, "now", return_value=later),
          patch.object(run.feed, "Feed"), patch.object(run, "log") as log,
          patch.object(run, "notify"), patch.object(wait, "STATE", state),
          patch.object(wait, "ROOT", tmp), patch.object(wait, "utc_now", return_value=later),
          patch.object(wait, "workers", return_value={}), patch.object(sys, "argv", ["wait.py"])):
        for mode in ("working", "sleeping", "fresh sleep", "paused"):
            with patch.object(remind, "utc_now", return_value=at):
                rid = cli("add", "+2m", f"check {mode}").split()[1]
            runner = run.Runner()
            principal = Mock()
            principal.effort = runner.effort
            runner.mode = "sleeping" if mode == "fresh sleep" else mode
            runner.wake_at = None if mode == "working" else later + timedelta(hours=1)
            runner.rt["fresh_on_wake"] = mode == "fresh sleep"
            runner.principal = principal if mode != "paused" else None

            def start(**kwargs):
                runner.principal = principal
                runner.mode = "working"

            runner.start_principal = Mock(side_effect=start)
            if mode == "working":
                out = io.StringIO()
                with (patch.object(remind, "utc_now", return_value=later), redirect_stdout(out)):
                    assert wait.main() == 0
                assert "Reminder due: check working" in out.getvalue()
            due = runner.due_reminders()
            assert [row["id"] for row in due] == [rid]
            runner.wake_if_needed(due)
            runner.flush_reminders(due)
            assert runner.mode == "working" and runner.wake_at is None, mode
            assert runner.start_principal.call_count == int(mode in ("fresh sleep", "paused"))
            principal.send.assert_called_once()
            assert f"REMINDER (set Dec 6, 6:10 PM EST, late, due Dec 6, 6:12 PM EST): check {mode}" in principal.send.call_args.args[0]
            log.assert_any_call(f"reminder delivered: {rid} {principal.send.call_args.args[0]}")
            runner.feed.line.assert_called_with("-# " + principal.send.call_args.args[0])
            assert remind.wait_notice(state, later, later) == f"check {mode}"
            assert remind.wait_notice(state, later + timedelta(seconds=1), later + timedelta(seconds=1)) is None
            runner.flush_reminders(due)
            principal.send.assert_called_once()
            assert run.Runner().due_reminders() == []
            assert next(row for row in remind.read(state) if row["id"] == rid)["status"] == "delivered"
            later += timedelta(seconds=1)  # Distinguish the next wait from this one's dispatch.
            run.now.return_value = later

        with patch.object(remind, "utc_now", return_value=at):
            rid = cli("add", "+2m", "rejected send").split()[1]
        runner = run.Runner()
        runner.mode, runner.principal = "working", Mock()
        runner.principal.send.return_value = False
        runner.flush_reminders(runner.due_reminders())
        assert [row["id"] for row in runner.due_reminders()] == [rid]
        # A restart between claiming and finishing must not replay an uncertain send.
        assert remind.claim(state, rid, later)
        assert run.Runner().due_reminders() == []

        with patch.object(remind, "utc_now", return_value=at):
            rid = cli("add", "+2m", "repeat check", "--every", "3h").split()[1]
        first_due = at + timedelta(minutes=2)
        interval = timedelta(hours=3)
        later += timedelta(seconds=1)  # Exclude the earlier claim from the new wait.
        run.now.return_value = later
        runner.principal.send.reset_mock()
        runner.principal.send.return_value = True
        runner.flush_reminders(runner.due_reminders())
        runner.principal.send.assert_called_once()
        assert remind.wait_notice(state, later, later) == "repeat check"
        next_due = first_due + interval
        listing = cli("list")
        assert f"{rid}  Dec 6, 9:12 PM EST  repeat check  (every 3h)" in listing
        assert remind.due(state, next_due - timedelta(seconds=1)) == []
        assert [row["id"] for row in remind.due(state, next_due)] == [rid]

        # After missing several slots, a failed send retries the same occurrence.
        missed = next_due + 4 * interval
        run.now.return_value = missed
        runner.principal.send.return_value = False
        runner.flush_reminders(runner.due_reminders())
        due = runner.due_reminders()
        assert [(row["id"], stamp(row["due_at"])) for row in due] == [(rid, next_due)]

        runner.principal.send.reset_mock()
        runner.principal.send.return_value = True
        runner.flush_reminders(due)
        runner.flush_reminders(runner.due_reminders())
        runner.principal.send.assert_called_once()
        next_due = missed + interval
        assert remind.due(state, next_due - timedelta(seconds=1)) == []
        assert [row["id"] for row in remind.due(state, next_due)] == [rid]
        cli("cancel", rid)
        assert rid not in cli("list") and remind.due(state, next_due) == []

        # Cancelling after claim also stops the series, even if that send succeeds.
        with patch.object(remind, "utc_now", return_value=at):
            rid = cli("add", "+2m", "cancel during send", "--every", "daily").split()[1]
        assert remind.claim(state, rid, first_due)
        cli("cancel", rid)
        remind.finish(state, rid, first_due)
        assert rid not in cli("list") and remind.due(state, first_due + timedelta(days=1)) == []


def check_status(tmp: Path) -> None:
    import remind
    import run

    root = tmp / "status-test"
    state = root / "state"
    workers = state / "workers"
    workers.mkdir(parents=True)
    (root / "STATE.md").write_text("# Handoff\n\n## In flight\n" + "detail " * 800 + "\n## Older\n", encoding="utf-8")
    (workers / "live.json").write_text(json.dumps({"pid": os.getpid(), "title": "Live worker"}), encoding="utf-8")
    (workers / "dead.json").write_text(json.dumps({"pid": 0, "title": "Dead worker"}), encoding="utf-8")

    with (patch.object(run, "ROOT", root), patch.object(run, "STATE", state),
          patch.object(run, "RUNTIME", state / "runtime.json"), patch.object(run, "STOP", root / "STOP"),
          patch.object(run.feed, "Feed")):
        runner = run.Runner()
        assert "No reminders scheduled." in runner.status_text()

        at = datetime.fromisoformat("2026-12-07T18:30:00Z")
        rows = [dict(status="pending", due_at=remind.utc_stamp(at + timedelta(minutes=i)),
                     text=f"Review item {i}\n" + "detail " * 20) for i in range(9)]
        rows[0]["repeat_hours"] = remind.parse_every("3d")
        rows[1]["repeat_hours"] = remind.parse_every("1h")
        remind.save(state, [*reversed(rows), dict(rows[0], status="cancelled", text="Cancelled item")])

        status = runner.status_text()
        assert len(status) <= min(2000, run.discord.MAX)
        reminder_lines = [line for line in status.splitlines() if " PM ET — Review item " in line]
        assert len(reminder_lines) == 8
        assert reminder_lines[0].startswith("Dec 7, 1:30 PM ET — Review item 0 detail ")
        assert reminder_lines[0].endswith("… (every 3 days)") and reminder_lines[1].endswith("… (every 1 hour)")
        assert reminder_lines[-1].startswith("Dec 7, 1:37 PM ET — Review item 7 ")
        assert "Review item 8" not in status and "Cancelled item" not in status
        assert "Dead worker" not in status and "## Older" not in status
        assert status.index("Upcoming reminders") < status.index("Workers running: 1 — Live worker") < status.index("## In flight")

        (state / "reminders.json").write_text("{corrupt", encoding="utf-8")
        status = runner.status_text()
        assert "Could not read reminders.\nWorkers running: 1 — Live worker" in status


def check_headless_permissions(settings: dict, argv: list[str], *, principal: bool) -> None:
    base = json.loads((HERE / "principal-settings.json").read_text(encoding="utf-8"))
    permissions = settings["permissions"]
    allow, deny = set(permissions["allow"]), set(permissions["deny"])
    assert {"Bash(*)", "PowerShell(*)", "Read", "Edit", "Write", "MultiEdit", "Glob", "Grep"} <= allow
    assert {"Edit(STOP)", "Write(STOP)", "Bash(git push --force*)", "Bash(rm -rf /*)"} <= deny
    assert set(base["permissions"]["deny"]) <= deny
    assert {"PowerShell" + rule[4:] for rule in base["permissions"]["deny"]
            if rule.startswith("Bash(")} <= deny
    assert permissions["defaultMode"] == argv[argv.index("--permission-mode") + 1] == "default"
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    if principal:
        assert {"Agent", "Task", "Skill", "WebFetch", "WebSearch", "NotebookEdit"} <= allow
    else:
        assert {"WebSearch", "WebFetch"} <= allow
        assert not {"Agent", "Task"} & allow
        assert argv[argv.index("--disallowedTools") + 1:][:2] == ["Agent", "Task"]
        assert "WebSearch" not in argv and "WebFetch" not in argv
        assert "--include-partial-messages" in argv


def check_claude_api(tmp: Path) -> None:
    import claude_api as meter
    import worker
    from argparse import Namespace

    cfg = worker._config()["claude_api"]
    assert cfg["default"] == "sonnet"
    model = cfg["models"]["sonnet"]
    haiku = cfg["models"]["haiku"]
    prices = cfg["prices_per_mtok"]
    tokens = {"input_tokens": 10_000, "output_tokens": 2_000, "cache_read_input_tokens": 50_000,
              "cache_creation_input_tokens": 20_000}
    usage = dict(tokens, cache_creation={"ephemeral_5m_input_tokens": 15_000,
                                         "ephemeral_1h_input_tokens": 5_000})
    result = {"type": "result", "subtype": "success", "is_error": False, "usage": usage}
    assert meter.result_cost(result, model, prices) == (Decimal("0.1025"), tokens)
    assert meter.result_cost(result, haiku, prices)[0] == Decimal("0.005375")
    long_result = dict(result, usage=dict(usage, cache_read_input_tokens=100_000))
    assert meter.result_cost(long_result, haiku, prices)[0] == Decimal("0.029375")
    by_model = {model: dict(zip(meter.MODEL_FIELDS, tokens.values()))}
    budget_result = dict(result, modelUsage=by_model, total_cost_usd=0.2, subtype="error_max_budget_usd")
    assert meter.result_cost(budget_result, model, prices) == (Decimal("0.2"), tokens)
    assert cfg["web_search_usd_per_1k"] == 10 and cfg["max_searches_per_run"] == 40
    searched = dict(result, usage=dict(usage, server_tool_use={"web_search_requests": 3, "web_fetch_requests": 4}))
    searched_counts = dict(tokens, web_search_requests=3)
    assert meter.result_cost(searched, model, prices) == (Decimal("0.1325"), searched_counts)
    assert meter.result_cost(dict(searched, total_cost_usd="0.1325"), model, prices) == (
        Decimal("0.1325"), searched_counts)  # The CLI's inclusive estimate is not charged twice.
    assert meter.result_cost(searched, model, prices, web_search_usd_per_1k=20)[0] == Decimal("0.1625")
    side = {haiku: {"inputTokens": 1_000, "outputTokens": 0, "webSearchRequests": 3}}
    multi = dict(searched, modelUsage={**by_model, **side}, usage=usage)
    no_search = meter.result_cost(dict(multi, modelUsage={**by_model, haiku: dict(side[haiku], webSearchRequests=0)}),
                                 model, prices)[0]
    assert meter.result_cost(multi, model, prices)[0] == no_search + Decimal("0.03")
    zen = worker._config()["zen"]
    assert worker.ZEN_DEFAULT == zen["default"] == "subq-savant-1.4-free"
    assert worker.ZEN_DEFAULT in zen["free_models"] and "tinsel-alpha-free" not in zen["free_models"]
    assert meter.cycle_start(31, date(2027, 2, 27)) == date(2027, 1, 31)
    assert meter.cycle_start(31, date(2027, 2, 28)) == date(2027, 2, 28)

    state = tmp / "api"
    key_path, ledger = state / "key.txt", state / "ledger.jsonl"
    (state / "tmp").mkdir(parents=True)
    a = Namespace(title="Offline Claude API check", model=None, effort="high")
    run = Mock(registry=state / "sample.json")
    run.stop_requested.return_value = False
    output = io.StringIO()
    fake_key = "offline-only-" + os.urandom(16).hex()
    with (patch.object(meter, "KEY_FILE", key_path), patch.object(meter, "LEDGER", ledger),
          patch.object(worker, "STATE", state), patch.object(worker, "_config", return_value={"claude_api": cfg}),
          patch.object(worker, "open_post", return_value=("post", "title")) as opening,
          patch.object(worker, "close_post") as closing, patch.object(worker.discord, "post_to") as posting,
          patch.object(worker, "_record_worker_start"), patch.object(worker, "active_workers", return_value=[]),
          patch.object(worker.shutil, "which", return_value="fake-claude.exe"),
          patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "wrong-account",
                                  "ANTHROPIC_BASE_URL": "https://wrong.invalid",
                                  "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_API_KEY": "wrong-key"}),
          redirect_stdout(output)):
        assert worker.run_claude_api(a, "offline check", run) == 4
        assert "Claude API key missing" in output.getvalue()
        assert "key present: no" in meter.reading(cfg)
        key_path.write_text(fake_key, encoding="utf-8")
        with patch.dict(cfg, free_only_confirmed=False):
            assert worker.run_claude_api(a, "offline check", run) == 4
        assert "free-only billing is unconfirmed" in output.getvalue()
        opening.assert_not_called()
        run.spawn.assert_not_called()

        def launch(argv, **kwargs):
            env = kwargs["env"]
            assert env["ANTHROPIC_API_KEY"] == fake_key
            assert env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
            assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
            assert not {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"} & env.keys()
            assert os.environ["ANTHROPIC_API_KEY"] == "wrong-key"
            assert env["CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION"] == str(cfg["max_searches_per_run"])
            assert env["CLAUDE_CODE_WEB_SEARCH_REFILLS_PER_HOUR"] == "0"
            assert env["ANTHROPIC_SMALL_FAST_MODEL"] == model
            assert "--bare" in argv and "--no-session-persistence" in argv
            assert argv[argv.index("--model") + 1] == model
            assert argv[argv.index("--max-budget-usd") + 1] == format(meter.money(cfg["per_run_max_usd"]), "f")
            assert fake_key not in json.dumps(argv)
            settings = json.loads(argv[argv.index("--settings") + 1])
            assert settings["fastMode"] is False
            check_headless_permissions(settings, argv, principal=False)
            return proc

        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        transcript = [
            {"type": "system", "subtype": "init"},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Checking the version. " + fake_key},
                {"type": "tool_use", "id": "t1", "name": "PowerShell",
                 "input": {"command": "python --version"}},
                {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "C:\\x\\brief.md"}},
                {"type": "tool_use", "id": "t3", "name": "TodoWrite", "input": {}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "Python 3.14"}]}},
            dict(result, result="report " + fake_key)]
        assert [l for e in transcript for l in worker.claude_lines(e)] == [
            "Checking the version. " + fake_key,
            "-# \U0001f527 python --version", "-# \U0001f527 Read brief.md"]

        def stream(events):
            proc.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))
            proc.stdin = Mock()

        stream(transcript)
        run.spawn.side_effect = launch
        with patch.dict(cfg, free_only_confirmed=True):
            assert worker.run_claude_api(a, "offline check", run) == 0
            assert fake_key not in proc.stdin.write.call_args.args[0]
            live = " ".join(str(c.args[1]) for c in posting.call_args_list)
            assert "Checking the version. [REDACTED]" in live and "-# \U0001f527 python --version" in live
            assert "Claude API Sonnet 5.5" in opening.call_args.args[1] and fake_key not in live
            run.save_claude_cost.assert_called_once_with({"usd": "0.1025", "usage": tokens})
            closing.assert_called()
            assert "report [REDACTED]" in output.getvalue()
            assert "Claude API credit: $0.10 / $97 (principal $0.00, workers $0.10)" in worker.usage_text()
            assert "key present: yes" in meter.reading(cfg)

            with patch.dict(cfg, stop_at_usd=0.1025, per_run_max_usd=0.05):
                # At the exact limit, never spawn, even with a reduced per-run cap.
                assert worker.run_claude_api(a, "at limit", Mock()) == 4
            assert run.spawn.call_count == 1

            blocked = dict(result, is_error=True, subtype="error_during_execution",
                           errors=["HTTP 400: Credit balance is too low " + fake_key])
            proc.returncode = 1
            proc.poll.return_value = 1
            stream([blocked])
            run.registry = state / "exhaust.json"
            assert worker.run_claude_api(a, "provider limit", run) == 1
            assert worker.run_claude_api(a, "after provider limit", run) == 4
            assert run.spawn.call_count == 2
            assert "credit exhausted until next cycle" in meter.reading(cfg)

        rows = ledger.read_text(encoding="utf-8")
        assert fake_key not in rows + output.getvalue() + str(posting.call_args_list) + str(opening.call_args_list)
        assert closing.call_count == 2
        assert not list((state / "tmp").iterdir())
        last = date.fromisoformat(json.loads(rows.splitlines()[-1])["date"])
        first_next_month = (last.replace(day=28) + timedelta(days=4)).replace(day=1)
        assert meter.totals(first_next_month, first_next_month) == (0, 0, "")

        ledger.unlink()
        # Sonnet cushion: 1M input + 128K output, plus 40 searches.
        one = meter.money(cfg["per_run_max_usd"]) + Decimal("5.280") + Decimal("0.40")
        with patch.dict(cfg, stop_at_usd=float(one * Decimal("1.5"))):
            cap, held = meter.reserve(cfg, "in-flight", model)
            assert cap == meter.money(cfg["per_run_max_usd"]) and held == one
            try:
                meter.reserve(cfg, "overlapping", model)
            except meter.Refused:
                pass
            else:
                raise AssertionError("the same available credit was reserved twice")


def check_claude_wrapper(tmp: Path) -> None:
    """Fake agent streams through the real reader path: odd events never raise out of the loop, any wrapper
    failure kills the agent tree and says so, a result that arrived is reported, and stops settle on usage."""
    import claude_api as meter
    import worker
    from argparse import Namespace

    cfg = worker._config()["claude_api"]
    model = cfg["models"]["sonnet"]
    state = tmp / "wrapper"
    (state / "tmp").mkdir(parents=True)
    workers = state / "workers"
    a = Namespace(title="Wrapper check", model=None, effort=None)
    fake_key = "offline-only-" + os.urandom(16).hex()
    key_path, ledger = state / "key.txt", state / "ledger.jsonl"
    key_path.write_text(fake_key, encoding="utf-8")
    use1 = {"input_tokens": 10, "output_tokens": 500, "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 200}
    use2 = {"input_tokens": 20, "output_tokens": 300, "cache_read_input_tokens": 3000,
            "cache_creation_input_tokens": 0}
    image = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 600_000}}]}]}}
    events = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"id": "m1", "usage": dict(use1, output_tokens=5), "content": [
            {"type": "text", "text": "Taking a screenshot \ud83d \u2028 \x00 end"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": 5}}]}},  # odd input
        {"type": "assistant", "message": {"id": "m1", "usage": use1, "content": []}},   # same message, final counts
        image,
        {"type": "assistant", "message": {"id": "m2", "usage": use2, "content": [{"type": "text", "text": "Done."}]}},
    ]
    final = {"type": "result", "subtype": "success", "is_error": False, "result": "All done.",
             "usage": {"input_tokens": 30, "output_tokens": 800, "cache_read_input_tokens": 4000,
                       "cache_creation_input_tokens": 200}}

    def lines(*evs):
        out = []
        for e in evs:
            out.append(json.dumps(e) + "\n")
            if e is image:
                out.append("not json at all \xff\n")
                out.append('{"type":"assistant","message":"raw \x00 control"}\n')
        return out

    def broken(first, error):
        def gen():
            yield from first
            raise error
        return gen()

    alive = [True]
    proc = Mock(returncode=None)
    proc.poll.side_effect = lambda: None if alive[0] else 1
    proc.wait.side_effect = lambda *args: alive.__setitem__(0, False)  # a healthy agent exits at EOF

    def killed(p):
        alive[0] = False
        proc.returncode = 1

    def start(stdout, run_name):
        alive[0], proc.returncode, proc.stdin = True, 0, Mock()
        proc.stdout = stdout
        run = Mock(registry=state / f"{run_name}.json")
        run.stop_requested.return_value = False
        run.spawn.return_value = proc
        return run

    def go(stdout, name):
        out, err = io.StringIO(), io.StringIO()
        run = start(stdout, name)
        with redirect_stdout(out), patch("sys.stderr", err):
            rc = worker.run_claude_api(a, "wrapper check", run)
        return rc, out.getvalue(), err.getvalue(), run

    def last_row():
        return json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])

    with (patch.object(meter, "KEY_FILE", key_path), patch.object(meter, "LEDGER", ledger),
          patch.object(worker, "STATE", state), patch.object(worker, "WORKERS", workers),
          patch.object(worker, "_config", return_value={"claude_api": dict(cfg, free_only_confirmed=True)}),
          patch.object(worker, "open_post", return_value=("post", "title")),
          patch.object(worker, "close_post"), patch.object(worker.discord, "post_to"),
          patch.object(worker, "_record_worker_start"), patch.object(worker, "active_workers", return_value=[]),
          patch.object(worker.shutil, "which", return_value="fake-claude.exe"),
          patch.object(worker, "kill_tree", side_effect=killed) as kill):
        # 1. Image block, a multi-MB line, lone surrogates, control characters and an event the feed cannot
        #    render: every one is skipped or handled, and the run still reports its result.
        rc, out, err, run = go(lines(*events, final), "odd")
        assert rc == 0 and "All done." in out and "[worker failed]" not in out, out
        assert "TypeError" in (workers / worker.WRAPPER_LOG).read_text(encoding="utf-8")
        assert last_row()["status"] == "measured"
        kill.assert_not_called()

        # 1b. Context passes the worker threshold twice: ONE reminder goes into the session, stdin closes at the
        #    result, and a final report ending in a HANDOFF NOTE comes back whole.
        big = {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": 300000,
               "cache_creation_input_tokens": 0}
        note_report = "Did half.\nHANDOFF NOTE\nDone: the parser. Left: the tests. Files: tools/parse.py"
        ctx_events = [{"type": "assistant", "message": {"id": "b1", "usage": big, "content": []}},
                      {"type": "assistant", "message": {"id": "b2", "usage": dict(big, output_tokens=60), "content": []}},
                      dict(final, result=note_report)]
        alive[0] = True
        rc, out, err, run = go(lines(*ctx_events), "reminder")
        writes = [c.args[0] for c in proc.stdin.write.call_args_list]
        assert rc == 0 and "HANDOFF NOTE" in out and last_row()["status"] == "measured", (out, last_row())
        assert sum("Context note" in w for w in writes) == 1 and len(writes) == 2, writes
        assert "about 300k tokens" in writes[-1] and worker.handoff_note(out.partition("\n[usage] ")[0]) == (
            "Done: the parser. Left: the tests. Files: tools/parse.py"), writes
        proc.stdin.close.assert_called()
        # A worker under the threshold gets no reminder; a threshold of 0 keeps the old behaviour.
        alive[0] = True
        rc, out, err, run = go(lines(*events, final), "quiet")
        assert sum("Context note" in c.args[0] for c in proc.stdin.write.call_args_list) == 0
        with patch.object(worker, "_config", return_value={"claude_api": dict(
                cfg, free_only_confirmed=True, handoff_reminder_tokens=0)}):
            alive[0] = True
            rc, out, err, run = go(lines(*ctx_events), "off")
        assert sum("Context note" in c.args[0] for c in proc.stdin.write.call_args_list) == 0 and rc == 0

        # CLI WebSearch emits a nested query's attempts and successful result blocks separately.
        web_call = {"type": "assistant", "message": {"id": "m3", "content": [
            {"type": "tool_use", "id": "w1", "name": "WebSearch"}]}}
        web_done = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "w1"}]},
                    "tool_use_result": {"searchCount": 2, "results": [
                        {"tool_use_id": "srv1", "content": []}, "Web search error: unavailable"]}}
        rc, out, err, run = go(lines(*events, web_call, web_done, web_done, final), "search-result-fallback")
        assert rc == 0 and last_row()["usage"]["web_search_requests"] == 1
        assert Decimal(last_row()["usd"]) == meter.result_cost(final, model, cfg["prices_per_mtok"])[0] + Decimal("0.01")
        with patch.object(worker, "_config", return_value={"claude_api": dict(
                cfg, free_only_confirmed=True, max_searches_per_run=1)}):
            kill.reset_mock()
            rc, out, err, run = go(lines(*events, web_call, web_call, web_done), "search-limit")
            assert rc == 1 and "exceeded the 1-search per-run limit" in out
            kill.assert_called_once_with(proc)
            row = last_row()
            assert row["status"] == "estimated" and row["usage"]["web_search_requests"] == 1
            assert Decimal(row["usd"]) == meter.result_cost(final, model, cfg["prices_per_mtok"])[0] + Decimal("0.01")
            kill.reset_mock()
            rc, out, err, run = go(lines(*events, dict(final, usage=dict(
                final["usage"], server_tool_use={"web_search_requests": 2}))), "search-result-limit")
            assert rc == 1 and "exceeded the 1-search per-run limit" in out
            assert last_row()["status"] == "measured" and last_row()["usage"]["web_search_requests"] == 2
            kill.assert_called_once_with(proc)

        # 2. The reader itself dies mid-run with the agent alive: the agent tree is killed, the report says so,
        #    the traceback is logged and in the run record text, and the debit is the streamed usage, not the hold.
        for error in (OSError("pipe broke"), ValueError("bad line")):
            alive[0] = True
            kill.reset_mock()
            rc, out, err, run = go(broken(lines(*events), error), "crash-" + type(error).__name__)
            assert rc == 1 and "[worker failed]" in out and "agent was stopped by the wrapper" in out, out
            assert kill.call_count == 1 and not alive[0]
            assert type(error).__name__ in err and "Traceback" in err and fake_key not in err + out
            assert type(error).__name__ in (workers / worker.WRAPPER_LOG).read_text(encoding="utf-8")
            row = last_row()
            assert row["status"] == "estimated" and Decimal(row["usd"]) < Decimal("0.1"), row
            assert row["usage"]["output_tokens"] == 800 and row["usage"]["cache_read_input_tokens"] == 4000
            run.save_claude_estimate.assert_called()

        # 3. The result arrived, then the reader failed: report the result, not "[worker failed]".
        kill.reset_mock()
        rc, out, err, run = go(broken(lines(*events, final), OSError("late pipe error")), "late")
        assert rc == 0 and "All done." in out and "[worker failed]" not in out, out
        assert last_row()["status"] == "measured" and kill.call_count == 1

        # 4. The agent had already exited when the wrapper failed: say that, and kill nothing.
        kill.reset_mock()
        alive[0] = False
        proc.poll.side_effect = lambda: 0
        rc, out, err, run = go(broken(lines(events[1]), OSError("gone")), "gone")
        assert rc == 1 and "had already finished" in out and kill.call_count == 0, out
        proc.poll.side_effect = lambda: None if alive[0] else 1

        # 5. A failure outside the reader (here: ledger-independent, the post-loop step) also stops the agent.
        kill.reset_mock()
        alive[0] = True
        with patch.object(worker, "claude_lines", side_effect=RuntimeError("feed exploded")):
            rc, out, err, run = go(lines(*events), "feed")  # per-event: skipped, run continues to EOF
        assert "[worker failed]" in out and last_row()["status"] == "estimated"
        alive[0] = True
        proc.stdin = Mock()
        run = start(io.StringIO(""), "post")
        with patch.object(worker.Thread, "flush", side_effect=[RuntimeError("post exploded"), None, None, None]), \
                redirect_stdout(io.StringIO()) as o, patch("sys.stderr", io.StringIO()):
            assert worker.run_claude_api(a, "wrapper check", run) == 1
        assert "[worker failed]" in o.getvalue() and not alive[0], o.getvalue()

    # Stop settlement uses streamed usage, labelled estimated; nothing observed keeps the full hold.
    ledger.unlink()
    with patch.object(meter, "LEDGER", ledger):
        _, held = meter.reserve(cfg, "s1", model)
        tally = meter.UsageTally()
        for e in events:
            tally.add(e)
        snap = tally.snapshot(model, cfg["prices_per_mtok"])
        assert snap and snap["usage"]["output_tokens"] == 800 and snap["usage"]["input_tokens"] == 30
        status, cost = meter.settle_stopped("s1", None, observed=snap)
        assert status == "stopped-estimated" and cost == Decimal(snap["usd"]) < Decimal("0.1") < held
        meter.reserve(cfg, "s2", model)
        assert meter.settle_stopped("s2", None, observed=None) == ("stopped-unmetered", held)
        today = date.today()
        assert meter.totals(today, today) == (cost + held, 0, "")
        # A transcript correction lowers a stopped-unmetered run only; measured/estimated runs ignore it.
        for bad in (Decimal("0.01"), held, held + 1):
            try:
                meter.correct_run("s1", bad, "x")
                raise AssertionError("corrected a stopped-estimated run")
            except ValueError:
                pass
        with meter.ledger_lock():  # a hand-written row for a non-unmetered run must change nothing
            meter.append({"event": "correct", "run": "s1", "date": today.isoformat(),
                          "status": meter.CORRECTION_STATUS, "usd": "0", "was": str(cost), "source": "x"})
        assert meter.totals(today, today) == (cost + held, 0, "")
        try:
            meter.correct_run("s2", held, "x")  # not lower
            raise AssertionError("raised a run")
        except ValueError:
            pass
        assert meter.correct_run("s2", "1.25", "t.jsonl") == Decimal("1.25")
        assert meter.totals(today, today) == (cost + Decimal("1.25"), 0, "")
        assert meter.settle_stopped("s2") == ("stopped-unmetered", held)  # settling is unaffected
        assert json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])["was"] == str(held)
        try:
            meter.correct_run("s2", "1.25", "t.jsonl")  # not lower than the current figure
            raise AssertionError("repeated correction")
        except ValueError:
            pass
        assert meter.correct_run("s2", "1.00", "t.jsonl") == Decimal("1.00")
        assert meter.totals(today, today) == (cost + 1, 0, "")
        assert meter.UsageTally().snapshot(model, cfg["prices_per_mtok"]) is None

        # Stream deltas are cumulative and assistant blocks can repeat them.
        partial = meter.UsageTally()
        web_usage = {"server_tool_use": {"web_search_requests": 2}}
        def stream_event(**event):
            return {"type": "stream_event", "session_id": "s", "event": event}
        partial.add(stream_event(type="message_start", message={"id": "msg", "usage": {"input_tokens": 10}}))
        partial.add(stream_event(type="message_delta", usage=dict(web_usage, output_tokens=4)))
        partial.add(stream_event(type="message_delta", usage=dict(web_usage, output_tokens=8)))
        partial.add({"type": "assistant", "message": {"id": "msg", "usage": web_usage}})
        partial.add({"type": "assistant", "message": {"id": "next", "usage": {
            "server_tool_use": {"web_search_requests": 1}}}})
        snap = partial.snapshot(model, cfg["prices_per_mtok"])
        assert snap["usage"] == dict.fromkeys(meter.TOKEN_FIELDS, 0) | {
            "input_tokens": 10, "output_tokens": 8, "web_search_requests": 3}
        meter.reserve(cfg, "streamed-searches", model)
        assert meter.settle_stopped("streamed-searches", observed=snap) == (
            "stopped-estimated", Decimal("0.0301"))


def check_worker_mail(tmp: Path) -> None:
    import msg
    import wait
    import worker

    state = tmp / "mail-test"
    registry = state / "workers"
    registry.mkdir(parents=True)
    run_id, sibling, finished = (c * 32 for c in "abc")
    for who, pid, title, thread in ((run_id, 42, "mail test", "thread-a"),
                                    (sibling, 43, "sibling", "thread-b"),
                                    (finished, 44, "finished", "thread-c")):
        (registry / f"{who}.json").write_text(json.dumps({
            "pid": pid, "title": title, "started": 1, "pool": "codex", "thread_id": thread,
        }), encoding="utf-8")
    output, errors = io.StringIO(), io.StringIO()

    def cli(*args):
        output.seek(0)
        output.truncate()
        rc = msg.main(list(args))
        return rc, output.getvalue()

    with (patch.object(msg, "STATE", state), patch.object(worker, "ROOT", tmp),
          patch.object(worker, "WORKERS", registry), patch.object(worker, "alive", side_effect=lambda pid: pid in (42, 43)),
          patch.object(worker.discord, "post_to") as post, patch.dict(os.environ, {msg.RUN_ID_ENV: "principal"}),
          redirect_stdout(output), redirect_stderr(errors)):
        rc, listed = cli("list")
        assert rc == 0 and run_id in listed and "mail test | codex" in listed and finished not in listed
        assert cli("send", "mail test", "first") == (0, f"Delivered to {run_id}.\n")
        post.assert_called_once_with("thread-a", "✉ principal → this worker: first")
        assert cli("send", "42", "second")[0] == 0
        box = state / "mail" / run_id
        paths = sorted(box.glob("*.json"))
        record = json.loads(paths[0].read_text(encoding="utf-8"))
        assert set(record) == {"from", "to", "at", "text"} and record["text"] == "first"
        assert record["from"] == "principal" and record["to"] == run_id
        rc, shown = cli("inbox", "--for", run_id)
        assert rc == 0 and shown.index("principal: first") < shown.index("principal: second")
        assert "EST" in shown or "EDT" in shown
        assert sorted(box.glob("*.json")) == paths
        with patch.dict(os.environ, {msg.RUN_ID_ENV: run_id}):
            assert cli("inbox", "--mark-read") == (0, shown)
            assert not list(box.glob("*.json")) and len(list((box / "read").glob("*.json"))) == 2
            post.reset_mock()
            assert cli("send", sibling, "compare notes")[0] == 0
            post.assert_any_call("thread-a", f"✉ this worker → worker {sibling}: compare notes")
            post.assert_any_call("thread-b", f"✉ worker {run_id} → this worker: compare notes")
            post.side_effect = RuntimeError("Discord is unavailable")
            assert cli("send", sibling, "still delivered")[0] == 0
            assert "Discord mirror failed" in errors.getvalue()
            post.reset_mock()
            assert cli("send", "principal", "got first and second")[0] == 0
            post.assert_not_called()
        with (patch.object(wait, "STATE", state), patch.object(wait, "ROOT", tmp),
              patch.object(sys, "argv", ["wait.py", "1"]), patch.object(wait.time, "sleep") as sleep,
              redirect_stdout(io.StringIO()) as printed):
            assert wait.main() == 0 and "1 unread message(s):" in printed.getvalue()
            sleep.assert_not_called()
        rc, shown = cli("inbox", "--for", "principal", "--mark-read")
        assert rc == 0 and f"{run_id}: got first and second" in shown and msg.notice(state) is None
        assert cli("send", "unknown", "no")[0] == cli("send", finished, "no")[0] == 2
        assert "unknown or finished" in errors.getvalue()
        assert cli("send", run_id, "secrets/example.txt")[0] == cli("send", run_id, "é" * 2049)[0] == 2
        preamble = worker.preamble(worker.WorkerRun(run_id, "mail test"))
        assert f"{tmp}\\autarch\\state\\mail\\{run_id}" in preamble
        assert f"msg.py inbox --for {run_id} --mark-read" in preamble
        assert 'msg.py send owner "your reply"' in preamble


def check_workflow_chat(tmp: Path) -> None:
    from argparse import Namespace
    from datetime import timedelta

    import discord
    import msg
    import run
    import worker
    import workflows

    state = tmp / "workflow-chat"
    registry = state / "workers"
    registry.mkdir(parents=True)
    director, child = "d" * 32, "c" * 32
    owner = "test-owner"
    live_thread, reopened, archived, chat, commands = (str(10**17 + i) for i in range(1, 6))
    base = 10**17 + 10
    at = run.now()

    def message(offset, text, *, author=owner, bot=False):
        return {"id": str(base + offset), "content": text, "timestamp": at.isoformat(),
                "author": {"id": author, "bot": bot}}

    owner_post = message(1, "Please check the first result.")
    records = {live_thread: [owner_post, message(2, "Runner post", author="runner", bot=True),
                             message(3, "Other user", author="other"), message(4, "Owner bot", bot=True)],
               reopened: [message(5, "/stop")], archived: [message(6, "Can you follow up?")]}
    thread_rows = {tid: {"id": tid, "last_message_id": ms[-1]["id"],
                         "thread_metadata": {"archived": tid == archived, "archive_timestamp": at.isoformat()}}
                   for tid, ms in records.items()}
    api = {"channels": {"chat": chat, "commands": commands, "workflows": "forum"},
           "owner_ids": [owner], "token": "mock"}

    def recent(tid, limit=50, after=None):
        return [m for m in records.get(tid, ()) if int(m["id"]) > int(after or 0)][-limit:]

    def create(role, title, opening, *, on_create):
        assert role == "workflows" and len(title) <= 100
        on_create(live_thread)

    stdout, inbox = io.StringIO(), io.StringIO()
    with (patch.object(run, "STATE", state), patch.object(run, "RUNTIME", state / "runtime.json"),
          patch.object(msg, "STATE", state), patch.object(worker, "WORKERS", registry), patch.object(worker, "STATE", state),
          patch.object(worker, "alive", return_value=True), patch.object(discord, "settings", return_value=api),
          patch.object(discord, "active_forum_threads", return_value=[thread_rows[reopened]]),
          patch.object(discord, "_req", return_value={"threads": [thread_rows[archived]], "has_more": False}) as request,
          patch.object(discord, "recent", side_effect=recent), patch.object(discord, "get_thread", side_effect=thread_rows.get),
          patch.object(discord, "new_thread", side_effect=create) as starter,
          patch.object(discord, "edit_message") as edit_starter, patch.object(discord, "edit_thread") as edit,
          patch.object(discord, "post_to") as post, patch.object(run, "log"),
          patch.object(run.feed, "Feed"), redirect_stdout(stdout)):
        parent = worker.WorkerRun(director, "Research Director")
        parent.register()
        child_title = "Check first result " + "x" * 70
        agent = worker.WorkerRun(child, child_title, director)
        agent.record["pool"] = "codex"
        assert parent.post_title("🛠 Research Director · Codex · low") == "🛠 Research Director · Codex · low"
        agent.show_post_stage(Namespace(title=child_title), "preparing", "Starting.")
        title, opening = starter.call_args.args[1:]
        assert title.startswith("🛠 ↳ subagent of Research Director: Check first result")
        assert opening.startswith("-# Subagent of Research Director\n")
        tid, title = worker.open_post(child_title, "Codex", "low", "Test brief", agent)
        assert tid == live_thread and len(title) <= 100 and "↳ subagent of Research Director" in title
        edit_starter.assert_called_once_with(tid, tid, "-# Subagent of Research Director\nWorking.")
        worker.close_post(tid, title, True, time.time(), agent)
        assert edit.call_args.kwargs["name"].startswith("✅ ↳ subagent of Research Director")
        edit.reset_mock()

        msg.store(state, "principal", child, "Earlier principal mail", at - timedelta(seconds=1), "test")
        post.reset_mock()
        runner = run.Runner()
        runner.started_at = at - timedelta(seconds=1)
        runner.poll_owner()
        assert runner.pending_owner == []  # even a slash command in a workflow stays in that workflow
        request.assert_called_once_with("GET", "/channels/forum/threads/archived/public?limit=100", "mock")
        assert post.call_count == 3
        post.assert_any_call(live_thread, "-# 📨 delivered to the agent", nonce=f"w{owner_post['id']}")
        for tid, offset in ((reopened, 5), (archived, 6)):
            post.assert_any_call(tid, "-# This agent has finished. The principal can start a follow-up.",
                                 nonce=f"w{base + offset}")
        assert [item.kwargs for item in edit.call_args_list] == [{"archived": False}, {"archived": True}]
        assert all(item.args == (archived,) for item in edit.call_args_list)
        assert len(msg.unread_paths(state, "principal")) == 3
        assert not msg.unread_paths(state, director)

        with patch.dict(os.environ, {msg.RUN_ID_ENV: child}), redirect_stdout(inbox):
            assert msg.main(["inbox", "--mark-read"]) == 0
            assert msg.main(["send", "owner", "I checked the first result."]) == 0
        assert "owner: OWNER (in your thread): Please check the first result." in inbox.getvalue().splitlines()[0]
        assert "Earlier principal mail" in inbox.getvalue().splitlines()[1]
        assert len(inbox.getvalue().splitlines()) == 3
        reply = "**Agent reply**\nI checked the first result."
        post.assert_called_with(live_thread, reply)
        post.reset_mock()

        # Simulate a Discord receipt lost before the cursor was saved, after the worker read the mail.
        runner.cursor[live_thread] = live_thread
        runner.next_poll = 0
        runner.poll_owner()
        post.assert_called_once_with(live_thread, "-# 📨 delivered to the agent", nonce=f"w{owner_post['id']}")
        assert not msg.unread_paths(state, child)
        assert len(msg.unread_paths(state, "principal")) == 3

        agent.record["pool"] = "muse"
        agent.register()
        records[live_thread].append(message(7, "Can you check again?"))
        runner.next_poll = 0
        post.reset_mock()
        runner.poll_owner()
        post.assert_called_once_with(live_thread,
                                     "-# The principal received your message. Muse handles its task outside this thread.",
                                     nonce=f"w{base + 7}")
        assert not msg.unread_paths(state, child)
        assert len(msg.unread_paths(state, "principal")) == 4

    print("Mocked #workflows round trip")
    print(inbox.getvalue().splitlines()[0])
    print(reply)


def check_handoffs(tmp: Path) -> None:
    """Worker handoffs never stack: one continuation per handoff, at most 2 per brief, the note deleted once
    the continuation starts, old notes swept after 2 days, and a health warning above 3 notes."""
    import health
    import housekeeping
    import worker
    from argparse import Namespace

    state = tmp / "handoffs"
    workers = state / "workers"
    notes = workers / "handoffs"
    started = []
    report = "Did part.\nHANDOFF NOTE\nDone: step one. Left: step two. Files: a.py"
    assert worker.handoff_note("All done.") is None and worker.handoff_note("x\nHANDOFF NOTE\nshort") is None
    assert worker.handoff_note(report) == "Done: step one. Left: step two. Files: a.py"
    assert "HANDOFF NOTE" in worker.PREAMBLE and "continuation worker" in worker.PREAMBLE
    # Graceful wrap-up (Dec 9): the preamble names the run's flag file, and a flag means no continuation.
    text = worker.preamble(type("Run", (), {"registry": Path("x") / "abc123.json"})())
    assert "\\autarch\\state\\wrapup\\ALL" in text and "\\wrapup\\abc123 exists" in text
    with patch.object(worker, "WRAPUP", tmp / "wrapup"):
        (tmp / "wrapup").mkdir()
        assert not worker.wrap_up_requested("abc123")
        assert worker.wrap_up("all", "test") == 0 and worker.wrap_up_requested("abc123")
        assert worker.wrap_up("clear", None) == 0 and not worker.wrap_up_requested("abc123")
    assert "HANDOFF NOTE" in worker.CLAUDE_REMINDER and "just finish normally" in worker.CLAUDE_REMINDER

    def spawn(cmd, *, env):
        assert env[worker.RUN_ID_ENV] == cmd[-1]
        assert env[worker.PARENT_RUN_ID_ENV] == "director"
        started.append(cmd)
        return 1

    with (patch.object(worker, "WORKERS", workers), patch.object(worker, "STATE", state),
          patch.object(worker, "ROOT", tmp / "no-stop-here"),
          patch.object(worker, "spawn_detached", side_effect=spawn),
          patch.dict(os.environ, {worker.RUN_ID_ENV: "director"})):
        workers.mkdir(parents=True)
        (state / "tmp").mkdir()
        a = Namespace(title="Big job", brief="Do the big job.", claude_api=True, model="sonnet", effort=None)
        line = worker.continue_after_handoff(a, "r0", report)
        assert "Continuation started" in line and len(started) == 1, line
        assert not (notes / "r0.md").exists(), "the note outlived the start of its continuation"
        request = json.loads(next((state / "tmp").glob("worker-*.json")).read_text(encoding="utf-8"))
        registration = json.loads(next(workers.glob("*.json")).read_text(encoding="utf-8"))
        assert request["parent_run_id"] == registration["parent_run_id"] == "director"
        assert request["title"] == "Big job (cont.)" and request["cont"] == 1 and request["claude_api"] is True
        assert request["model"] == "sonnet" and request["brief"].startswith("Do the big job.")
        assert "Left: step two" in request["brief"] and request["original_brief"] == "Do the big job."
        for p in (state / "tmp").glob("worker-*.json"):
            p.unlink()
        with patch.dict(os.environ, {worker.RUN_ID_ENV: "previous-worker"}):
            assert "Continuation started" in worker.continue_after_handoff(Namespace(**request), "r1", report)
        assert len(started) == 2
        request2 = json.loads(next((state / "tmp").glob("worker-*.json")).read_text(encoding="utf-8"))
        assert request2["cont"] == 2 and request2["title"] == "Big job (cont. 2)"
        assert request2["parent_run_id"] == "director"
        assert request2["brief"].count("Handoff note from the previous worker") == 1, "notes stacked in the brief"
        line = worker.continue_after_handoff(Namespace(**request2), "r2", report)
        assert "no new worker was started" in line and len(started) == 2, line
        assert (notes / "r2.md").exists(), "the unused note was lost"
        assert worker.continue_after_handoff(a, "r3", "All done, nothing left.") == "" and len(started) == 2

        old, fresh = notes / "old.md", notes / "fresh.md"
        old.write_text("n", encoding="utf-8")
        fresh.write_text("n", encoding="utf-8")
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        with patch.object(housekeeping, "STATE", state):
            housekeeping.run()
        assert not old.exists() and fresh.exists()

        assert health.handoff_note_warning(state) is None  # r2.md + fresh.md
        for n in ("c.md", "d.md"):
            (notes / n).write_text("n", encoding="utf-8")
        assert "4 worker handoff notes" in health.handoff_note_warning(state)


def check_handoff_reminders(tmp: Path) -> None:
    """Principal reminders: each threshold once per session, a jump past both sends only the firmer note,
    compaction re-arms them, and the config matches the plan (reminders 400k/500k, compaction 550k)."""
    import run

    assert run.P["handoff_reminders"] == [400000, 500000] and run.P["autocompact_tokens"] == 550000
    assert "handoff_context_tokens" not in run.P
    t400, t500 = run.handoff_reminder_text(400000), run.handoff_reminder_text(500000)
    assert "about 400k tokens" in t400 and "550k" in t400 and "NEXT: handoff" in t400
    assert "about 500k tokens" in t500 and "NEXT: handoff" in t500 and t400 != t500
    R = object.__new__(run.Runner)
    R.rt, R.stop_sent, R.principal, R.ctx_tokens = {}, False, Mock(), 0
    R.principal.send.return_value = True
    R.save = Mock()

    def at(n):
        R.ctx_tokens = n
        R.check_handoff_reminders()

    def sent():
        return [c.args[0] for c in R.principal.send.call_args_list]

    with patch.object(run, "STOP", tmp / "no-stop"), patch.object(run, "log"):
        for n in (10_000, 399_999):
            at(n)
        assert sent() == []
        for n in (400_000, 450_000, 499_000):
            at(n)
        assert sent() == [t400]
        for n in (500_000, 520_000, 549_000, 500_000):
            at(n)
        assert sent() == [t400, t500]
        at(60_000)  # compaction: the count dropped, both re-arm
        assert R.rt["handoff_reminders_sent"] == []
        at(405_000)
        assert sent() == [t400, t500, t400]
        R.rt.pop("handoff_reminders_sent")  # a fresh successor
        R.principal.send.reset_mock()
        at(530_000)  # jumped past both: only the firmer one
        at(540_000)
        assert sent() == [t500]
        R.principal.send.return_value = False  # a failed send is retried, not counted
        R.rt.pop("handoff_reminders_sent")
        R.principal.send.reset_mock()
        at(410_000)
        at(411_000)
        assert len(sent()) == 2 and not R.rt.get("handoff_reminders_sent")


def check_worker_stop(tmp: Path) -> None:
    import claude_api as meter
    import worker

    state = tmp / "worker-stop-test"
    workers = state / "workers"
    workers.mkdir(parents=True)
    run_id, other_id = "a" * 32, "b" * 32
    tid = "1" * 18   # fake 18-digit thread id
    path, other = workers / f"{run_id}.json", workers / f"{other_id}.json"
    record = {"pid": 101, "title": "Offline duplicate", "thread_id": tid}
    path.write_text(json.dumps(record), encoding="utf-8")
    other.write_text(json.dumps(dict(record, pid=102, thread_id="2" * 18)), encoding="utf-8")
    cfg = worker._config()["claude_api"]
    model = cfg["models"]["sonnet"]
    missing = OSError("no such process")
    missing.winerror = 87
    output = io.StringIO()
    fake_thread = {"parent_id": "forum", "name": "🛠 Offline duplicate",
                   "thread_metadata": {"archived": False, "locked": False}}

    def stop(target):
        with patch.object(sys, "argv", ["worker.py", "--stop", target]):
            return worker.main()

    with (patch.object(worker, "WORKERS", workers), patch.object(worker, "STATE", state),
          patch.object(meter, "LEDGER", state / "ledger.jsonl"),
          patch.object(worker._winapi, "OpenProcess", side_effect=missing) as process,
          patch.object(worker, "taskkill_tree") as kill,
          patch.object(worker.discord, "settings", return_value={"channels": {"workflows": "forum"}}),
          patch.object(worker.discord, "get_thread", return_value=fake_thread) as fetch,
          patch.object(worker.discord, "recent", return_value=[]),
          patch.object(worker.discord, "post_to") as post,
          patch.object(worker.discord, "edit_thread") as edit, redirect_stdout(output)):
        _, held = meter.reserve(cfg, run_id, model)
        assert stop(record["title"]) == 2
        assert run_id in output.getvalue() and other_id in output.getvalue()
        process.assert_not_called()
        fetch.assert_not_called()
        assert stop(run_id) == 0
        assert "stopped-unmetered" in output.getvalue()
        assert not path.exists() and other.exists()
        post.assert_called_once_with(tid, worker.STOP_LINE, nonce=f"stop-{tid}")
        edit.assert_called_once_with(tid, name="❌ Offline duplicate", archived=True, locked=True)
        kill.assert_not_called()
        today = date.today()
        assert meter.totals(today, today) == (held, 0, "")
        assert meter.settle_stopped(run_id) == ("stopped-unmetered", held)
        assert meter.totals(today, today) == (held, 0, "")

        _, second_hold = meter.reserve(cfg, other_id, model)  # The stopped run did not park billing.
        other.write_text(json.dumps({"pid": 102, "title": "Metered check",
                                     "claude_cost": {"usd": "0.25", "usage": {}}}), encoding="utf-8")
        assert stop("102") == 0
        assert not other.exists()
        assert second_hold > Decimal("0.25")
        assert meter.totals(today, today) == (held + Decimal("0.25"), 0, "")
        assert "stopped-measured" in output.getvalue()

        fake_thread["thread_metadata"] = {"archived": True, "locked": True}
        edit.reset_mock()
        assert stop(tid) == 0  # Health can give a thread ID even when there is no registration.
        assert [c.kwargs for c in edit.call_args_list] == [
            {"archived": False, "locked": False},
            {"name": "❌ Offline duplicate", "archived": True, "locked": True},
        ]

    path.write_text(json.dumps(record), encoding="utf-8")
    cmd = subprocess.list2cmdline([sys.executable, "-B", "-X", "utf8", str(worker.HERE / "worker.py"),
                                 "--_run", run_id])
    with (patch.object(worker, "STATE", state), patch.object(worker._winapi, "OpenProcess", return_value=123),
          patch.object(worker._winapi, "CloseHandle") as close,
          patch.object(worker._winapi, "WaitForSingleObject") as wait,
          patch.object(worker.subprocess, "run", return_value=Mock(stdout=cmd)) as probe,
          patch.object(worker, "taskkill_tree", return_value=0) as kill):
        running, exited = worker._winapi.WAIT_TIMEOUT, worker._winapi.WAIT_OBJECT_0
        wait.side_effect = [running, running, exited]
        assert worker.stop_process(path, dict(record, stop_protocol=1)) == "stopped cooperatively"
        assert worker.stop_path(run_id).exists()
        kill.assert_not_called()
        worker.stop_path(run_id).unlink()

        wait.side_effect = [running, running, running, exited]
        assert "verified worker tree" in worker.stop_process(path, record)
        kill.assert_called_once_with(record["pid"], timeout=10)
        worker.stop_path(run_id).unlink()

        wait.side_effect = [running, running]
        probe.return_value.stdout = "not-the-worker.exe"
        assert "another process" in worker.stop_process(path, record)
        assert not worker.stop_path(run_id).exists()
        kill.assert_called_once()
        assert close.call_count == 3


def check_principal_api(tmp: Path) -> None:
    import claude_api as meter
    import run

    start = datetime.fromisoformat("2026-12-09T22:00:00+00:00")
    cfg = dict(run.API, free_only_confirmed=True, cycle_day=1)
    assert datetime.fromisoformat(cfg["principal_api_from"]) == start
    state = tmp / "principal-api"
    state.mkdir()
    key_path, ledger = state / "key.txt", state / "ledger.jsonl"
    fake_key = "offline-test-principal-only"
    key_path.write_text(fake_key, encoding="utf-8")
    at = start - timedelta(seconds=1)
    logs = state / "logs"
    children = []
    model = run.P["model"]
    accounting = meter.PrincipalUsage()
    turn1 = {"inputTokens": 1000, "outputTokens": 2000, "cacheReadInputTokens": 10_000,
             "cacheCreationInputTokens": 4000}
    turn2 = {"inputTokens": 3000, "outputTokens": 4000, "cacheReadInputTokens": 20_000,
             "cacheCreationInputTokens": 2000}
    cumulative = {name: turn1[name] + turn2[name] for name in turn1}
    first = accounting.turn({"modelUsage": {model: turn1}, "total_cost_usd": 0.1})
    second = accounting.turn({"modelUsage": {model: cumulative}, "total_cost_usd": 0.3})
    assert first["modelUsage"][model] == turn1 and first["total_cost_usd"] == Decimal("0.1")
    assert second["modelUsage"][model] == turn2 and second["total_cost_usd"] == Decimal("0.2")
    assert accounting.turn({"modelUsage": {model: cumulative}, "total_cost_usd": 0.3})["measured_zero"]
    assert accounting.turn({"modelUsage": {model: cumulative}, "model_usage_since_last_result": {model: turn2}}
                           )["modelUsage"][model] == turn2
    resumed = meter.PrincipalUsage(resumed=True)
    first_api_turn = resumed.turn({"modelUsage": {model: cumulative}, "total_cost_usd": 77,
                                   "model_usage_since_last_result": {model: turn2}})
    assert first_api_turn["total_cost_usd"] == 0 and first_api_turn["modelUsage"] == {model: turn2}
    restored = meter.PrincipalUsage(resumed=True).turn({"modelUsage": {model: cumulative},
                                                       "total_cost_usd": 77, "usage": {"input_tokens": 3000}})
    assert restored["total_cost_usd"] == 0 and restored["usage_unverified"]

    def spawn(args, **kwargs):
        proc = Mock(pid=len(children) + 1, stdout=[], stderr=[], poll=Mock(return_value=None))
        children.append((args, kwargs["env"], proc))
        return proc

    with (patch.object(meter, "KEY_FILE", key_path), patch.object(meter, "LEDGER", ledger),
          patch.object(run, "API", cfg), patch.object(run, "STATE", state),
          patch.object(run, "LOGS", logs), patch.object(run, "RUNTIME", state / "runtime.json"),
          patch.object(run, "STOP", state / "mock-stop"), patch.object(run, "RESTART", state / "mock-restart"),
          patch.object(run, "now", side_effect=lambda: at),
          patch.object(run, "log") as log, patch.object(run, "notify") as notify,
          patch.object(run.feed, "Feed"), patch.object(run.subprocess, "Popen", side_effect=spawn),
          patch.dict(os.environ, ANTHROPIC_API_KEY="inherited-key", ANTHROPIC_AUTH_TOKEN="inherited-token",
                     CLAUDE_CODE_USE_BEDROCK="1", ANTHROPIC_BASE_URL="https://wrong.invalid")):
        runner = run.Runner()
        runner.record_good = Mock()

        def assert_auth(auth):
            assert runner.principal.auth == auth
            argv, env, _ = children[-1]
            assert env.get("ANTHROPIC_API_KEY") == (fake_key if auth == "api" else None)
            assert "ANTHROPIC_AUTH_TOKEN" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env
            assert fake_key not in str(argv)
            path = Path(argv[argv.index("--settings") + 1])
            settings = json.loads(path.read_text(encoding="utf-8"))
            assert settings["modelSettings"][run.P["model"]]["autoCompactWindow"] == run.P["autocompact_tokens"]
            if auth == "api":
                assert env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
                assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
                assert path.name == "principal-settings.api.effective.json"
                check_headless_permissions(settings, argv, principal=True)
            else:
                assert path.name == "principal-settings.effective.json"
                base = json.loads((HERE / "principal-settings.json").read_text(encoding="utf-8"))
                assert settings["permissions"] == base["permissions"]
                assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"

        runner.start_principal(fresh=True)
        assert_auth("plan")
        runner.principal.close()

        at = start
        with patch.dict(cfg, free_only_confirmed=False):
            assert meter.principal_key(cfg, at, run.P["model"], None) is None
        with patch.object(meter, "KEY_FILE", state / "missing"):
            assert meter.principal_key(cfg, at, run.P["model"], None) is None
        runner.start_principal(fresh=True)
        assert_auth("api")
        runner.handle_event({"type": "system", "subtype": "init", "session_id": "first-turn-session"})
        runner.handle_event({"type": "assistant", "message": {}})
        assert "auth=api" in runner.feed.line.call_args.args[0]

        # Feed a JSON-escaped key through the real reader. Neither the raw log nor
        # the queued event may contain it, even when provider diagnostics echo it.
        failed = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "errors": ["HTTP 400: Credit balance is too low " + fake_key],
                  "usage": {"input_tokens": 1000, "output_tokens": 2000,
                            "cache_read_input_tokens": 10_000, "cache_creation_input_tokens": 4000}}
        child = children[-1][2]
        runner.principal._reader.join()
        child.stdout = [json.dumps(failed).replace(fake_key, "\\u006f" + fake_key[1:]) + "\n"]
        runner.principal._read()
        assert runner.principal.events.get_nowait()["type"] == "_exit"  # initial fake stdout was empty
        ev = runner.principal.events.get_nowait()
        assert fake_key not in str(ev) and "[REDACTED]" in str(ev)
        assert runner.handle_event(ev) == "result"
        runner.on_result(ev)
        assert_auth("plan")
        argv = children[-1][0]
        assert argv[argv.index("--resume") + 1] == "first-turn-session"
        reason = "principal switched to plan: Claude API credit exhausted or provider spend limit reached"
        log.assert_any_call(reason)
        notify.assert_called_once_with("chat", reason)
        day = at.astimezone().date()
        with meter.ledger_lock():
            assert meter.breakdown(meter.cycle_start(1, day), day) == (
                0, Decimal("0.078"), 0, "credit exhausted until next cycle")
        with patch.object(meter, "date", wraps=date) as clock:
            clock.today.return_value = day
            assert "principal $0.08, workers $0.00" in meter.reading(cfg)
        runner.principal.close()

        # The block survives a replacement runner and clears at the next cycle.
        runner = run.Runner()
        runner.start_principal(fresh=False)
        assert_auth("plan")
        runner.principal.close()
        at = datetime.fromisoformat("2027-01-01T22:00:00+00:00")
        runner.start_principal(fresh=True)
        assert_auth("api")
        runner.handle_event({"type": "system", "subtype": "init", "session_id": "at-cutoff-session"})
        day = at.astimezone().date()
        with meter.ledger_lock():
            meter.append({"event": "reserve", "run": "worker-spend", "date": day.isoformat(), "usd": "97"})
            meter.append({"event": "finish", "run": "worker-spend", "date": day.isoformat(),
                          "usd": "93", "status": "measured"})
        runner.on_result({"type": "result", "subtype": "success", "is_error": False,
                          "result": "Finished the work.\nNEXT: continue", "num_turns": 12,
                          "usage": {"input_tokens": 250_000, "output_tokens": 0}})
        assert_auth("plan")
        argv = children[-1][0]
        assert argv[argv.index("--resume") + 1] == "at-cutoff-session"
        assert meter.principal_key(cfg, at, run.P["model"], None) is None
        with meter.ledger_lock():
            meter.append({"event": "reserve", "run": "at-limit", "date": day.isoformat(), "usd": "3"})
            meter.append({"event": "finish", "run": "at-limit", "date": day.isoformat(),
                          "usd": "3", "status": "measured"})
        runner.principal.close()
        runner.start_principal(fresh=False)
        assert_auth("plan")
        runner.principal.close()
        assert meter.breakdown(day, day) == (96, 1, 0, "")
        assert fake_key not in str(log.call_args_list) + str(notify.call_args_list)
        assert all(fake_key not in p.read_text(encoding="utf-8") for p in logs.iterdir())
        assert fake_key not in ledger.read_text(encoding="utf-8")
        assert run.billing_event({"type": "result", "subtype": "error_during_execution",
                                  "errors": ["HTTP 402: Payment Required"]})
        assert not run.billing_event({"type": "result", "subtype": "error_during_execution",
                                      "errors": ["HTTP 400: invalid tool arguments"]})


def check_public_sync(tmp: Path) -> None:
    """The public mirror's safety net: the scanner must refuse secrets and identity strings."""
    import health
    import public_sync as ps

    # Built at runtime so this file never contains a token or address that the scan itself would flag.
    token = "gh" + "p_" + "Ab1" * 12
    email = "someone" + "@" + "gm" + "ail.com"
    big_id = "9" * 18
    fixture = tmp / "public-sync-fixture"
    fixture.mkdir()
    (fixture / "bad.py").write_text(f"x = 1\nTOKEN = '{token}'\n", encoding="utf-8")
    (fixture / "mail.md").write_text(f"hello\ncontact {email}\n", encoding="utf-8")
    (fixture / "ids.txt").write_text(f"thread {big_id}\n", encoding="utf-8")
    (fixture / "name.txt").write_text("Shop Name Here\n", encoding="utf-8")
    (fixture / "ok.md").write_text("Nothing to see: owner@example.com, 12345 and 1" + "2" * 10 + ".\n", encoding="utf-8")
    (fixture / ".git").mkdir()
    (fixture / ".git" / "config").write_text(token, encoding="utf-8")   # .git is never part of the tree
    hits = ps.scan_tree(fixture, deny=["shop name here"])
    where = {(rel, line) for rel, line, _ in hits}
    assert ("bad.py", 2) in where, hits
    assert ("mail.md", 2) in where, hits
    assert ("ids.txt", 1) in where, hits
    assert ("name.txt", 1) in where, hits
    assert not any(rel in ("ok.md", ".git/config") for rel, _ in where), hits
    assert not any(token in str(h) or email in str(h) for h in hits), "a hit must not carry the matched text"
    allowed = ps.scan_tree(fixture, deny=[], allow_digits=[{"file": "ids.txt", "contains": "thread"}])
    assert ("ids.txt", 1) not in {(r, n) for r, n, _ in allowed}
    assert ("bad.py", 2) in {(r, n) for r, n, _ in allowed}
    clean = tmp / "public-sync-clean"
    clean.mkdir()
    (clean / "a.py").write_text("print('hello')\n", encoding="utf-8")
    assert ps.scan_tree(clean, deny=["zzz"]) == []
    # Scrub rules run in order and only on the files they name.
    rules = [{"find": "Alpha", "replace": "Beta"}, {"find": "Beta", "replace": "Gamma", "files": ["a.md"]}]
    assert ps.apply_rules("a.md", "Alpha", rules) == "Gamma"
    assert ps.apply_rules("b.md", "Alpha", rules) == "Beta"
    # Only allow-listed paths are synced; the real config, runtime state and caches never are.
    assert ps.is_synced("autarch/run.py") and ps.is_synced("public/README.md") and ps.is_synced("CHARTER.md")
    for path in ("autarch/config.json", "autarch/state/run.log", "autarch/__pycache__/run.pyc", "ventures/x/y.py",
                 "STATE.md", "secrets/public-scrub.json", "ops/WATCHLIST.md", "docs/accounts.md"):
        assert not ps.is_synced(path), path
    # health.py must flag a failed last sync, and only that.
    log = tmp / "public_sync.log"
    now = datetime(2026, 12, 7, 12, 0).timestamp()
    log.write_text("[2026-12-07T10:00:00Z] SYNC START\n[2026-12-07T10:01:00Z] SYNC RESULT: ok\n", encoding="utf-8")
    assert health.public_sync_warning(log, now) is None
    log.write_text("[2026-12-07T10:00:00Z] SYNC START\n[2026-12-07T10:00:05Z] SYNC RESULT: FAILED: scan found 1 hit(s) [exit 1]\n",
                   encoding="utf-8")
    assert "failed" in (health.public_sync_warning(log, now) or "")
    log.write_text("[2026-12-07T01:00:00Z] SYNC START\n", encoding="utf-8")
    assert "did not finish" in (health.public_sync_warning(log, now) or "")
    assert health.public_sync_warning(tmp / "no-such-log", now) is None
    # Overdue production-cadence rows (ops/WATCHLIST.md "Production cadence" table): more than 1 day past is a warning.
    (tmp / "ops").mkdir(exist_ok=True)
    (tmp / "ops" / "WATCHLIST.md").write_text(
        "## 0. Production cadence\n\n"
        "| Venture | Stream | Cadence | Last shipped | Next due | How |\n|---|---|---|---|---|---|\n"
        "| Alpha | old stream | daily | 2026-12-01 | 2026-12-05 | x |\n"
        "| Beta | new stream | daily | 2026-12-07 | 2026-12-09 | x |\n"
        "| Gamma | held | hold | - | - | x |\n"
        "| Delta | yesterday | daily | 2026-12-05 | 2026-12-06 | x |\n\n"
        "## 1. Live assets\n\n| A | B | C | D | E |\n|---|---|---|---|---|\n| old | row | x | y | 2020-01-01 |\n",
        encoding="utf-8")
    got = health.cadence_warnings(tmp, datetime(2026, 12, 7, 17, 0, tzinfo=timezone.utc).timestamp())
    assert got == ["Cadence overdue: Alpha / old stream (due 2026-12-05)"], got


# ------------------------------------------------------------------------------------------------------------
# Windows console guard. On 2026-12-07 a post-commit sync was started with DETACHED_PROCESS (no console), so each
# console program it ran (git, python) got a brand-new console, and each of those opened a Windows Terminal tab:
# ~575 tabs, frozen screen. Rules, checked here: (1) DETACHED_PROCESS only where listed; (2) every subprocess call
# passes creationflags=...CREATE_NO_WINDOW; (3) a real hook-launched sync opens no new console windows.

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = "DETACHED_" + "PROCESS"          # split so this file does not match its own search

# (file, enclosing function) -> why DETACHED_PROCESS is acceptable there
DETACHED_ALLOWED = {
    ("worker.py", "spawn_detached"): "WMI's Win32_ProcessStartup takes DETACHED_PROCESS but rejects CREATE_NO_WINDOW "
                                     "(status 21); run_detached() calls nowindow.install() and every worker child "
                                     "passes CREATE_NO_WINDOW (checked below)",
}
# (file, enclosing function) -> why a subprocess call without CREATE_NO_WINDOW is acceptable there
NO_WINDOW_EXEMPT = {
    ("worker.py", "spawn"): "WorkerRun.spawn forwards the caller's keywords; every caller is checked and passes the flag",
    ("autarch_browser.py", "start"): "launches Edge, a GUI program: it never allocates a console",
    ("selftest.py", "check_nowindow"): "Popen.__init__ is replaced by a recorder there: nothing is started",
    ("check_attach.py", "<module>"): "manual diagnostic, run from a console that already exists (ops/ is not touched here)",
}
SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output"}


def windowless_violations(files: dict) -> list:
    """files: {path: source text}. Returns problems as strings."""
    import ast
    problems = []
    for path, text in sorted(files.items()):
        name = Path(path).name
        if name.endswith(".ps1"):
            if "Start-Process" in text and "-WindowStyle Hidden" not in text:
                problems.append(f"{name}: Start-Process without -WindowStyle Hidden")
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            problems.append(f"{name}: does not parse ({e.msg})")
            continue
        stack = []

        def here():
            return stack[-1] if stack else "<module>"

        def flag(node, what):
            problems.append(f"{name}:{node.lineno} ({here()}): {what}")

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Name(self, node):
                if node.id == DETACHED and (name, here()) not in DETACHED_ALLOWED:
                    flag(node, f"{DETACHED} is not on the allow-list")

            def visit_Attribute(self, node):
                if node.attr == DETACHED and (name, here()) not in DETACHED_ALLOWED:
                    flag(node, f"{DETACHED} is not on the allow-list")
                self.generic_visit(node)

            def visit_Import(self, node):
                if any(a.name == "subprocess" and a.asname for a in node.names):
                    flag(node, "import subprocess as ... hides calls from this check")

            def visit_ImportFrom(self, node):
                if node.module == "subprocess":
                    flag(node, "from subprocess import ... hides calls from this check")

            def visit_Call(self, node):
                fn = node.func
                if (isinstance(fn, ast.Name) and fn.id == "getattr" and len(node.args) > 1
                        and isinstance(node.args[1], ast.Constant) and node.args[1].value == DETACHED
                        and (name, here()) not in DETACHED_ALLOWED):
                    flag(node, f"{DETACHED} is not on the allow-list")
                kind = None
                if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    if fn.value.id == "subprocess" and fn.attr in SUBPROCESS_CALLS:
                        kind = "subprocess." + fn.attr
                    elif fn.value.id == "os" and (fn.attr in ("system", "startfile", "popen") or fn.attr.startswith(("spawn", "exec"))):
                        kind = "os." + fn.attr
                if isinstance(fn, ast.Attribute) and fn.attr in ("spawn", "create_subprocess_exec", "create_subprocess_shell"):
                    kind = kind or fn.attr
                if isinstance(fn, ast.Name) and fn.id in ("Popen", "_Popen"):
                    kind = fn.id
                if kind and (name, here()) not in NO_WINDOW_EXEMPT:
                    flags = [k.value for k in node.keywords if k.arg == "creationflags"]
                    if kind.startswith("os."):
                        flag(node, f"{kind}(...) cannot hide its console; use subprocess with CREATE_NO_WINDOW")
                    elif not flags or "NO_WINDOW" not in ast.unparse(flags[0]):
                        flag(node, f"{kind}(...) without creationflags=CREATE_NO_WINDOW")
                self.generic_visit(node)

        Visitor().visit(tree)
    return problems


def check_windowless_guard(tmp: Path) -> None:
    sources = [*HERE.glob("*.py"), *HERE.glob("*.pyw"), *(ROOT / "ops" / "browser").glob("*.py"), *ROOT.glob("*.ps1")]
    files = {str(p): p.read_text(encoding="utf-8", errors="replace") for p in sources}
    assert len(files) >= 10, f"the window guard found only {len(files)} files"
    problems = windowless_violations(files)
    assert not problems, "console-window guard:\n  " + "\n  ".join(problems)
    # The checker itself must catch each bad shape.
    bad = {
        "a.py": "import subprocess\nsubprocess.run(['git'])\n",
        "b.py": "import subprocess\nsubprocess.Popen(['x'], creationflags=0)\n",
        "c.py": "import subprocess\nF = subprocess." + DETACHED + "\n",
        "d.py": "import os\nos.system('x')\n",
        "e.py": "import subprocess\nF = getattr(subprocess, '" + DETACHED + "', 0)\n",
        "f.py": "from subprocess import run\n",
        "g.ps1": "Start-Process python\n",
        "h.py": "import subprocess\nrun.spawn(['x'])\n",
    }
    assert len(windowless_violations(bad)) == len(bad), windowless_violations(bad)
    good = {"a.py": "import subprocess\nsubprocess.run(['git'], creationflags=subprocess.CREATE_NO_WINDOW)\n"
                    "subprocess.Popen(['x'], creationflags=NO_WINDOW | NEW_GROUP)\n",
            "b.ps1": "Start-Process x -WindowStyle Hidden\n"}
    assert windowless_violations(good) == [], windowless_violations(good)


def check_nowindow(tmp: Path) -> None:
    """nowindow.install() adds CREATE_NO_WINDOW to a Popen that asks for no flags, and leaves detached ones alone."""
    import nowindow
    seen = []

    def record(self, *args, **kwargs):
        seen.append(kwargs.get("creationflags"))

    with patch.object(subprocess.Popen, "__init__", record), patch.object(nowindow, "_installed", False):
        assert nowindow.install() == (sys.platform == "win32")
        if sys.platform == "win32":
            subprocess.Popen(["x"])
            subprocess.Popen(["x"], creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            subprocess.Popen(["x"], creationflags=0x00000008)
            assert seen == [NO_WINDOW, NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP, 0x00000008], seen


def check_sync_safety(tmp: Path) -> None:
    """public_sync.py: one sync at a time, one per 2 minutes, a child-process cap, hidden consoles."""
    import public_sync as ps
    import time as _time
    state = tmp / "sync-safety"
    state.mkdir()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    with patch.object(ps, "STATE", state), patch.object(ps, "LOCK", state / "l.lock"), \
            patch.object(ps, "LAST", state / "l.last"), patch.object(ps, "LOG", state / "l.log"), \
            patch.object(ps, "print", create=True):
        # lock: the second holder fails at once; a stale lock (crashed run) is taken over
        with ps.Lock():
            try:
                with ps.Lock():
                    raise AssertionError("a second sync got the lock")
            except ps.Busy:
                pass
            assert ps.main(["--dry-run"]) == 0 and "SYNC SKIPPED: another sync is running" in ps.LOG.read_text(encoding="utf-8")
        assert not ps.LOCK.exists()
        ps.LOCK.write_text("1 1", encoding="utf-8")
        old = _time.time() - 4000
        os.utime(ps.LOCK, (old, old))
        with ps.Lock():
            pass
        # coalescing: a sync that starts within 2 minutes of the last one is skipped, --force and --dry-run are not
        assert ps.coalesced() is None
        ps.LAST.write_text(str(int(_time.time())), encoding="utf-8")
        assert 0 < ps.coalesced() <= 120
        ps.LAST.write_text(str(int(_time.time()) - 200), encoding="utf-8")
        assert ps.coalesced() is None
        ps.LAST.write_text(str(int(_time.time())), encoding="utf-8")
        ran = []
        with patch.object(ps, "sync", side_effect=lambda a: ran.append(1) or 0):
            assert ps.main(["--push", "--from-head"]) == 0 and not ran
            assert "SYNC SKIPPED: the last sync started" in ps.LOG.read_text(encoding="utf-8")
            assert ps.main(["--push", "--force"]) == 0 and ran == [1]
            assert "SYNC RESULT: ok" in ps.LOG.read_text(encoding="utf-8")
            # a background run that has no console (DETACHED_PROCESS) refuses before running anything
            ps.LAST.unlink()
            with patch.object(ps, "has_console", return_value=False):
                assert ps.main(["--hook-child"]) == ps.EXIT_SETUP and ran == [1]
    # child-process cap and flags: every call gets CREATE_NO_WINDOW, the call after the cap aborts the sync
    calls = []
    with patch.object(ps.subprocess, "run", side_effect=lambda *a, **k: calls.append(k) or Mock(returncode=0)), \
            patch.object(ps, "MAX_PROCS", 3), patch.object(ps, "_procs", 0):
        for _ in range(3):
            ps.run_proc(["git", "status"])
        try:
            ps.run_proc(["git", "status"])
            raise AssertionError("the child-process cap did not stop the sync")
        except ps.SyncError as e:
            assert "child processes" in str(e)
        assert len(calls) == 3 and all(k["creationflags"] & NO_WINDOW for k in calls), calls
    # the background launch: hidden console + own process group, never detached
    with patch.object(ps, "STATE", state), patch.object(ps.subprocess, "Popen") as popen:
        ps.launch_sync()
        got = popen.call_args.kwargs["creationflags"]
        assert got & NO_WINDOW and got & flags and not got & 0x00000008, got
        assert "--hook-child" in popen.call_args.args[0]


CONSOLE_HOSTS = ("openconsole.exe", "windowsterminal.exe")


def console_hosts() -> dict:
    """{pid: name} of OpenConsole.exe / WindowsTerminal.exe right now. A ToolHelp snapshot: starts no process."""
    import ctypes
    from ctypes import wintypes as W

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                    ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", W.LONG), ("dwFlags", W.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = W.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [W.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    out = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() in CONSOLE_HOSTS:
                out[entry.th32ProcessID] = entry.szExeFile
            ok = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return out


def rmtree_force(path: Path) -> None:
    def unlock(func, p, *_):
        os.chmod(p, 0o700)
        func(p)
    for _ in range(5):
        shutil.rmtree(path, onexc=unlock) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=unlock)
        if not path.exists():
            return
        import time as _time
        _time.sleep(0.5)


def check_no_new_consoles(tmp: Path) -> None:
    """Run public_sync.py in a throwaway repo through the real hook path (git commit -> post-commit hook ->
    background child) and require that no OpenConsole.exe / WindowsTerminal.exe appears while it runs.
    Local only: a bare file:// remote, no credentials, no prompts. At most one repo, two commits, ~20 child processes."""
    import time as _time
    if sys.platform != "win32" or os.environ.get("AUTARCH_SELFTEST_SKIP_CONSOLE_PROBE"):
        return   # the mirror self-test inside a sync: the sync itself is the probe
    base = tmp / "console-probe"
    work, mirror, remote = base / "work", base / "mirror", base / "remote.git"
    (work / "autarch").mkdir(parents=True)
    (work / "secrets").mkdir()
    for name in ("public_sync.py", "nowindow.py"):
        shutil.copy2(HERE / name, work / "autarch" / name)
    stub = work / "autarch" / "selftest.py"
    stub.write_text('print("SELFTEST PASSED")\n', encoding="utf-8")
    (work / "autarch" / "config.json").write_text(json.dumps({"public_mirror": {
        "path": str(mirror), "remote": remote.as_uri(), "branch": "main", "author_name": "Probe",
        "author_email": "probe@example.invalid"}}), encoding="utf-8")
    (work / "secrets" / "public-scrub.json").write_text(json.dumps({"replacements": [], "deny": ["zzz-not-present"]}),
                                                        encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="1",
               GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="")

    def git(*args, cwd=work):
        r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
                           creationflags=NO_WINDOW)
        assert r.returncode == 0, f"git {args[0]} failed: {r.stderr.strip()[:200]}"
        return r.stdout

    log = work / "autarch" / "state" / "public_sync.log"
    lock = work / "autarch" / "state" / "public_sync.lock"
    seen = {}
    try:
        git("init", "-q", "-b", "main")
        git("init", "-q", "--bare", str(remote), cwd=base)
        git("config", "credential.helper", "")
        hook = work / ".git" / "hooks" / "post-commit"
        hook.write_bytes(('#!/bin/sh\ncd "$(git rev-parse --show-toplevel)" || exit 0\n'
                          f'"{Path(sys.executable).as_posix()}" autarch/public_sync.py --hook >/dev/null 2>&1 </dev/null\n'
                          'exit 0\n').encode())
        git("add", "autarch/public_sync.py", "autarch/nowindow.py", "autarch/selftest.py")
        baseline = console_hosts()

        def watch(until, seconds):
            end = _time.time() + seconds
            while _time.time() < end:
                seen.update({p: n for p, n in console_hosts().items() if p not in baseline})
                if until():
                    return True
                _time.sleep(0.05)
            return False

        def tail():
            return log.read_text(encoding="utf-8", errors="replace")[-600:] if log.exists() else "(no log)"

        def commit(message):
            git("-c", "user.name=Probe", "-c", "user.email=probe@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-q", "-m", message)

        def settled():
            return log.exists() and "SYNC RESULT" in tail() and not lock.exists()

        commit("probe 1")
        assert watch(settled, 120), "the hook-launched sync did not finish: " + tail()
        text = log.read_text(encoding="utf-8", errors="replace")
        assert "starting a background sync" in text and "SYNC RESULT: ok" in text, text[-600:]
        assert git("--git-dir", str(remote), "rev-parse", "--verify", "refs/heads/main").strip(), "nothing was pushed"
        # a second commit right away: the new background run must exit at once (coalesced), still opening nothing
        stub.write_text('print("SELFTEST PASSED")\n# second\n', encoding="utf-8")
        git("add", "autarch/selftest.py")
        commit("probe 2")
        assert watch(lambda: "SYNC SKIPPED" in tail() and not lock.exists(), 60), "second run was not skipped: " + tail()
        watch(lambda: False, 1.0)
        assert not seen, f"{len(seen)} console window process(es) appeared: {sorted(seen.values())}"
    finally:
        try:   # a child that outlived the test (only after a failure) is ended by PID from its lock, never by name
            pid = int(lock.read_text(encoding="utf-8").split()[0])
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
        except (OSError, ValueError, IndexError):
            pass
        rmtree_force(base)

# ------------------------------------------------------------------------------------------------------------
# Memory guard. On 2026-12-08 a budget-stopped worker's background render outlived it and froze Kevin's PC (97%
# memory). Every worker tree and every `memguard.py run` now lives in a capped Job Object; admission is by free
# memory; bounded heavy slots; Kevin rejected any percentage-based killer.

MEMGUARD_ALLOC = ("import sys\nchunks = []\ntry:\n    while len(chunks) < 40:\n"
                  "        chunks.append(bytearray(50 * 1024 * 1024))\nexcept MemoryError:\n    sys.exit(3)\n")


def check_memguard(tmp: Path) -> None:
    import ast
    import health
    import memguard as mg
    import scheduler
    import worker
    from argparse import Namespace

    if sys.platform != "win32":
        return
    state = tmp / "memguard"
    (state / "tmp").mkdir(parents=True)
    log = state / "guard.log"
    cfg = dict(mg.DEFAULTS)
    MB = mg.MB

    # 1. Light needs 512 MB headroom above the 2048 MB owner floor, independent of its cap.
    #    Heavy is lowered to fit (never below 2048), and running heavy reservations count as used.
    assert mg.plan_cap(False, 4096, cfg) == 2048
    assert mg.plan_cap(True, 9000, cfg) == 5120 and mg.plan_cap(True, 6000, cfg) == 3952
    assert mg.plan_cap(True, 4096, cfg) == 2048 and mg.plan_cap(True, 9000, cfg, cap_mb=3000) == 3000
    assert mg.plan_cap(False, 6000, cfg, cap_mb=1024, reserved_mb=2900) == 1024
    assert mg.plan_cap(False, 4600, cfg) == 2048 and mg.plan_cap(False, 2560, cfg) == 2048
    for heavy, avail, reserved in ((False, 2559, 0), (True, 4095, 0), (False, 4500, 2000)):
        try:
            mg.plan_cap(heavy, avail, cfg, reserved_mb=reserved)
            raise AssertionError(f"admitted heavy={heavy} at {avail} MB available, {reserved} MB reserved")
        except mg.Refused as e:
            assert f"only {avail} MB" in str(e), e
    for browser in (False, True):
        try:
            mg.plan_cap(True, 9000, cfg, cap_mb=800, browser=browser)
            raise AssertionError("admitted a cap below the heavy minimum")
        except mg.Refused as e:
            assert "800 MB" in str(e) and "--cap-mb 2048 or higher" in str(e), e
    assert mg.looks_heavy("Lamplit ep 2: render the video") and mg.looks_heavy("Kokoro TTS for ep 3", "x")
    assert not mg.looks_heavy("Research brief", "mentions ffmpeg and Blender render times")   # brief words alone
    assert not mg.looks_heavy("Check the rendered pages", "fix the listing")
    assert not mg.looks_heavy("x", "cut frames with ffmpeg\n<!-- memguard: light -->")
    assert mg.looks_heavy("x", "memguard: heavy\nmemguard: light") and mg.looks_heavy("x", "<!-- memguard: heavy -->")

    # Use a fixture so local guard settings cannot change the admission test thresholds.
    # Idle/locked lowers the floor. A return below (or at) the present floor blocks scheduling before Job().
    guard = dict(min_free_mb=2048, min_free_mb_away=512, owner_idle_minutes=10, light_job_memory_mb=3072)
    (state / "config.json").write_text(json.dumps({"guard": guard}), encoding="utf-8")
    row = dict(registry="owner-test", title="owner test", heavy=False, priority="normal", queued_since=time.time())
    with (patch.object(mg, "HERE", state), patch.object(mg, "session_locked", return_value=False) as locked,
          patch.object(mg, "idle_seconds", return_value=601) as idle,
          patch.object(mg, "available_mb", return_value=1600) as memory,
          patch.object(mg.HeavyLock, "holder", return_value={}),
          patch.object(mg, "Job") as job, patch.object(mg, "log") as events):
        away = mg.settings()
        assert not mg.owner_present() and away["min_free_mb"] == 512
        assert mg.plan_cap(False, 1600, away) == 3072 and "owner away since" in mg.owner_status()
        idle.return_value = 5
        assert mg.owner_present() and mg.settings()["min_free_mb"] == 2048
        for avail in (1600, 2048):
            memory.return_value = avail
            with scheduler.locked(state):
                try:
                    scheduler.admit_locked(state, row, [row])
                    raise AssertionError("admitted before the present floor recovered")
                except mg.Refused as exc:
                    assert "admissions paused" in str(exc)
        job.assert_not_called()
        assert events.call_args.args[0] == "OWNER-HOLD" and "admissions paused" in mg.owner_status()
        assert mg.plan_cap(False, 2560, mg.settings()) == 3072
        locked.return_value = True
        assert not mg.owner_present() and mg.settings()["min_free_mb"] == away["min_free_mb"]
        for probe in (locked, idle):
            probe.side_effect = OSError("unavailable")
            assert mg.owner_present() and mg.settings()["min_free_mb"] == 2048
            probe.side_effect = None

    # 2. Real heavy byte-range locks and Job Objects. The second needs its minimum cap plus the current
    #    floor after reserving the first job's headroom. Each running job gets its own reservation limit.
    lock_path = state / "heavy.lock"
    with (patch.object(mg, "HEAVY_LOCK", lock_path), patch.object(mg, "LOG", log),
          patch.object(mg, "settings", return_value=dict(cfg)) as settings):
        assert cfg["max_heavy"] == 2
        first = mg.admit("render A", heavy=True, avail=6000)
        second = None
        try:
            holders = mg.HeavyLock.holder()
            assert first[0].cap_mb == 3952 and holders[0]["title"] == "render A"
            assert holders.keys() == {0} and first[1].slot == 0
            assert mg.reserved_mb() == cfg["heavy_reserve_max_mb"] == 1536
            first[1].update(used_mb=3500)
            assert mg.reserved_mb() == 452
            first[1].update(used_mb=0)

            now = time.time()
            aged = dict(registry="heavy", title="render C", heavy=True, priority="normal",
                        queued_since=now - scheduler.HEAVY_WAIT - 1)
            light = dict(registry="light", title="light", heavy=False, priority="high", queued_since=now)
            for floor, available in ((2048, 4096), (512, 4095)):
                settings.return_value = dict(cfg, min_free_mb=floor, owner_away_estimated=False,
                                             owner_away_since=now if floor == 512 else None)
                assert scheduler.reason(aged, [aged, light], available, settings.return_value, now).startswith(
                    "waiting for memory")
                assert "queued over 10 minutes" in scheduler.reason(
                    light, [aged, light], available, settings.return_value, now)
                try:
                    mg.admit("render B short", heavy=True, avail=available)
                    raise AssertionError("admitted another heavy job below its minimum plus floor and reservation")
                except mg.Refused as e:
                    assert "1536 MB more is held" in str(e), e
                assert mg.HeavyLock.holder().keys() == {0}, "memory refusal leaked a slot"

            # At 4096 MB the owner-away floor fits exactly: 1536 held + 2048 cap + 512 free.
            second = mg.admit("render B", heavy=True, avail=4096)
            holders = mg.HeavyLock.holder()
            assert second[0].cap_mb == 2048 and second[1].slot == 1
            assert {slot: h["title"] for slot, h in holders.items()} == {0: "render A", 1: "render B"}
            assert [h["cap_mb"] for h in holders.values()] == [3952, 2048]
            assert mg.reserved_mb() == 3072
            # A light job must also leave both reservations intact.
            assert scheduler.reason(light, [light], 4095, settings.return_value, now).startswith("waiting for memory")
            waiting = "waiting for a heavy slot (2/2 in use)"
            assert scheduler.reason(aged, [aged, light], 9000, settings.return_value, now) == waiting
            assert scheduler.reason(light, [aged, light], 9000, settings.return_value, now) == ""
            try:
                mg.admit("render C", heavy=True, avail=20000)
                raise AssertionError("admitted a third heavy job with both slots locked")
            except mg.Refused as e:
                assert str(e) == waiting, e
            with (patch.object(worker, "STATE", state), patch.object(worker, "read_usage", return_value={}),
                  patch.object(worker, "active_workers", return_value=[])):
                slots_line = "Heavy slots: 2/2 in use"
                assert slots_line in list(worker.queue_lines([]))
                assert slots_line in worker.usage_text()
            status = mg.status()
            assert "slot 1: render A" in status and "slot 2: render B" in status, status
        finally:
            try:
                mg.finish(*first)
                if second is not None:
                    assert mg.HeavyLock.holder().keys() == {1} and mg.reserved_mb() == 1536
            finally:
                if second is not None:
                    mg.finish(*second)
        assert mg.HeavyLock.holder() == {} and mg.reserved_mb() == 0

        # If metadata is missing, an occupied byte still counts and gets the full reservation.
        unknown = mg.HeavyLock()
        unknown.acquire({})
        try:
            assert mg.HeavyLock.holder() == {0: {}} and mg.reserved_mb() == 1536
        finally:
            unknown.release()

        # A separate process can exit without clearing its metadata. Its OS lock must go away anyway.
        crash = ("import os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import memguard as mg; "
                 "h = mg.HeavyLock(Path(sys.argv[2])); "
                 "h.acquire(dict(pid=os.getpid(), born=mg.created_at(os.getpid()), title='stale')); os._exit(0)")
        subprocess.run([sys.executable, "-B", "-c", crash, str(HERE), str(lock_path)],
                       check=True, timeout=10, creationflags=NO_WINDOW)
        assert b"stale" in lock_path.read_bytes() and mg.HeavyLock.holder() == {}
        text = log.read_text(encoding="utf-8")
        assert "ADMIT render B (heavy): cap 2048 MB" in text and "REFUSE render C (heavy)" in text, text

    # 3. A real job: the limits are set at creation (cap, below-normal CPU, kill-on-close, no breakaway), a child
    #    started through WorkerRun.spawn is inside it with low memory priority, a child allocating past the cap
    #    is stopped by the cap while the system stays fine, and ending the run ends everything left in the job.
    with patch.object(mg, "LOG", log), patch.object(mg, "STATE", state):
        before = mg.available_mb()
        job = mg.Job(300, "selftest job")
        try:
            lim = job.limits().BasicLimitInformation
            assert lim.LimitFlags & mg.LIMIT_JOB_MEMORY and lim.LimitFlags & mg.LIMIT_KILL_ON_JOB_CLOSE
            assert lim.LimitFlags & mg.LIMIT_PRIORITY_CLASS and lim.PriorityClass == mg.BELOW_NORMAL
            assert not lim.LimitFlags & (mg.LIMIT_BREAKAWAY_OK | mg.LIMIT_SILENT_BREAKAWAY_OK)
            assert job.limits().JobMemoryLimit == 300 * MB
            hog = job.spawn([sys.executable, "-c", MEMGUARD_ALLOC], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
            assert hog.wait(60) == 3, "a child allocated 2 GB inside a 300 MB job"
            assert mg.available_mb() > before - 1000
            for _ in range(20):   # the cap message arrives on the job's completion port
                if job.cap_hit:
                    break
                time.sleep(0.1)
            assert job.cap_hit and 250 <= job.peak_mb() <= 360, (job.cap_hit, job.peak_mb())
            blas = "import os, sys; sys.exit(int(os.environ['OPENBLAS_NUM_THREADS']))"
            assert job.spawn([sys.executable, "-c", blas], creationflags=NO_WINDOW).wait(30) == 2
            assert job.spawn([sys.executable, "-c", blas], env=dict(os.environ, OPENBLAS_NUM_THREADS="5"),
                             creationflags=NO_WINDOW).wait(30) == 5
            run = worker.WorkerRun("c" * 32, "Guard check")
            run.job = job
            with (patch.object(worker, "ROOT", tmp / "no-stop-here"), patch.object(worker, "STATE", state),
                  patch.object(worker, "WORKERS", state / "workers")):
                sleeper = run.spawn([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=NO_WINDOW)
                assert sleeper.pid in job.pids(), "WorkerRun.spawn started a process outside the job"
                assert mg.memory_priority(sleeper.pid) == mg.MEMORY_PRIORITY_LOW
                line = run.end_guard()   # the agent "finished" but left a background process
            assert sleeper.poll() is not None and run.job is None, "ending the run left its process running"
            assert "memory cap hit" in line and "ended with the job" in line, line
            assert run.end_guard() == line   # idempotent
        finally:
            if not job._closed:
                mg.finish(job)
        try:
            worker.WorkerRun("d" * 32, "x").spawn(["x"], creationflags=NO_WINDOW)
            raise AssertionError("WorkerRun.spawn started a process with no memory-guard job")
        except RuntimeError:
            pass

    # 4. The standalone runner: same cap, the child's exit code back, "memory cap hit" printed.
    err = io.StringIO()
    with patch.object(mg, "LOG", log), patch.object(mg, "ROOT", tmp / "no-stop-here"), \
            patch.object(mg, "STATE", state), patch.object(mg, "available_mb", return_value=100000), patch("sys.stderr", err):
        rc = mg.main(["run", "--cap-mb", "300", "--title", "selftest hog", "--", sys.executable, "-c", MEMGUARD_ALLOC])
        assert rc == 3 and "memory cap hit" in err.getvalue(), (rc, err.getvalue())
        assert mg.main(["run", "--", sys.executable, "-c", "raise SystemExit(7)"]) == 7
    # Use the same fixed admission policy as the boundary checks above, regardless of owner presence.
    with (patch.object(mg, "LOG", log), patch.object(mg, "ROOT", tmp / "no-stop-here"),
          patch.object(mg, "STATE", state), patch.object(mg, "settings", return_value=cfg),
          patch.object(mg, "available_mb", return_value=2559), patch("sys.stderr", err)):
        assert mg.main(["run", "--", sys.executable, "-c", "0"]) == mg.REFUSED_EXIT and "REFUSED" in err.getvalue()

    with (patch.object(mg, "ROOT", tmp / "no-stop-here"), patch.object(mg, "settings", return_value=cfg),
          patch.object(mg, "in_heavy_job", return_value=False), patch.object(scheduler, "admit_locked") as admit,
          redirect_stderr(io.StringIO()) as invalid):
        assert mg.main(["run", "--heavy", "--cap-mb", "800", "--", "ffmpeg", "-version"]) == mg.REFUSED_EXIT
        assert "heavy cap of 800 MB" in invalid.getvalue() and "--cap-mb 2048 or higher" in invalid.getvalue()
        assert "waiting for memory" not in invalid.getvalue()
        admit.assert_not_called()

    bundled = str(state / "bundled-ffmpeg.exe")
    imageio = Mock()
    imageio.get_ffmpeg_exe.return_value = bundled
    with patch.dict(sys.modules, {"imageio_ffmpeg": imageio}), patch.object(mg.shutil, "which") as which:
        which.return_value = str(state / "path-ffmpeg.exe")
        assert mg._resolve_exe("ffmpeg") == which.return_value
        which.return_value = None
        for exe in ("ffprobe", r".\ffmpeg.exe", "other"):
            assert mg._resolve_exe(exe) == exe
        imageio.get_ffmpeg_exe.assert_not_called()
        assert mg._resolve_exe("FFmpeg.exe") == bundled
        imageio.get_ffmpeg_exe.side_effect = RuntimeError("not installed")
        assert mg._resolve_exe("ffmpeg") == "ffmpeg"

    # 5. Workers: --heavy or a render/TTS brief asks for a heavy job, a refusal never starts the agent and is
    #    reported, and the guard line lands in the result.
    req = dict(title="Render ep 2", brief="render it", heavy=True, cap_mb=None, claude_api=False, zen=False,
               free=False, gemini=False, model=None, effort=None, no_wait=True)
    (state / "tmp" / f"worker-{'f' * 32}.json").write_text(json.dumps(req), encoding="utf-8")
    with (patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "STATE", state),
          patch.object(worker, "RESULTS", state / "results"), patch.object(worker, "ROOT", tmp / "no-stop-here"),
          patch.object(worker.nowindow, "install"), patch.object(worker, "perform") as perform,
          patch.object(worker.discord, "new_thread") as create,
          patch.object(worker, "WRAPUP", state / "wrapup"), patch.object(mg, "LOG", log),
          patch.object(mg, "available_mb", return_value=1000)):
        assert worker.run_detached("f" * 32) == 4
        perform.assert_not_called()
        create.assert_not_called()
        row = json.loads((state / "results" / f"{'f' * 32}.json").read_text(encoding="utf-8"))
        assert "REFUSED (memory guard)" in row["report"] and not row["memory_cap_hit"], row
        assert "use without --no-wait to queue" in row["report"], row

    # 5b. The Dec 8 failure: the agent exits by itself (budget hit) and leaves a background process behind. The
    #     worker's end must end it too, and the report must say so.
    left = state / "left.pid"
    agent = ("import subprocess, sys\n"
             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], creationflags=0x08000000)\n"
             f"open({str(left)!r}, 'w').write(str(p.pid))\n")

    import _winapi
    handles = []

    def perform(a, brief, run):
        assert run.spawn([sys.executable, "-c", agent], creationflags=NO_WINDOW).wait(30) == 0
        handles.append(_winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(left.read_text(encoding="utf-8"))))
        assert _winapi.WaitForSingleObject(handles[0], 0) == _winapi.WAIT_TIMEOUT   # still running
        print("Agent done (budget reached).")
        return 1

    req = dict(req, title="Agent leaves a render behind", brief="write the file", heavy=False)
    (state / "tmp" / f"worker-{'9' * 32}.json").write_text(json.dumps(req), encoding="utf-8")
    report = state / "results" / f"{'9' * 32}.json"
    thread_id = "render-workflow"

    def create_workflow(role, title, message, *, on_create):
        assert role == "workflows" and message == "Working."
        assert title == "\U0001f6e0 Agent leaves a render behind · codex · working"
        on_create(thread_id)
        return thread_id, [thread_id]

    with (patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "STATE", state),
          patch.object(worker, "RESULTS", state / "results"), patch.object(worker, "ROOT", tmp / "no-stop-here"),
          patch.object(worker.nowindow, "install"), patch.object(worker, "perform", side_effect=perform),
          patch.object(worker.discord, "new_thread", side_effect=create_workflow) as create,
          patch.object(worker.discord, "post_to") as post, patch.object(worker.discord, "edit_thread") as edit,
          patch.object(mg, "LOG", log), patch.object(mg, "HEAVY_LOCK", state / "test-heavy.lock"),
          patch.object(mg, "available_mb", return_value=100000)):
        assert worker.run_detached("9" * 32) == 1, report.read_text("utf-8")
    assert handles, "the fake agent did not start: " + (state / "results" / f"{'9' * 32}.json").read_text("utf-8")
    try:
        assert _winapi.WaitForSingleObject(handles[0], 5000) == _winapi.WAIT_OBJECT_0, \
            "the agent's background process outlived the worker"
    finally:
        _winapi.CloseHandle(handles[0])
    row = json.loads((state / "results" / f"{'9' * 32}.json").read_text(encoding="utf-8"))
    assert "[guard] 1 process(es) still running at the end were ended with the job (python.exe)" in row["report"], row
    assert row["workflow_thread_id"] == thread_id
    create.assert_called_once()
    post.assert_called_once()
    assert post.call_args.args[0] == thread_id and "**Failed**" in post.call_args.args[1]
    assert post.call_args.args[1].endswith(" · exit 1")
    edit.assert_called_once_with(thread_id, name="❌ Agent leaves a render behind · codex · working",
                                 archived=True, locked=True)

    # 6. Orphan sweep uses fake handles and isolated registry state. Only a verified live chain may be swept,
    #    leaf first. Reused/exited parents, worker and runner launchers, and other Job Objects are protected.
    import process_guard as pg
    P = pg.Process
    table = {100: P(100, 4, "python.exe"), 101: P(101, 4, "conhost.exe"), 103: P(103, 4, "python.exe"),
             200: P(200, 100, "ffmpeg.exe"), 300: P(300, 101, "notepad.exe"), 301: P(301, 102, "notepad.exe"),
             302: P(302, 103, "notepad.exe"), 400: P(400, 100, "old.exe"), 500: P(500, 200, "python.exe"),
             **{p: P(p, 100, "msedge.exe") for p in (600, 601, 602, 603, 605)},
             604: P(604, 600, "crashpad.exe"), **{p: P(p, 100, "python.exe") for p in range(700, 708)}}
    born = {100: 40.0, 101: 55.0, 102: 40.0, 103: 40.0, 200: 50.0, 301: 61.0, 400: 5.0, 500: 70.0}
    registry = state / "sweep-workers"
    registry.mkdir()
    for pid, registered_born in ((700, 60.0), (706, 50.0)):
        (registry / f"{pid}.json").write_text(json.dumps({"pid": pid, "born": registered_born}), encoding="utf-8")
    profile = Path.home() / ".autarch-secrets" / "edge-profile"
    own_flag = f"--user-data-dir={profile}"
    marker = "NOT_A_REAL_SECRET_123"
    args = {p: [proc.image, "render.py"] for p, proc in table.items() if p not in (601, 705)}
    args.update({200: ["ffmpeg.exe", "-i", marker], 600: ["msedge.exe", f"https://example.test/?token={marker}"],
                 602: ["msedge.exe", own_flag + "-other"], 603: ["msedge.exe", own_flag],
                 605: ["msedge.exe", own_flag, r"/user-data-dir=C:\other"],
                 701: ["python.exe", "-B", r"C:\Autarch\autarch\WORKER.py"],
                 702: ["python.exe", "-u", "autarch/run.py"]})
    parent = mg.command_label("python.exe", ["python.exe", "autarch/worker.py", "--key", marker])
    killed = []
    late_checks = []

    def final_snapshot():
        # The first snapshot missed the recycled conhost. The unrelated child is
        # newer than both instances, so an age check alone would let it through.
        return {p: proc for p, proc in table.items() if p != 101}

    def wait_for_process(pid, _ms):
        if pid == 103:
            # This matching parent exits only after its first liveness probe.
            late_checks.append(pid)
            if len(late_checks) > 1:
                return 0
        return 0 if pid == 102 or pid in killed else pg.WAIT_TIMEOUT

    membership_checks = {}

    def is_in_job(pid, job_handle, result):
        assert job_handle is None, "sweep must query membership in any Job Object"
        membership_checks[pid] = membership_checks.get(pid, 0) + 1
        result._obj.value = pid == 703 or (pid == 707 and membership_checks[pid] > 1)
        return pid != 704  # membership could not be read

    with (patch.object(pg, "snapshot", side_effect=[final_snapshot(), table]),
          patch.object(pg, "arguments", side_effect=lambda pids: {p: args[p] for p in pids if p in args}),
          patch.object(mg, "_with_process", side_effect=lambda pid, _access, fn: fn(pid)),
          patch.object(mg, "_created_at", side_effect=lambda pid: born.get(pid, 60.0)),
          patch.object(mg, "WaitForSingleObject", side_effect=wait_for_process),
          patch.object(mg, "_image", side_effect=lambda pid: table[pid].image),
          patch.object(mg, "IsProcessInJob", side_effect=is_in_job), patch.object(mg, "log") as events,
          patch.object(mg, "TerminateProcess", side_effect=lambda pid, _code: killed.append(pid) or True)):
        got = mg.sweep_orphans({(100, 40.0): parent, (101, 40.0): "conhost.exe",
                                (102, 40.0): "", (103, 40.0): ""}, "selftest", registry)
    assert 300 not in killed, "reused parent PID authorized a kill"
    assert 700 not in killed, "registered worker PID and birth were ignored"
    assert 200 in killed and 500 in killed and killed.index(500) < killed.index(200), "verified escape was not swept"
    assert sorted(p for p, _ in got) == sorted(killed) == [200, 500, 603, 706], got
    rows = [call.args for call in events.call_args_list]
    assert {int(re.search(r"\bpid=(\d+)", line)[1]) for event, line in rows if event == "SUSPECT"} == {
        300, 301, 302, 400, 700, 701, 702, 703, 704, 705, 707}
    assert {int(re.search(r"\bpid=(\d+)", line)[1]) for event, line in rows if event == "ORPHAN-PROTECTED"} == {
        600, 601, 602, 605}
    assert any(event == "ORPHAN-KILL" and "pid=200 parent_pid=100 parent_command=python.exe autarch/worker.py" in line
               for event, line in rows), rows
    assert any(event == "ORPHAN-KILL" and "pid=500 parent_pid=200 parent_command=ffmpeg.exe" in line
               for event, line in rows), rows
    assert all(marker not in line for _, line in rows), rows
    assert not mg.autarch_edge(["msedge.exe", "--", own_flag])
    assert not mg.autarch_edge(["msedge.exe", "--user-data-dir", str(profile)])
    assert mg.autarch_edge(["msedge.exe", f"--user-data-dir={profile.resolve()}"])
    with (patch.object(mg, "_with_process", side_effect=lambda _pid, _access, fn: fn(7)),
          patch.object(mg, "_live_birth", return_value=9.0), patch.object(mg, "_image", return_value="msedge.exe"),
          patch.object(mg, "TerminateProcess") as terminate):
        assert not mg.kill_pid(7, 8.0, "msedge.exe", lambda: True) and not terminate.called, "recycled candidate"
        assert not mg.kill_pid(7, 9.0, "python.exe", lambda: True) and not terminate.called, "changed image"

    # No browser is started. The child actually invokes webbrowser with the inherited
    # setting, but patches its Windows fallback so a regression cannot open Kevin's Edge.
    env = worker.worker_environment(dict(os.environ, browser="owner-browser", rclone_auth_no_open_browser="false"),
                                    "browser-selftest", "director")
    assert "browser" not in env and "rclone_auth_no_open_browser" not in env
    assert worker.PARENT_RUN_ID_ENV not in worker.worker_environment(env, "top-level")
    probe = ("import os, webbrowser\n"
             "def unexpected(*args): raise AssertionError('default browser fallback')\n"
             "os.startfile = unexpected\n"
             "assert os.environ['RCLONE_AUTH_NO_OPEN_BROWSER'] == 'true'\n"
             "assert os.environ['AUTARCH_RUN_ID'] == 'browser-selftest'\n"
             "assert os.environ['AUTARCH_PARENT_RUN_ID'] == 'director'\n"
             "assert webbrowser.open('https://example.invalid/?a=b&c=d')\n")
    test = subprocess.run([sys.executable, "-B", "-c", probe], env=env, creationflags=NO_WINDOW,
                          timeout=10, capture_output=True)
    assert test.returncode == 0, "worker browser no-op failed or attempted Windows default browser fallback"

    # 7. health.py reports cap hits, orphans and survivors from guard.log, not routine admissions.
    lines = ["[2026-12-09T01:00:00Z] ADMIT worker x (light): cap 2048 MB, 6000 MB available",
             "[2026-12-09T01:00:01Z] CAP-HIT worker x: the job reached its 2048 MB memory cap",
             "[2026-12-09T01:00:02Z] ORPHAN worker x: killed 1 orphan process(es) outside the job: ffmpeg.exe",
             "[2026-12-09T01:00:03Z] STUCK worker x: 1 process(es) still in the job after termination: 9"]
    got = [(p, m.split(":")[0]) for _, p, _, m in health.guard_events(lines)]
    assert got == [(2, "Memory cap hit"), (1, "Orphaned processes found and killed after a guarded job"),
                   (0, "Processes survived the end of a guarded job")], got
    assert "guard.log" in health.LOGS

    # 8. Nothing kills by a system-wide memory percentage, and the guard kills only in its own job's end
    #    (Kevin, 2026-12-08: an idle PC sits at 70-76%, so a percent threshold would fire constantly).
    kills = {"TerminateJobObject": {"terminate"}, "kill_pid": {"sweep_orphans"}, "TerminateProcess": {"kill_pid"}}
    found = set()
    for path in sorted(HERE.glob("*.py")):
        if path.name == "selftest.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("dwMemoryLoad", "memory_percent", "percent"), \
                    f"{path.name}:{node.lineno} reads a memory percentage"
            if isinstance(node, ast.Name):
                assert node.id != "virtual_memory", f"{path.name}:{node.lineno} reads psutil memory percentages"
        if path.name == "memguard.py":
            for fn in ast.walk(tree):
                if isinstance(fn, ast.FunctionDef):
                    for call in ast.walk(fn):
                        if isinstance(call, ast.Call):
                            name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
                            if name in kills:
                                assert fn.name in kills[name], f"memguard.{fn.name} calls {name}"
                                found.add(name)
    assert found == set(kills), found


def check_health_acks(tmp: Path) -> None:
    import health

    state = tmp / "health-acks"
    state.mkdir()
    log = state / "guard.log"
    log.write_text("[2026-12-10T20:00:00Z] ORPHAN past orphan\n"
                   "[2026-12-10T20:00:00Z] CAP-HIT unrelated cap\n"
                   "[2026-12-10T20:00:01Z] ORPHAN later orphan\n", encoding="utf-8")
    now = datetime.fromisoformat("2026-12-10T21:00:00Z").timestamp()
    with patch.object(health.time, "time", return_value=now), redirect_stdout(io.StringIO()) as out:
        assert health.main(["--ack", "ORPHAN", "--until", "2026-12-10T15:00:00-05:00"], state=state) == 0
        assert health.main(["--ack", "cap-hit"], state=state) == 0
        assert "Acknowledged orphan through 2026-12-10T20:00:00+00:00" in out.getvalue()
    assert not (state / "health.json").exists(), "acknowledgement advanced the ordinary log checkpoint"
    acks = health.load_acks(state, now)
    assert acks == {"orphan": now - 3600, "cap-hit": now}

    # Check both initial/incremental scans and --all. Older acknowledged lines
    # cannot mask a new occurrence, a different kind, or an undated warning.
    events = []

    def add(priority, message):
        events.append(message)

    (state / "runner.err.log").write_text("RuntimeError: undated failure\n", encoding="utf-8")
    os.utime(state / "runner.err.log", (now, now))
    offsets = health.log_events(state, {}, now, True, add, {"orphan": acks["orphan"], "runner-traceback": now})
    assert len(events) == 3 and not any("past orphan" in e for e in events), events
    assert any("unrelated cap" in e for e in events) and any("later orphan" in e for e in events), events
    assert any("undated stderr" in e for e in events), events
    events.clear()
    with log.open("a", encoding="utf-8") as f:
        f.write("[2026-12-10T21:00:00Z] CAP-HIT last acknowledged cap\n"
                "[2026-12-10T21:00:01Z] CAP-HIT new cap\n")
    health.log_events(state, {"logs": offsets, "last_check": now}, now + 1, False, add, acks)
    assert len(events) == 1 and "new cap" in events[0], events


def check_nested_memguard(tmp: Path) -> None:
    import memguard as mg
    import scheduler
    import worker

    state = tmp / "nested-memguard"
    (state / "workers").mkdir(parents=True)
    log = state / "guard.log"
    cfg = dict(mg.DEFAULTS)
    # Each fresh Python process must point at the fixture, never at the live guard files.
    setup = f"""\
import os, sys
from pathlib import Path
sys.path.insert(0, {str(HERE)!r})
import memguard as mg
import scheduler
state = mg.STATE = mg.ROOT = Path({str(state)!r})
mg.HEAVY_LOCK = state / "heavy.lock"
mg.LOG = state / "guard.log"
mg.settings = lambda: {cfg!r}
mg.available_mb = lambda: 16000
"""

    def nested_cmd(parent, title, *, reuse, foreign_marker=None):
        holders = [parent] if reuse else [parent, "run " + title]
        probe = setup + f"""\
assert mg.in_heavy_job(), "the command is not inside a heavy Job Object"
assert sorted(h["title"] for h in mg.HeavyLock.holder().values()) == {sorted(holders)!r}
assert mg.reserved_mb() == {len(holders) * cfg['heavy_reserve_max_mb']}
sys.exit(7)
"""
        cmd = ["run", "--heavy", "--title", title]
        if reuse:
            cmd += ["--cap-mb", "64"]   # valid CLI input, but too small for a new heavy job
        cmd += ["--", sys.executable, "-B", "-c", probe]
        check = setup + f"""\
if {foreign_marker is not None}:
    os.environ[mg.HEAVY_JOB_ENV] = {foreign_marker!r}
assert mg.in_heavy_job() == {reuse}
if {reuse}:
    def unexpected(*args, **kwargs):
        raise AssertionError("nested heavy run attempted a fresh admission or Job Object")
    scheduler.admit_locked = mg.Job = unexpected
starts = scheduler.read(state)["starts"]
rc = mg.main({cmd!r})
assert rc == 7, rc
if {reuse}:
    assert scheduler.read(state)["starts"] == starts, "nested run reserved admission headroom"
else:
    assert scheduler.read(state)["starts"][-1] not in starts, "light parent skipped admission"
assert [h["title"] for h in mg.HeavyLock.holder().values()] == [{parent!r}]
sys.exit(rc)
"""
        return [sys.executable, "-B", "-c", check]

    with (patch.object(mg, "STATE", state), patch.object(mg, "ROOT", state),
          patch.object(mg, "LOG", log), patch.object(mg, "HEAVY_LOCK", state / "heavy.lock"),
          patch.object(mg, "settings", return_value=cfg), patch.object(mg, "available_mb", return_value=16000),
          patch.object(worker, "STATE", state), patch.object(worker, "ROOT", state),
          patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "WRAPUP", state / "wrapup")):
        heavy = worker.WorkerRun("a" * 32, "Render parent")
        light = worker.WorkerRun("b" * 32, "Light parent")
        try:
            assert heavy.guard(argparse.Namespace(title="Render parent"), "") is None
            cmd = nested_cmd("Render parent", "worker step", reuse=True)
            assert heavy.spawn(cmd, creationflags=NO_WINDOW).wait(30) == 7
            assert light.guard(argparse.Namespace(title="Light parent"), "") is None and light.lock is None
            # A copied marker naming a real heavy job is not proof of membership in that job.
            cmd = nested_cmd("Render parent", "light step", reuse=False, foreign_marker=heavy.job.heavy_job_name)
            assert light.spawn(cmd, creationflags=NO_WINDOW).wait(30) == 7
        finally:
            light.cleanup()
            heavy.cleanup()
        assert mg.HeavyLock.holder() == {}
        cmd = nested_cmd("run standalone parent", "standalone step", reuse=True)
        assert mg.main(["run", "--heavy", "--title", "standalone parent", "--", *cmd]) == 7
        assert mg.HeavyLock.holder() == {} and mg.reserved_mb() == 0

    events = log.read_text(encoding="utf-8")
    for title in ("worker step", "standalone step"):
        assert f"NESTED run {title} (heavy): reusing the parent job's heavy slot and memory cap" in events, events
        assert f"ADMIT run {title}" not in events, events
    assert "ADMIT run light step (heavy)" in events and "NESTED run light step" not in events, events


def check_wait_results(tmp: Path) -> None:
    import wait

    state = tmp / "wait-results"
    results = state / "workers" / "runs" / "results"
    results.mkdir(parents=True)
    now = time.time()
    older, first, second, later = (c * 32 for c in "abcd")

    def finish(run_id, title, ok, at=now):
        path = results / f"{run_id}.json"
        path.write_text(json.dumps({"finished": at, "title": title, "ok": ok,
                                    "report": "full report stays on disk"}), encoding="utf-8")
        os.utime(path, (at, at))

    finish(older, "historical", True, now - wait.FIRST_WAIT_LOOKBACK - 60)
    finish(first, "Research", True)
    finish(second, "Build", False)
    with (patch.object(wait, "STATE", state), patch.object(wait, "ROOT", tmp),
          patch.object(sys, "argv", ["wait.py"]), redirect_stdout(io.StringIO()) as output):
        with patch.object(wait.time, "sleep") as slept:
            assert wait.main() == 0
            slept.assert_not_called()  # both completed before wait started
        assert output.getvalue().splitlines() == [
            "Workers finished:", f"ok | Research | {first}", f"failed | Build | {second}",
        ]

    def finish_during_wait(_):
        finish(later, "Late result", True, now - 1)

    # A separate invocation uses the disk checkpoint. No repeats, and no timestamp
    # high-water mark that could miss a result file published late.
    with (patch.object(wait, "STATE", state), patch.object(wait, "ROOT", tmp),
          patch.object(sys, "argv", ["wait.py"]), redirect_stdout(io.StringIO()) as output,
          patch.object(wait.time, "sleep", side_effect=finish_during_wait) as slept):
        assert wait.main() == 0
        slept.assert_called_once()
        assert output.getvalue().splitlines() == ["Workers finished:", f"ok | Late result | {later}"]


def check_scheduler(tmp: Path) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import memguard as mg
    import scheduler
    import wait
    import worker

    state = tmp / "scheduler"
    workers = state / "workers"
    workers.mkdir(parents=True)
    with (patch.object(worker, "STATE", state), patch.object(worker, "WORKERS", workers),
          patch.object(worker, "WRAPUP", state / "wrapup"), patch.object(worker, "ROOT", tmp),
          patch.object(mg, "HERE", state),  # exercise the default thresholds, not the live guard config
          patch.object(mg, "HEAVY_LOCK", state / "heavy.lock"), patch.object(mg, "LOG", state / "guard.log"),
          patch.object(mg, "_away_since", return_value=(None, False)),
          patch.object(mg, "available_mb", return_value=1000) as memory, patch.object(wait, "STATE", state)):
        def request(name, priority="normal", heavy=False):
            run = worker.WorkerRun(name, name)
            args = argparse.Namespace(title=name, brief="text", heavy=heavy, priority=priority)
            assert "waiting for" in run.guard(args, args.brief) and run.job is None
            assert json.loads(run.registry.read_text())["status"] == "queued"
            return run, args

        first, a = request("first", "low")
        high, b = request("high", "high")
        later, c = request("later", "high")
        memory.return_value = 2560
        assert "high (high priority)" in first.guard(a, a.brief)
        assert "high (high priority)" in later.guard(c, c.brief)
        assert high.guard(b, b.brief) is None and high.job.cap_mb == 2048
        try:
            assert "waiting for memory" in later.guard(c, c.brief)
        finally:
            high.cleanup()
        memory.return_value = 1000
        heavy, d = request("Render", heavy=True)
        heavy.record["queued_since"] -= 3601
        heavy.register()
        assert wait.overdue_notice(wait.workers()).startswith("1 workers queued over an hour")
        assert wait.overdue_notice(wait.workers()) is None
        memory.return_value = 3500
        # No heavy job of ours is running, so draining cannot free memory: light work proceeds (Dec 11 deadlock).
        assert later.guard(c, c.brief) is None
        memory.return_value = 8000
        assert heavy.guard(d, d.brief) is None and heavy.lock is not None
        heavy.cleanup()
        assert wait.overdue_notice(wait.workers()) is None
        for run in (first, later):
            run.cleanup()

        # Both polls see room for exactly one light worker. The loser must consult the winner's grant.
        memory.return_value = 1000
        pair = [request("one"), request("two")]
        barrier = threading.Barrier(2)
        def poll(item):
            run, args = item
            barrier.wait(timeout=5)
            return run.guard(args, args.brief)
        with scheduler.locked(state):
            scheduler.save(state, {})
        memory.return_value = 2560
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(poll, pair))
            assert results.count(None) == 1 and pair[0][0].job is not None, results
            assert "waiting for memory" in pair[1][0].guard(pair[1][1], "text")
            after_window = time.time() + scheduler.BURST_SECONDS + 1
            with patch.object(time, "time", return_value=after_window):
                assert pair[1][0].guard(pair[1][1], "text") is None
        finally:
            for run, _ in pair:
                run.cleanup()

        # Exercise the retry loop, including cancellation before the next admission and post reuse.
        for control in ("recover", "stop", "wrap"):
            memory.return_value = 1000
            run = worker.WorkerRun(control, control)
            args = argparse.Namespace(title=control, brief="small task", kb="worker-ops")
            def queued(role, title, message, on_create):
                assert "Queued: waiting for memory" in message
                assert run.job is None and run.record["status"] == "queued"
                assert "small task" not in message
                on_create("123")
                if control == "stop":
                    worker.stop_path(control).touch()
                elif control == "wrap":
                    worker.wrap_up(control, None)
                memory.return_value = 8000
            try:
                with (patch.object(scheduler, "RETRY_SECONDS", 0), patch.object(worker.discord, "new_thread", queued),
                      patch.object(worker.discord, "edit_message") as update, patch.object(worker.discord, "edit_thread"),
                      patch.object(worker.discord, "post_to") as post):
                    try:
                        assert run.await_guard(args) is None and control == "recover"
                        assert run.record["status"] == "running"
                        update.assert_called_once_with("123", "123", "Librarian gathering references.")
                        assert worker.open_post(control, "Codex", "low", args.brief, run)[0] == "123"
                        assert update.call_args.args == ("123", "123", "Working.")
                        post.assert_called_once()
                    except SystemExit as exc:
                        assert (control, exc.code) in (("stop", 130), ("wrap", 0)) and run.job is None
                        update.assert_not_called()
            finally:
                worker.stop_path(control).unlink(missing_ok=True)
                run.cleanup()

        with patch.object(time, "time") as clock, patch.object(mg, "log") as log:
            memory.return_value = 1500
            for second in (100, 115, 130, 145, 160, 175):
                clock.return_value = second
                scheduler.sample_pressure(state)
            assert "Admissions paused" in scheduler.pressure_line(state)
            assert [c.args[0] for c in log.call_args_list] == ["PRESSURE"]
            clock.return_value = 181
            memory.return_value = 4096
            scheduler.sample_pressure(state)
            assert not scheduler.pressure_line(state)
            assert log.call_args.args[0] == "RECOVERY"


def check_browser_slots(tmp: Path) -> None:
    import memguard as mg
    import scheduler
    import worker

    state = tmp / "browser-slots"
    workers = state / "workers"
    workers.mkdir(parents=True)
    runs = []

    def request(name, brief="default brief", **flags):
        run = worker.WorkerRun(name, name)
        runs.append(run)
        return run, argparse.Namespace(title=name, brief=brief, **flags)

    cfg = dict(mg.DEFAULTS, owner_away_since=None, owner_away_estimated=False)
    with (patch.object(worker, "STATE", state), patch.object(worker, "WORKERS", workers),
          patch.object(worker, "WRAPUP", state / "wrapup"), patch.object(worker, "ROOT", tmp),
          patch.object(mg, "HEAVY_LOCK", state / "heavy.lock"), patch.object(mg, "LOG", state / "guard.log"),
          patch.object(mg, "settings", return_value=cfg), patch.object(mg, "available_mb", return_value=16000)):
        assert mg.settings()["max_browser"] == 1
        assert cfg["browser_job_memory_mb"] == 6000 and cfg["browser_admit_mb"] == 2500
        # The title and brief's ordinary words do not count. The exact comment and CLI flag do.
        first, a = request("First", "Open the site.\n<!-- browser -->")
        with (patch.object(worker, "launch_and_wait", return_value=0) as launch,
              patch.object(sys, "argv", ["worker.py", "--browser", "--priority", "low", "--title", "Second", "text"])):
            assert worker.main() == 0
            b, brief = launch.call_args.args
            b.brief = brief
        second = worker.WorkerRun("second", b.title)
        runs.append(second)
        high, c = request("Priority", "<!-- browser -->", priority="high")
        normal, d = request("Autarch browser", "Discuss browser choices and Playwright.")
        try:
            headroom = cfg["browser_admit_mb"]
            needed = cfg["min_free_mb"] + headroom
            held = 800
            with patch.object(mg, "reserved_mb", return_value=held):
                with patch.object(mg, "available_mb", return_value=needed + held - 1):
                    assert "2500 MB browser headroom" in first.guard(a, a.brief) and first.job is None
                    assert not mg.BrowserLock.holder(state, 1)
                with patch.object(mg, "available_mb", return_value=needed + held):
                    assert first.guard(a, a.brief) is None
            assert first.browser_lock is not None and first.lock is None
            assert first.job.cap_mb == 6000 and scheduler.read(state)["starts"][-1][1] == headroom
            assert mg.plan_cap(True, needed, cfg, browser=True) == 6000
            custom = dict(cfg, browser_admit_mb=1800, browser_job_memory_mb=5400)
            assert mg.plan_cap(False, cfg["min_free_mb"] + 1800, custom, browser=True) == 5400
            waiting = "waiting for the browser (in use by First)"
            assert second.guard(b, b.brief) == waiting and second.job is None
            assert high.guard(c, c.brief) == waiting and high.job is None
            row = json.loads(second.registry.read_text(encoding="utf-8"))
            assert row["status"] == "queued" and row["browser"] is True and row["reason"] == waiting
            assert normal.guard(d, d.brief) is None and normal.browser_lock is None
            assert normal.job.cap_mb == cfg["light_job_memory_mb"]

            for flag in ("--queue", "--usage"):
                with (patch.object(worker, "codex_live_usage"), patch.object(worker, "gemini_usage"),
                      patch.object(sys, "argv", ["worker.py", flag]), redirect_stdout(io.StringIO()) as output):
                    assert worker.main() == 0
                    assert "Browser slots: 1/1 in use by First" in output.getvalue()
                    assert waiting in output.getvalue()

            # Releasing doesn't require the registry to be removed, and honors existing queue priorities.
            first.end_guard()
            assert mg.browser_slots_status(state) == "Browser slots: 0/1 in use"
            assert second.guard(b, b.brief) == "waiting for Priority (high priority) to start"
            assert high.guard(c, c.brief) is None
            assert second.guard(b, b.brief) == "waiting for the browser (in use by Priority)"
            high.cleanup()
            ledger = scheduler.read(state)
            ledger["starts"] = [(time.time(), headroom)] * 2
            scheduler.save(state, ledger)
            with patch.object(mg, "available_mb", return_value=needed + 2 * headroom - 1):
                assert "held for recent starts" in second.guard(b, b.brief)
            ledger["starts"] = [(at - scheduler.BURST_SECONDS, mb) for at, mb in ledger["starts"]]
            scheduler.save(state, ledger)
            with patch.object(mg, "available_mb", return_value=needed):
                assert second.guard(b, b.brief) is None
            assert second.job.cap_mb == 6000
            second.end_guard()

            # Refusal after locking (e.g. a changed memory reading) must roll back the browser grant.
            retry, e = request("Retry", browser=True, cap_mb=4200)
            with patch.object(mg, "admit", side_effect=mg.Refused("memory changed")):
                assert retry.guard(e, e.brief) == "memory changed"
            assert mg.browser_slots_status(state) == "Browser slots: 0/1 in use"

            # os._exit leaves stale holder metadata, but Windows automatically releases the lock.
            crash = ("import os, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                     "import memguard as mg; h = mg.BrowserLock(Path(sys.argv[2]), 1); "
                     "h.acquire(dict(pid=os.getpid(), born=mg.created_at(os.getpid()), title='crashed worker')); "
                     "os._exit(9)")
            child = subprocess.run([sys.executable, "-B", "-c", crash, str(HERE), str(state)],
                                   timeout=15, capture_output=True, creationflags=NO_WINDOW)
            assert child.returncode == 9, child.stderr
            assert b"crashed worker" in (state / "browser.lock").read_bytes()
            assert mg.browser_slots_status(state) == "Browser slots: 0/1 in use"
            assert retry.guard(e, e.brief) is None
            assert retry.job.cap_mb == 4200 and scheduler.read(state)["starts"][-1][1] == headroom
        finally:
            for run in runs:
                run.cleanup()


def check_browser_handoffs(tmp: Path) -> None:
    import health
    import housekeeping
    import memguard
    import run
    import tell
    import worker

    browser = run._browser_helper()
    state = tmp / "browser-handoff"
    state.mkdir()
    queue = state / browser.HANDOFF_DIR
    ledger = state / "approvals.jsonl"
    aid, other_aid = "A20261210-210500", "A20261210-210501-2"
    approvals = [{"id": a, "kind": "task", "state": "pending", "at": run.iso()} for a in (aid, other_aid)]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in approvals), encoding="utf-8")
    url = "https://checkout.example.invalid/session?ticket=test"
    held, blank, old = ("1" * 32, "2" * 32, "3" * 32)
    pages = [{"id": blank, "url": "about:blank"}, {"id": old, "url": "https://example.invalid"},
             {"id": held, "url": "https://payment.example.invalid/redirected"}]
    deferrals: dict[str, str] = {}

    def fake_open(requested_url, hold):
        assert requested_url == url
        assert len(memguard.BrowserLock.holder(state, 2)) == 2, "runner must reserve every browser slot"
        hold(held)

    with (patch.object(run, "STATE", state), patch.object(run, "STOP", tmp / "browser-STOP"),
          patch.object(run, "log") as logger, patch.object(browser, "STATE", state),
          patch.object(tell, "STATE", state),
          patch.object(memguard, "settings", return_value={"max_browser": 2}),
          patch.object(browser, "start", side_effect=AssertionError("must not start Edge")),
          patch.object(browser, "running", side_effect=AssertionError("must not query Edge")),
          patch.object(browser, "open_owner_tab", side_effect=fake_open) as open_tab,
          patch.object(sys, "argv", ["autarch_browser.py", "handoff", url, "--task-id", aid]),
          redirect_stdout(io.StringIO()) as output):
        browser.main()
        assert aid in output.getvalue() and url not in output.getvalue()
        path, = queue.glob("*.json")
        edge_pid = 123
        edge_rows = json.dumps([{"ProcessId": edge_pid, "CommandLine": f'msedge.exe --user-data-dir="{browser.PROFILE}"'}])
        with patch.object(health, "capture", return_value=edge_rows):
            assert list(health.leftover_autarch_edge_pids(state)) == [edge_pid], "a queued request is not a hold"
        request = json.loads(path.read_text(encoding="utf-8"))
        assert request["url"] == url and request["task_id"] == aid and isinstance(request["at"], float)
        stamp = request["at"]
        assert not health.browser_handoff_warnings(state, stamp + 899)
        warning, = health.browser_handoff_warnings(state, stamp + 900)
        assert aid in warning and "15 minutes" in warning and url not in warning
        assert health.browser_handoff_warnings(state, stamp + 2 * browser.HANDOFF_TTL)
        assert not list((state / "tmp").iterdir())
        open_tab.assert_not_called()
        for invalid_url, invalid_id in (("file:///test", aid), ("https://user:pw@example.invalid", aid),
                                        (url, "../invalid"), (url, "A20261210-210509")):
            try:
                browser.queue_handoff(invalid_url, invalid_id)
            except ValueError:
                pass
            else:
                assert False, "invalid request was accepted"

        busy = memguard.BrowserLock(state, 2)
        busy.acquire({"pid": os.getpid(), "born": memguard.live_birth(os.getpid()), "title": "worker"})
        try:
            assert run.process_browser_handoffs(deferrals) and run.process_browser_handoffs(deferrals)
            open_tab.assert_not_called()
            logger.assert_called_once_with(f"browser handoff {aid} deferred: waiting for the browser slot")
        finally:
            busy.release()
        assert not memguard.BrowserLock.holder(state, 2), "partial runner reservation leaked"

        bad = queue / "bad.json"
        bad.write_text("{malformed", encoding="utf-8")
        open_tab.side_effect = browser.HandoffDeferred("existing profile process is not ready")
        assert run.process_browser_handoffs(deferrals) and run.process_browser_handoffs(deferrals)
        assert len(logger.call_args_list) == 2
        assert logger.call_args.args[0] == f"browser handoff {aid} deferred: existing profile process is not ready"
        assert path.exists() and not bad.exists(), "only a valid deferred request is retained"
        open_tab.side_effect = RuntimeError(url)
        assert not run.process_browser_handoffs(deferrals) and not run.process_browser_handoffs(deferrals)
        assert len(logger.call_args_list) == 3
        assert logger.call_args.args[0] == f"browser handoff {aid} will retry (RuntimeError)"
        open_tab.side_effect = fake_open
        open_tab.reset_mock()
        browser.queue_handoff(url, aid)
        assert run.process_browser_handoffs(deferrals)
        open_tab.assert_called_once()
        held_path, = queue.glob("*.json")
        record = json.loads(held_path.read_text(encoding="utf-8"))
        assert record == {"task_id": aid, "at": record["at"], "target_id": held}
        assert not deferrals and run.process_browser_handoffs(deferrals)
        open_tab.assert_called_once()
        assert not health.browser_handoff_warnings(state, stamp + 900)

        with patch.object(health, "capture", return_value=edge_rows) as snapshot:
            assert not list(health.leftover_autarch_edge_pids(state)), "owner-held Edge is legitimate"
            snapshot.assert_not_called()

        # Don't close a redirected owner tab, even if it's the oldest.
        with (patch.object(browser, "tabs", return_value=pages),
              patch.object(browser.urllib.request, "urlopen", return_value=nullcontext(Mock())) as cdp,
              patch.object(worker, "active_workers", return_value=[{"pid": 1}]) as active,
              patch.object(housekeeping, "tidy_browser", return_value=7) as legacy):
            # A separate pending task still gets the legacy fresh-task safety rule.
            assert run.tidy_browser() == 0
            active.return_value = []
            assert run.tidy_browser() == 0
            cdp.assert_not_called()
            assert tell.decide([other_aid, "withdrawn"]) == 0
            assert run.tidy_browser() == 1
            assert cdp.call_args.args[0].endswith(old)
            cdp.reset_mock()
            assert browser.close_others() == 1
            assert cdp.call_args.args[0].endswith(old)
            cdp.reset_mock()
            browser.stop()
            assert [c.args[0].rsplit("/", 1)[-1] for c in cdp.call_args_list] == [blank, old]
            legacy.assert_not_called()

            assert browser.owner_target_ids() == {held}
            assert browser.browser_handoffs({}, now=record["at"] + browser.HANDOFF_TTL - 1)
            assert not browser.browser_handoffs({}, now=record["at"] + browser.HANDOFF_TTL)
            assert browser.browser_handoffs(browser.browser_approvals(), now=record["at"] + browser.HANDOFF_TTL)
            assert tell.decide([aid, "done"]) == 0
            assert not browser.owner_target_ids()
            with patch.object(health, "capture", return_value=edge_rows):
                assert list(health.leftover_autarch_edge_pids(state)) == [edge_pid], "closed holds do not hide Edge"
            assert not health.browser_handoff_warnings(state, stamp + 900)
            assert run.tidy_browser() == 7
            assert run.process_browser_handoffs(deferrals) and not list(queue.iterdir())


def check_housekeeping_owner_hold(tmp: Path) -> None:
    import housekeeping
    import run
    import worker

    browser = run._browser_helper()
    state = tmp / "housekeeping-owner"
    queue = state / browser.HANDOFF_DIR
    queue.mkdir(parents=True)
    now = time.time()
    held, blank, other = ("1" * 32, "2" * 32, "3" * 32)
    pages = [{"id": target, "type": "page", "url": url} for target, url in (
        (blank, "about:blank"), (other, "https://example.invalid"), (held, "https://redirected.example.invalid")
    )]
    hold = queue / "hold.json"
    hold.write_text(json.dumps({"task_id": "A20261210-210500", "at": now, "target_id": held}), encoding="utf-8")
    response = Mock()
    response.read.return_value = json.dumps(pages)
    def open_cdp(url, *, timeout):
        return nullcontext(response) if url.endswith("/json/list") else response

    with (patch.object(housekeeping, "STATE", state), patch.object(worker, "active_workers", return_value=[]),
          patch.object(browser.urllib.request, "urlopen", side_effect=open_cdp) as cdp):
        assert housekeeping.tidy_browser(log=Mock(), notify=Mock(), now=now) == 1
        assert [call.args[0] for call in cdp.call_args_list] == [
            f"{browser.CDP}/json/list", f"{browser.CDP}/json/close/{other}",
        ]
        hold.unlink()
        cdp.reset_mock()
        assert housekeeping.tidy_browser(log=Mock(), notify=Mock(), now=now) == 2
        assert cdp.call_args.args[0] == f"{browser.CDP}/json/close/{held}"


def check_open_owner_tab(tmp: Path) -> None:
    import memguard
    import run
    from msg import RUN_ID_ENV

    browser = run._browser_helper()
    pw, edge, session, context, page = (Mock() for _ in range(5))
    pw.chromium.connect_over_cdp.return_value = edge
    edge.new_browser_cdp_session.return_value = session
    edge.contexts = [context]
    context.new_page.return_value = page
    context.new_cdp_session.return_value.send.return_value = {"targetInfo": {"targetId": "9" * 32}}
    session.send.side_effect = {"SystemInfo.getProcessInfo": {"processInfo": [{"type": "browser", "id": 123}]},
                                "Browser.getVersion": {"userAgent": "Chrome"}}.__getitem__
    endpoint = Mock(sync_playwright=lambda: nullcontext(pw))
    hold = Mock()
    url = "https://example.invalid/owner"
    state = tmp / "owner-edge"
    browser_pid = 123
    births = {os.getpid(): 1, browser_pid: 2}
    with (patch.dict(sys.modules, {"playwright.sync_api": endpoint}),
          patch.dict(os.environ, {RUN_ID_ENV: ""}),
          patch.object(browser, "STATE", state),
          patch.object(memguard, "live_birth", side_effect=births.get),
          patch.object(memguard, "in_heavy_job", return_value=False),
          patch.object(memguard, "in_any_job", return_value=True),
          patch.object(browser, "start") as start):
        # A pre-existing job-owned Edge without a runner launch record is unsafe.
        try:
            browser.open_owner_tab(url, hold)
        except browser.HandoffDeferred:
            pass
        else:
            assert False, "attached to a worker-owned Edge for handoff"
        context.new_page.assert_not_called()
        hold.assert_not_called()
        with patch.dict(os.environ, {RUN_ID_ENV: "worker"}):
            start.reset_mock()
            try:
                browser.open_owner_tab(url, hold)
            except browser.HandoffDeferred as e:
                assert "outside the worker" in str(e)
            else:
                assert False, "a worker was allowed to launch an owner browser"
            start.assert_not_called()

        # The runner and its direct child both report membership in a Windows job.
        start.side_effect = lambda *, headless, recover, on_launch: on_launch(browser_pid)
        browser.open_owner_tab(url, hold)
        assert not start.call_args.kwargs["headless"] and not start.call_args.kwargs["recover"]
        page.goto.assert_called_once_with(url, wait_until="commit", timeout=10000)
        page.bring_to_front.assert_called_once()
        hold.assert_called_once_with("9" * 32)
        page.close.assert_not_called()
        start.side_effect = None  # Existing Edge, as on a later poll or runner boot.
        browser.open_owner_tab(url, hold)
        assert hold.call_count == 2
        births[browser_pid] += 1  # Reused PID must not inherit runner provenance.
        try:
            browser.open_owner_tab(url, hold)
        except browser.HandoffDeferred:
            assert hold.call_count == 2
        else:
            assert False, "a recycled Edge PID was accepted"
        other = Mock()
        context.pages = [page, other]
        with (patch.object(browser, "running", return_value=True), patch.object(browser, "tabs", return_value=[]),
              patch.object(browser, "owner_target_ids", return_value={"9" * 32}),
              patch.object(browser, "_target_id", side_effect=["9" * 32, "8" * 32])):
            with browser.page() as work_page:
                assert work_page is other, "worker must not borrow the owner page"


def check_opencode_retry() -> bool:
    """Transient-network classifier and the 100-character thread-name limit."""
    sys.path.insert(0, str(HERE))
    import worker
    eproto = ('rc=1 {"name": "UnknownError", "data": {"message": "EPROTO: The TLS handshake failed. '
              'Does the server speak TLS on this port?"}}')
    long = "\U0001f6e0 " + "x" * 150 + " \u00b7 Zen big-pickle (opencode) \u00b7 default"
    name = worker.fit_name(long)
    return (worker.is_transient_net_error(eproto) and worker.is_transient_net_error("read ECONNRESET")
            and not worker.is_transient_net_error("HTTP 429 Too Many Requests ECONNRESET")
            and not worker.is_transient_net_error("invalid key")
            and len(name) <= 100 and name.endswith(" \u00b7 default") and "\u2026" in name
            and worker.fit_name("short") == "short")


def check_kb(tmp: Path) -> None:
    import kb

    root = tmp / "kb-test"
    store = kb.KB(root)
    source_fields = {"title": "Test clip", "type": "video", "url": "", "creator": "",
                     "date_published": "", "date_studied": date.today().isoformat(),
                     "venture": "ai-youtube", "raw": ""}
    source_id = store.create("source", source_fields, "").name.split("-")[0]
    store.create("source", dict(source_fields, title="Duplicate clip", superseded_by=source_id), "")
    fields = {"areas": ["youtube-shorts"], "evidence": [source_id], "venture": "ai-youtube",
              "strength": "anecdote", "status": "open", "date": date.today().isoformat()}
    first = store.create("finding", dict(fields, claim="Voice starts before the first cut"), "")
    second = store.create("finding", dict(fields, claim="Place captions low"), "")
    assert first.name.split("-")[0] != second.name.split("-")[0], "KB reused a finding ID"
    assert store.search("voice starts", kind="finding")[0]["path"] == store.path(first)
    docs = root / "docs"
    docs.mkdir()
    legacy = docs / "LESSONS.md"
    legacy.write_text("# Archive\n\n## Payouts\nGumroad notes\n", encoding="utf-8")
    assert store.search("Gumroad", kind="legacy")[0]["location"] == "docs/LESSONS.md#payouts"
    legacy.write_text("# Archive\n\n## Payouts\nReplacement entry\n", encoding="utf-8")
    assert not store.search("Gumroad") and store.search("replacement"), "KB search index is stale"
    brief = kb.context(["youtube-shorts"], "voice starts", 1, root=root)
    assert "No playbook exists yet" in brief and "Voice starts" in brief
    assert len(brief.encode("utf-8")) <= 1024, "KB exceeded the context budget"
    assert not store.lint().warnings

    style = store.kb / "styles" / "catalog-study.md"
    style.parent.mkdir()
    style.write_text("# Catalog study\n\n**Use for** accordion navigation.\n", encoding="utf-8")
    assert store.search("accordion", kind="style")[0]["path"] == store.path(style)
    assert store.path(style) not in store.context(["youtube-shorts"])
    brief = store.context(["youtube-shorts"], "Improve accordion navigation", 1)
    assert "## Technique notes to open" in brief and store.path(style) in brief and "accordion" in brief
    assert len(brief.encode("utf-8")) <= 1024

    clip = store.create("source", dict(source_fields, url="https://youtu.be/Abc_012-xyz?t=10"), "")
    watch = store.create("source", dict(source_fields, url="https://m.youtube.com/watch?v=Abc_012-xyz"), "")
    store.create("source", dict(source_fields, url="https://youtube.com/watch?v=Abc_012-xyZ"), "")
    page = store.create("source", dict(source_fields, url="https://example.com/part/?utm_source=test"), "")
    page2 = store.create("source", dict(source_fields, url="https://EXAMPLE.com/part#section"), "")
    store.create("source", dict(source_fields, url="https://example.com/Part"), "")
    assert kb.normalized_url("https://youtube.com/shorts/Abc_012-xyz?feature=share") == kb.normalized_url(
        "https://www.youtube-nocookie.com/embed/Abc_012-xyz")

    a = store.create("finding", dict(fields, claim="The 11-barge Short beat the illustrated lake eruption"),
                     "The lake cross-section and whirlpool both showed scale. The barge clip had 615 times the views.")
    b = store.create("finding", dict(fields, status="adopted",
                     claim="The barge Short drew 114 times its median while the lake eruption lagged"),
                     "The barge clip had 615 times the views. Both used a lake cross-section and whirlpool for scale.")
    store.create("finding", dict(fields, claim="The 11-barge Short beat the illustrated lake eruption",
                                 areas=["reddit-forums"]), "")
    store.create("finding", dict(fields, claim="The 11-barge Short beat the illustrated lake eruption",
                                 status="superseded", superseded_by=a.name.split("-")[0]), "")
    report = store.lint()
    assert (report.source_duplicates, report.finding_duplicates) == (2, 1), report.warnings
    for left, right in ((clip, watch), (page, page2), (a, b)):
        pair = f"{left.name.split('-')[0]} / {right.name.split('-')[0]}"
        assert any(pair in row for row in report.warnings), pair
    assert "2 duplicate source pairs" in report.summary() and "1 likely duplicate finding pairs" in report.summary()
    assert not any("unknown area reddit-forums" in row for row in report.warnings), report.warnings

    first_id, second_id, third_id = (p.name.split("-")[0] for p in (first, second, a))
    first.write_text(kb.format_note(dict(fields, id=first_id, claim="Voice starts before the first cut",
                                        related=[second_id]), ""), encoding="utf-8")
    second.write_text(kb.format_note(dict(fields, id=second_id, claim="Place captions low",
                                         related=[third_id]), ""), encoding="utf-8")
    assert [(n.id, seeds) for n, seeds in store.related([first_id])] == [(second_id, [first_id])]
    assert {n.id for n, _ in store.related([second_id])} == {first_id, third_id}
    assert "unknown related" not in "\n".join(store.lint().warnings)
    graph = store.index().read_text(encoding="utf-8").partition("## Related findings")[2]
    assert all(f"[{p.name.split('-')[0]}](findings/{p.name})" in graph for p in (first, second, a))
    first.write_text(kb.format_note(dict(fields, id=first_id, claim="Voice starts before the first cut",
                                        related=[first_id, second_id, second_id, "F9999", source_id]), ""),
                     encoding="utf-8")
    second.write_text(kb.format_note(dict(fields, id=second_id, claim="Place captions low",
                                         related=third_id), ""), encoding="utf-8")
    warnings = "\n".join(store.lint().warnings)
    assert all(text in warnings for text in ("related links to itself", "duplicate related id",
                                             "unknown related finding F9999", "invalid related list"))


def check_maintenance_warnings(tmp: Path) -> None:
    import health
    import kb
    import kb_sleep

    state = tmp / "maintenance-warnings"
    state.mkdir()
    at = datetime(2026, 12, 11, tzinfo=timezone.utc)
    stamp = at.timestamp()
    request = state / "restart.request"
    assert health.restart_request_warning(state, stamp) is None
    request.write_text("reviewed update", encoding="utf-8")
    os.utime(request, (stamp, stamp))
    assert health.restart_request_warning(state, stamp + 3600) is None
    assert "restart.request is 2.5 hours old" in health.restart_request_warning(state, stamp + 9000)
    request.unlink()
    assert health.restart_request_warning(state, stamp + 9000) is None

    settings = {"interval_hours": 24}
    assert kb_sleep.overdue_warning(state, settings, at=at) is None
    kb_sleep.write(state, state / kb_sleep.PENDING, {"triggered_at": at.isoformat()})
    assert kb_sleep.overdue_warning(state, settings, at=at + timedelta(hours=48)) is None
    assert "due for over 48 hours" in kb_sleep.overdue_warning(state, settings, at=at + timedelta(hours=49))
    kb_sleep.write(state, state / "kb-sleep.json", {"finished_at": at.isoformat()})
    assert kb_sleep.overdue_warning(state, settings, at=at + timedelta(hours=72)) is None
    late = at + timedelta(hours=73)
    assert "arrange an idle window" in kb_sleep.overdue_warning(state, settings, at=late)

    root = tmp / "owner-inbox"
    store = kb.KB(root)
    inbox = store.kb / "inbox"
    inbox.mkdir(parents=True)
    today = date.today()
    stale = inbox / f"owner-{today - timedelta(days=3)}.md"
    fresh = inbox / f"owner-{today - timedelta(days=2)}.md"
    for path in (stale, fresh, inbox / "owner-2026-02-30.md", inbox / "owner-not-dated.md"):
        path.write_text("Temporary owner feedback.", encoding="utf-8")
    warning = f"{store.path(stale)}: unprocessed owner feedback over 2 days old"
    report = store.lint()
    assert report.stale_owner_inbox == report.warnings == [warning], report.warnings
    assert "1 stale owner inbox files" in report.summary()
    with patch.object(health, "HERE", root / "autarch"):
        assert warning in list(health.kb_notes(store.state))
        stale.unlink()
        assert not store.lint().stale_owner_inbox
        assert any("0 stale owner inbox files" in line for line in health.kb_notes(store.state))
    kb_sleep.write(state, state / kb_sleep.NO_CHANGES, late.isoformat())
    assert kb_sleep.overdue_warning(state, settings, at=late) is None


def check_handoff_restart(tmp: Path) -> None:
    """Exercise the real restart handoff and the successor's real startup, without launching Claude."""
    import run

    state = tmp / "handoff-restart"
    state.mkdir()
    request = state / "restart.request"
    runtime = state / "runtime.json"
    result = {"result": "Handoff saved.\nNEXT: handoff", "num_turns": 5}
    old = Mock(auth="plan", effort=run.P["effort"])
    started = Mock(auth="plan")
    old.proc.pid, started.proc.pid = 111, 222

    class Booted(Exception):
        pass

    with (patch.multiple(run, STATE=state, RUNTIME=runtime, RESTART=request, STOP=state / "STOP",
                         log=Mock(), notify=Mock(), kill_stale_principals=Mock()),
          patch.object(run.feed, "Feed"), patch.object(run.procs, "scan", return_value=({}, set())),
          patch.object(run.claude_api, "principal_key", return_value=None),
          patch.dict(run.CFG, {"kb_sleep": {"enabled": True}}),
          patch.object(run, "Principal", return_value=started) as principal,
          patch.object(run.subprocess, "run") as check, patch.object(run.time, "sleep")):
        runner = run.Runner()
        runner.rt.update(generation=4, session_id="old-session", turn=6, handoff_reminders_sent=[400000])
        runner.mode, runner.principal = "working", old
        runner.post_report = Mock()
        runner.launch_successor = Mock(return_value=True)

        for error, detail in ((None, "unclean"), (subprocess.TimeoutExpired([], 300, output=b"partial"),
                                                 "timed out after 300 seconds")):
            request.write_text("unverified update", encoding="utf-8")
            check.return_value = subprocess.CompletedProcess([], 1, "", "unclean")
            check.side_effect = error
            old.send.reset_mock()
            runner.on_result(result)
            assert runner.rt["session_id"] == "old-session" and not request.exists()
            old.send.assert_called_once()
            message = old.send.call_args.args[0]
            assert "restart request was refused" in message and detail in message
            assert runner.mode == "working" and runner.wake_at is None
            old.close.assert_not_called()
            runner.launch_successor.assert_not_called()
        request.write_text("reviewed update", encoding="utf-8")
        check.side_effect = None
        check.return_value = subprocess.CompletedProcess([], 0, "SELFTEST PASSED", "")
        try:
            runner.on_result(result)
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("handoff did not reload the runner")
        assert check.call_args.args[0][-2:] == [str(run.ROOT / "autarch" / "selftest.py"), "--require-clean"]
        runner.launch_successor.assert_called_once_with()
        old.close.assert_called_once()
        principal.assert_not_called()
        saved = run.read_json(runtime, {})
        assert not request.exists() and saved["mode"] == "restarting" and saved["principal_pid"] is None
        assert saved["session_id"] is None and saved["generation"] == 4

        successor = run.Runner()
        successor.poll_owner = Mock(side_effect=Booted)
        try:
            successor.run()
        except Booted:
            pass
        else:
            raise AssertionError("successor exited before booting the principal")
        principal.assert_called_once_with(None, runner.effort, None)
        assert successor.rt["generation"] == 5 and successor.rt["turn"] == 0
        assert "handoff_reminders_sent" not in successor.rt
        started.send.assert_called_once()
        assert started.send.call_args.args[0].startswith("BOOT — you are Autarch principal generation 5,")
        assert not (state / "kb-sleep-active.json").exists()


def check_kb_sleep(tmp: Path) -> None:
    """Exercise runner dispatch, the detached request and the completion lease without a live pool."""
    from argparse import Namespace
    import kb_sleep
    import run
    import worker

    root = tmp / "kb-sleep-test"
    state = root / "autarch" / "state"
    results = state / "workers" / "runs"
    marker = state / "kb-sleep.json"
    slot = state / "kb-sleep-active.json"
    pending = state / "kb-sleep-pending.json"
    root.mkdir()
    head = "a" * 40
    at = datetime.now(timezone.utc)

    def write(name, body):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    git = kb_sleep.git
    git(root, "init", "-q")
    note = "kb/findings/F0001-test.md"
    pack = "kb/packs/uncommitted.md"
    report = "docs/research/changed in Git.md"
    venture = "ventures/example/late-note.md"
    write(".gitignore", "/autarch/state/\n")
    write(note, "staged note")
    write(report, "committed change")
    git(root, "add", "--", note, report)
    write(note, "working data")
    write(pack, "untracked pack")
    write("autarch/state/tmp/ignored.md", "scratch")
    write("kb/INDEX.md", "generated index")
    write("ventures/example/render.mp4", "not a note")

    def fixture_git(path, *args):
        if args[0] in {"rev-parse", "log"}:
            return head.encode()
        if args[0] == "diff":
            return f"{note}\0{report}\0".encode()
        return git(path, *args)

    def runner():
        r = run.Runner()
        r.principal = Mock(auth="plan", effort=r.effort)
        r.principal.proc.pid = os.getpid()
        r.post_report, r.start_principal, r.record_good = Mock(), Mock(), Mock()
        return r

    def end(action):
        R.on_result({"result": f"Done.\nNEXT: {action}", "num_turns": 5})

    def poll():
        R.next_kb_sleep = 0.0
        R.maybe_kb_sleep()

    def registered(run_id, status):
        return write(f"autarch/state/workers/{run_id}.json", json.dumps({"pid": os.getpid(), "status": status}))

    with ExitStack() as stack:
        for mock in (patch.multiple(run, ROOT=root, STATE=state, STOP=root / "STOP",
                                    RUNTIME=state / "runtime.json", RESTART=state / "restart.request", log=Mock()),
                     patch.object(run.feed, "Feed"),
                     patch.dict(run.CFG, {"kb_sleep": {"interval_hours": 24}}),
                     patch.object(kb_sleep, "git", side_effect=fixture_git),
                     patch.multiple(worker, ROOT=root, STATE=state, WRAPUP=state / "wrapup",
                                    WORKERS=state / "workers", RESULTS=results),
                     patch.object(worker.nowindow, "install"),
                     patch.object(worker.WorkerRun, "await_guard", return_value=None)):
            stack.enter_context(mock)
        clock = stack.enter_context(patch.object(run, "now", return_value=at))
        notify = stack.enter_context(patch.object(run, "notify"))
        spawn = stack.enter_context(patch.object(worker, "spawn_detached", return_value=os.getpid()))
        perform = stack.enter_context(patch.object(worker, "perform"))
        continuation = stack.enter_context(patch.object(worker, "continue_after_handoff"))
        post = stack.enter_context(patch.object(worker.discord, "new_thread"))
        R = runner()
        R.mode = "working"
        poll()
        spawn.assert_not_called()  # due and no workers, but the principal is in a turn
        assert kb_sleep.read(pending) == {"triggered_at": at.isoformat()}

        first = registered("first", "running")
        R.mode = "sleeping"
        poll()
        spawn.assert_not_called()
        late = registered("late", "queued")  # arrived after the original due check
        first.unlink()
        clock.return_value = at + timedelta(minutes=1)
        poll()
        spawn.assert_not_called()  # even one queued worker prevents dispatch
        assert kb_sleep.read(pending) == {"triggered_at": at.isoformat()}
        finished_note = "kb/packs/from-finishing-worker.md"
        write(finished_note, "written during the wait")
        late.unlink()
        R.bg_tasks = ["principal subagent"]
        poll()
        spawn.assert_not_called()
        R.bg_tasks.clear()
        R.mode = "working"
        R.side_input_sent()
        end("sleep 2m")
        poll()
        spawn.assert_not_called()  # the old turn ended with a follow-up still unconfirmed
        end("handoff")
        spawn.assert_called_once()
        R.start_principal.assert_not_called()
        assert R.mode == "sleeping" and not pending.exists()
        run_id = spawn.call_args.args[0][-1]
        assert spawn.call_args.args[0][-2] == "--_run" and worker.request_path(run_id).is_file()
        assert not marker.exists() and not (results / f"{run_id}.json").exists()
        assert kb_sleep.read(state / "kb-sleep-bootstrap.json") == (at - timedelta(hours=24)).isoformat()
        assert all(c.args[0] == "log" for c in notify.call_args_list)
        plan, delta, receipt = kb_sleep.artifacts(state, run_id)
        assert set(kb_sleep.read(plan)["files"]) == {note, pack, report, finished_note}
        assert all(name in delta.read_text(encoding="utf-8") for name in (note, pack, report, finished_note))
        poll()
        spawn.assert_called_once()  # reservation covers the time before registration/claim

        args = Namespace(title="New worker", brief="Do work", priority="high")
        new = worker.WorkerRun("new", args.title)
        assert new.guard(args, args.brief) == "waiting for KB sleep"
        assert kb_sleep.read(new.registry)["status"] == "queued" and new.job is None
        # The reserved sleep worker still gets admission ahead of the new, higher-priority waiter.
        sleep_run = worker.WorkerRun(run_id, "KB sleep")
        job = Mock(cap_mb=2048)
        with (patch.object(worker.memguard, "available_mb", return_value=8192),
              patch.object(worker.memguard.HeavyLock, "holder", return_value={}),
              patch.object(worker.memguard, "admit", return_value=(job, None))):
            sleep_args = Namespace(title="KB sleep", priority="low")
            assert sleep_run.guard(sleep_args, "Review notes") is None
        sleep_run.registry.unlink()

        R.wake_if_needed([])
        R.start_principal.assert_not_called()
        R.pending_owner.append({"at": "2026-12-11T00:00Z", "channel": "chat", "id": "1", "text": "Owner check"})
        R.wake_if_needed([])
        R.start_principal.assert_called_once_with(fresh=True)
        R.flush_owner()
        assert "Avoid editing kb/" in R.principal.send.call_args.args[0]
        R.principal.send.reset_mock()
        end("continue")
        R.wake_if_needed([])
        R.principal.send.assert_not_called()

        def completed(a, brief, run_handle):
            assert a.kb_sleep and a.sleep_fallback and a.effort == "medium" and "kb/SLEEP-BRIEF.md" in brief
            assert "already active" in kb_sleep.launch(root, state, {}, force=True)  # live lease
            write(note, "sleep's own edit")
            write(venture, "arrived after snapshot")
            write(kb_sleep.read(plan)["journal"], f"## KB sleep\nMerged notes.\n<!-- kb-sleep:{run_id} -->\n")
            with patch.dict(os.environ, {worker.RUN_ID_ENV: run_id}):
                kb_sleep.record(root, state, run_id, [note])
            return 0

        perform.side_effect = completed
        assert worker.run_detached(run_id) == 0
        saved = kb_sleep.read(marker)
        assert saved["commit"] == head and saved["scanned_at"] == clock.return_value.isoformat() and saved["finished_at"]
        assert saved["files"][note] == kb_sleep.signature(root, note) and venture not in saved["files"]
        assert not any(p.exists() for p in (plan, delta, receipt, slot, worker.request_path(run_id)))
        post.assert_not_called()
        continuation.assert_not_called()
        R.wake_if_needed([])
        assert "CONTINUE" in R.principal.send.call_args.args[0]
        end("sleep 2m")
        with (patch.object(worker.memguard, "available_mb", return_value=8192),
              patch.object(worker.memguard.HeavyLock, "holder", return_value={}),
              patch.object(worker.memguard, "admit", return_value=(job, None))):
            assert new.guard(args, args.brief) is None
        new.registry.unlink()

        R.mode = "sleeping"
        poll()
        spawn.assert_called_once()  # fresh checkpoint, even with a new note
        clock.return_value = at + timedelta(hours=25)
        late = registered("late", "queued")
        poll()
        spawn.assert_called_once()
        assert datetime.fromisoformat(kb_sleep.read(pending)["triggered_at"]) == kb_sleep.due_at(state, {})
        # Even a pending record from the previous implementation cannot force a launch.
        kb_sleep.write(state, pending, dict(kb_sleep.read(pending),
                      workers=[], deadline=clock.return_value.isoformat()))
        clock.return_value += timedelta(hours=49)
        poll()
        spawn.assert_called_once()
        assert "due for over 48 hours" in kb_sleep.overdue_warning(state, {}, at=clock.return_value)
        late.unlink()
        poll()
        assert spawn.call_count == 2 and not pending.exists()
        late_id = spawn.call_args.args[0][-1]
        late_plan, late_delta, _ = kb_sleep.artifacts(state, late_id)
        assert late_delta.read_text(encoding="utf-8").splitlines()[-1] == f'- Review "{venture}"'

        def partial(a, brief, run_handle):
            write(kb_sleep.read(late_plan)["journal"], f"<!-- kb-sleep:{late_id} -->\n")
            with patch.dict(os.environ, {worker.RUN_ID_ENV: late_id}):
                kb_sleep.record(root, state, late_id, [])
            timer.call_args.args[1]()  # the wall-clock timer requests cooperative wrap-up
            assert (state / "wrapup" / late_id).exists()
            print("HANDOFF NOTE\nPartial pass; notes remain.")
            return 0

        perform.side_effect = partial
        with patch.object(worker.threading, "Timer") as timer:
            assert worker.run_detached(late_id) == 4
            assert timer.call_args.args[0] == 30 * 60
        assert kb_sleep.read(marker) == saved and not slot.exists()
        assert not (state / "wrapup" / late_id).exists()
        continuation.assert_not_called()
        (root / venture).unlink()
        poll()
        assert spawn.call_count == 2  # no differences after reverting the late write
        assert not pending.exists()
        assert kb_sleep.read(state / kb_sleep.NO_CHANGES) == clock.return_value.isoformat()
        poll()
        assert not pending.exists() and spawn.call_count == 2
        assert "no note changes" in kb_sleep.launch(root, state, {}, force=True, principal_idle=True)
        (root / note).unlink()
        clock.return_value += timedelta(hours=25)
        with patch.object(worker, "spawn_detached", side_effect=RuntimeError("fake spawn failure")):
            poll()
        run.log.assert_called_with("KB sleep dispatch failed (RuntimeError)")
        assert pending.exists()  # retry without losing the original trigger
        assert not slot.exists() and not list((state / "tmp").glob("kb-sleep-*"))
        assert kb_sleep.read(marker) == saved

    fake_args = Namespace(kb_sleep=True, sleep_fallback=True, zen=False, free=False, gemini=False)
    with (patch.object(worker, "codex_live_usage", return_value=None),
          patch.object(worker, "read_usage", return_value={}),
          patch.object(worker, "run_zen", return_value=0) as zen, redirect_stdout(io.StringIO())):
        run_handle = Mock(librarian=False, record={})
        assert worker.perform_pool(fake_args, "Delta", run_handle) == 0
        zen.assert_called_once_with(fake_args, "Delta", run_handle)
        assert run_handle.record["pool"] == "zen"
        fake_args.sleep_fallback = False
        assert worker.perform_pool(fake_args, "Delta", run_handle) == 4
        zen.assert_called_once()
        fake_args.sleep_fallback = True
        reading = {"used_percent": 5, "weekly_used_percent": 100, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
        with (patch.object(worker, "codex_live_usage", return_value=reading) as check,
              patch.object(worker, "codex_stop_at_used", return_value=100)):
            assert worker.perform_pool(fake_args, "Delta", run_handle) == 0
            check.assert_called_once_with(run=run_handle)
        assert zen.call_count == 2


def check_watch(tmp: Path) -> None:
    import base64

    import watch

    work = tmp / "watch"
    work.mkdir()
    video = work / "input.mp4"
    video.write_bytes(b"test video with audio")
    youtube = watch.parse_source("https://youtu.be/DCxcPj1oKjM?t=7::2:00-4:30", None)
    assert youtube.video_id == "DCxcPj1oKjM" and youtube.span == (120, 270)
    for source in ("https://youtube.com.evil.test/watch?v=DCxcPj1oKjM",
                   "https://youtube.com@evil.test/watch?v=DCxcPj1oKjM",
                   str(video) + "::3:42-2:00"):
        try:
            watch.parse_source(source, None)
        except watch.WatchError:
            pass
        else:
            raise AssertionError("watch accepted an invalid source or range")

    model = watch.ROUTER_MODELS[0]
    offer = {"id": model, "architecture": {"input_modalities": ["video", "audio"]},
             "pricing": {"prompt": "0", "completion": "0", "request": "0"}}
    assert watch.free_router_models({"data": [offer]}) == [model]
    assert not watch.free_router_models({"data": [{**offer, "pricing": {"prompt": "1", "completion": "0"}}]})
    assert not watch.free_router_models({"data": [{**offer, "architecture": {"input_modalities": ["video"]}}]})

    with patch.object(watch, "ffmpeg_run", return_value="frame=900\nout_time_us=150000000\n") as ffmpeg:
        clip = watch.prepare(youtube, video, work / "trimmed.mp4", "ffmpeg")
        assert clip.start == 120 and clip.duration == 150
        command = ffmpeg.call_args.args[1]
        assert command[command.index("-ss") + 1] == "120.0"
        assert command[command.index("-t") + 1] == "150.0"
        assert {"0:v:0", "0:a:0"} <= set(command)

    keyfile = work / "fake-key"
    reply = {"candidates": [{"content": {"parts": [{"text": "I heard a chime."}]}}]}
    with patch.object(watch, "STUDIO_KEY", keyfile), patch.object(watch, "api", return_value=reply) as api:
        with patch.dict(os.environ, {"GEMINI_API_KEY": "must-never-be-used"}):
            try:
                watch.gemini([], "Question")
            except watch.WatchError:
                pass
            else:
                raise AssertionError("watch accepted a Gemini key from the environment")
        api.assert_not_called()
        keyfile.write_text("offline-fake-key-for-dedicated-project", encoding="ascii")
        assert watch.gemini([watch.Clip(video, 0, 10)], "Question")[1] == "I heard a chime."
        url, headers, payload = api.call_args.args
        assert url.endswith(":generateContent") and headers["x-goog-api-key"].startswith("offline-")
        media = payload["contents"][0]["parts"][-1]["inlineData"]
        assert media["mimeType"] == "video/mp4"
        assert base64.b64decode(media["data"]) == video.read_bytes()

    router_reply = {"model": model, "choices": [
        {"finish_reason": "stop", "message": {"content": "I heard a chime."}},
    ]}
    balance = {"data": {"usage": 0}}
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "offline-test"}), \
            patch.object(watch, "ROUTER_BLOCK", work / "blocked"), \
            patch.object(watch, "api", side_effect=[{"data": [offer]}, balance, router_reply, balance]) as api:
        route, answer = watch.openrouter([watch.Clip(video, 0, 10)], "Question")
        assert route == model and answer == "I heard a chime."
        url, _, payload = api.call_args_list[2].args
        assert url.endswith("/chat/completions")
        assert payload["provider"]["allow_fallbacks"] is False
        assert set(payload["provider"]["max_price"].values()) == {0}
        data = payload["messages"][0]["content"][-1]["video_url"]["url"]
        assert data.startswith("data:video/mp4;base64,") and base64.b64decode(data.split(",", 1)[1]) == video.read_bytes()


def check_ytlock(tmp: Path) -> None:
    import ytlock

    work = tmp / "ytlock"
    work.mkdir()
    config = work / "config.json"
    config.write_text(json.dumps({"youtube": {"min_gap_seconds": 0.25, "cooldown_minutes": 0.02,
                                              "max_cooldown_minutes": 0.04, "js_runtime": "node",
                                              "player_client": "visionos"}}), encoding="utf-8")
    state = work / "state" / "youtube"
    ledger = state / "pacing.json"

    explicit = ["--extractor-args=youtube:player_client=web_safari", "--", "https://example.test"]
    defaults = ["--js-runtimes", "node", "--extractor-args", "youtube:player_client=visionos"]
    for launcher in ([sys.executable, "-B", "-m", "yt_dlp"], ["yt-dlp.exe"]):
        assert ytlock._with_defaults([*launcher, *explicit], config) == [*launcher, *defaults, *explicit]
    challenge = [sys.executable, "-c", "import sys; sys.exit('LOGIN_REQUIRED')"]
    healthy = [sys.executable, "-c", "import sys; print('LOGIN_REQUIRED'); "
               "sys.stderr.write('[debug] web playability status: LOGIN_REQUIRED')"]
    assert ytlock._with_defaults(challenge, config) == challenge

    def expire(pacing):
        # Advance elapsed time without sleeping or modifying any live pacing state.
        expired = dict(pacing, cooldown_until=pacing["cooldown_until"] - 20,
                       finished_at=pacing["finished_at"] - 20)
        ledger.write_text(json.dumps(expired), encoding="utf-8")

    # Use a real child and capture stderr, even when it exits nonzero.
    messages = io.StringIO()
    with redirect_stderr(messages):
        for delay in (1.2, 2.4, 2.4):
            result = ytlock.run(challenge, state=state, config=config, timeout=10)
            pacing = json.loads(raw := ledger.read_bytes())
            assert result.returncode == 1 and "LOGIN_REQUIRED" in result.stderr
            assert pacing["reason"] == "LOGIN_REQUIRED"
            assert abs(pacing["cooldown_until"] - pacing["finished_at"] - delay) < 0.001
            with patch.object(ytlock.time, "time", return_value=pacing["finished_at"]), \
                    patch.object(ytlock.subprocess, "run") as child:
                try:
                    ytlock.run(healthy, state=state, config=config, timeout=10)
                except ytlock.CooldownActive:
                    pass
                else:
                    raise AssertionError("Active YouTube cooldown did not refuse")
                child.assert_not_called()
                assert ledger.read_bytes() == raw, "A local refusal mutated the cooldown"
            expire(pacing)
        result = ytlock.run(healthy, state=state, config=config, timeout=10)
        assert result.returncode == 0 and "LOGIN_REQUIRED" in result.stdout
        assert set(json.loads(ledger.read_bytes())) == {"finished_at"}
    assert "cooldown set for 1.2s" in messages.getvalue()
    assert ytlock.challenge_reason(b"HTTP Error 429: Too Many Requests") == "HTTP Error 429"
    assert ytlock.challenge_reason("ERROR: Sign in to confirm you are not a bot") == "Sign in to confirm"

    # Test the executable interface with two separate wrappers sharing one OS lock.
    for script in ("ytlock.py", "state_io.py"):
        shutil.copy2(HERE / script, work / script)
    ledger.unlink()
    probe = "import json,time; start=time.time(); time.sleep(.65); print(json.dumps([start,time.time()]))"
    command = [sys.executable, str(work / "ytlock.py"), "run", "--", sys.executable, "-c", probe]
    workers = []
    try:
        for _ in range(2):
            workers.append(subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            text=True, creationflags=NO_WINDOW))
        spans, waits = [], []
        for worker in workers:
            out, err = worker.communicate(timeout=15)
            assert worker.returncode == 0, err
            spans.append(json.loads(out))
            waits.append(err)
        (_, first_end), (second_start, _) = sorted(spans)
        assert second_start >= first_end + 0.25, (spans, waits)
        now = time.time()
        raw = json.dumps({"finished_at": now, "cooldown_until": now + 60, "reason": "LOGIN_REQUIRED"})
        ledger.write_text(raw, encoding="utf-8")
        refused = subprocess.run(command, capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
        assert refused.returncode == 75 and not refused.stdout and "cooldown active" in refused.stderr
        assert ledger.read_text(encoding="utf-8") == raw
        flags = work / "state" / "wrapup"
        flags.mkdir()
        (flags / "ytlock-test-worker").touch()
        refused = subprocess.run(command, capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
                                 env=dict(os.environ, AUTARCH_RUN_ID="ytlock-test-worker"))
        assert refused.returncode == 1 and not refused.stdout and "wrap-up requested" in refused.stderr
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
            worker.communicate()


def check_archive(tmp: Path) -> None:
    import archive
    import kb

    root = tmp / "archive-test"
    vault = archive.Archive(root)
    pack = root / "ventures/test/refs/old pack"
    pack.mkdir(parents=True)
    md, jpg = pack / "notes.md", pack / "shot.jpg"
    md.write_text("keep me", encoding="utf-8")
    jpg.write_bytes(b"frame")
    store = kb.KB(root)
    rel = pack.relative_to(root).as_posix()
    fields = {"title": "Archive test clip", "type": "video", "url": "", "creator": "",
              "date_published": "", "date_studied": date.today().isoformat(), "venture": "all",
              "areas": ["worker-ops"], "raw": rel + "/shot.jpg"}
    raw_source = store.create("source", fields, "")
    body_source = store.create("source", dict(fields, title="Archive body clip", raw=""),
                               f"See [frame](../../{rel}/shot.jpg).")
    other = store.create("source", dict(fields, title="Archive unrelated clip", raw=rel + "2/shot.jpg"), "")
    for path in ("secrets/file", ".git/index", "autarch/state/run.log", "autarch/state/tmp", "legacy/logs"):
        try:
            vault.local(path)
        except archive.ArchiveError:
            pass
        else:
            raise AssertionError(f"archive allowed protected path {path}")
    assert vault.local("autarch/state/tmp/own-folder")[0] == root / "autarch/state/tmp/own-folder"
    if not shutil.which("rclone"):
        print("Archive integration check skipped (rclone not installed).")
        return
    remote_root = tmp / "rclone-store"
    remote_root.mkdir()
    config = tmp / "rclone.conf"
    config.write_text(f"[archive]\ntype = alias\nremote = {remote_root.as_posix()}\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("RCLONE_")}
    with patch.dict(os.environ, dict(env, RCLONE_CONFIG=str(config)), clear=True), redirect_stdout(io.StringIO()):
        vault.push(pack, dest="tests/round-trip", keep_text=True, delete_local=True)
        remote = "archive:Autarch-archive/tests/round-trip"
        assert md.exists() and not jpg.exists(), "--keep-text did not keep only the text"
        assert "shot.jpg" in vault.rclone("lsf", remote).splitlines()
        assert "notes.md" not in vault.rclone("lsf", remote).splitlines()
        assert vault.records() == [[date.today().isoformat(), rel, remote, "5", "1", "notes.md"]]
        assert remote in kb.archive_hint(store.search("Archive test clip", kind="source")[0]["archive"])
        assert f"pull {remote}" in store.context(["worker-ops"], "archive")
        for path in (raw_source, body_source):
            note = kb.Note.read(path, "source")
            assert note.scalar("archive") == remote and not kb.field_warnings(note)
        assert not kb.Note.read(other, "source").scalar("archive")
        vault.pull(remote)
        assert jpg.read_bytes() == b"frame" and md.read_text(encoding="utf-8") == "keep me"
        # Real rclone copy succeeds, then check against a missing destination fails.
        rclone = vault.rclone

        def fail_check(command, *args, **kwargs):
            if command == "check":
                args = (args[0], remote + "/missing", *args[2:])
            return rclone(command, *args, **kwargs)

        with patch.object(vault, "rclone", side_effect=fail_check):
            try:
                vault.push(pack, dest="tests/not-verified", keep_text=True, delete_local=True)
            except archive.ArchiveError as exc:
                assert "rclone check failed" in str(exc)
            else:
                raise AssertionError("archive did not fail verification")
        assert jpg.exists() and md.exists() and len(vault.records()) == 1

        now = time.time()
        fresh = pack.with_name("fresh")
        fresh.mkdir()
        old_download = pack / "leftover.webm"
        other_download = fresh / "old.mp4"
        fresh_frame = fresh / "fresh.jpg"
        stale_kb = store.kb / "packs/stale.md"
        stale_kb.parent.mkdir()
        for path in (old_download, other_download, fresh_frame, stale_kb):
            path.write_bytes(b"test file")
        for path, days in ((md, 8), (jpg, 8), (old_download, 8), (pack, 8),
                           (other_download, 2), (fresh, 8), (stale_kb, 31)):
            os.utime(path, (now - days * archive.DAY,) * 2)
        vault.sweep(now)
        assert md.exists() and fresh_frame.exists()
        assert not any(p.exists() for p in (jpg, old_download, other_download, stale_kb))
        assert vault.rclone("lsf", archive.remote_path(rel)).splitlines() == ["shot.jpg"]
        assert len(vault.records()) == 2


def check_librarian(tmp: Path) -> None:
    """Exercise the actual prompt and dispatch wiring without starting a model or publishing a post."""
    from argparse import Namespace
    import kb
    import worker

    root = tmp / "librarian"
    state = root / "autarch" / "state"
    packs = root / "kb" / "packs"
    packs.mkdir(parents=True)
    wrap = state / "wrapup"
    wrap.mkdir(parents=True)
    store = kb.KB(root)
    fields = {"areas": ["youtube-shorts"], "evidence": [], "venture": "ai-youtube",
              "critical": "true", "strength": "anecdote", "status": "open", "date": date.today().isoformat()}
    first = store.create("finding", dict(fields, claim="Start voice immediately"), "").name.split("-")[0]
    global_id = store.create("finding", dict(fields, claim="Keep a global rule", areas=["writing"], venture="all"),
                             "").name.split("-")[0]
    ops_id = store.create("finding", dict(fields, claim="Guard the render", areas=["worker-ops"], venture="all"),
                          "").name.split("-")[0]
    omitted = [store.create("finding", dict(fields, claim=f"Critical detail {i}"), "").name.split("-")[0]
               for i in range(12)]
    brief = "Write a five-line plan.\nDo not create production files."
    not_relevant = (f"Critical findings checked and not relevant: {global_id} (No customer-facing copy), "
                    f"{ops_id} (covered by worker preamble)\n")
    references = (
        "- [Reference clip](https://example.invalid/clip), 0:00-0:03, and "
        "[shot timeline](ventures/ai-youtube/refs/example/timeline.md#opening). "
        "Compare how quickly the first motion makes the premise legible.\n"
        "- [Previous cut and critique](ventures/ai-youtube/example/CRITIC.md#first-shot). "
        "Compare whether the new opening fixes the held frame.\n"
        "- **Try this** [another clip](https://example.invalid/other), 0:01. "
        "Cut on the moving object so the held frame does not interrupt the action."
    )
    rules = f"## Rules that apply to this job\n- Show a number [{first}]\n\n{not_relevant}"
    legacy_pack = f"Areas: youtube-shorts\n\n{rules}"
    pack = (f"Areas: youtube-shorts\n\n## Primary references to study first\n\n"
            f"{worker.LIBRARIAN_MAKER_INSTRUCTION}\n\n{references}\n\n{rules}")
    generated_pack = pack
    mechanical = "## Open findings\nMechanical fallback"
    run_id = "a" * 32
    path = packs / f"{run_id}.md"
    calls = []

    def dispatch(a, message, run):
        calls.append((a, message, run.librarian, worker.preamble(run) + message))
        if run.librarian:
            assert run.record["thread_id"] == "workflow"
            create.assert_called_once()
            assert create.call_args.args[2] == "Librarian gathering references."
            assert worker.open_post(a.title, "Fake", a.effort, message, run) == (None, "")
            starter.assert_not_called()
            reply.assert_not_called()
            path.write_text(generated_pack, encoding="utf-8", newline="\n")
        else:
            assert worker.open_post(a.title, "Fake", a.effort, message, run)[0] == "workflow"
            starter.assert_called_once_with("workflow", "workflow", "Working.")
        return 0

    def raw(run, areas, title):
        assert not run.librarian and areas == "youtube-shorts"
        run.kb_context = mechanical

    base = Namespace(title="Librarian check", kb="youtube-shorts", effort="high", model="pinned",
                     zen=True, free=False, gemini=False, claude_api=False)

    def new_thread(role, title, message, *, on_create):
        assert role == "workflows" and brief not in message
        on_create("workflow")

    def admit(run, a, brief):
        run.check_queue_cancel()
        run.record["pool"] = "zen" if a.zen else "codex"
        return None

    with (patch.object(worker, "ROOT", root), patch.object(worker, "STATE", state),
          patch.object(worker, "WRAPUP", wrap), patch.object(worker, "WORKERS", state / "workers"),
          patch.object(worker.WorkerRun, "guard", admit),
          patch.object(worker.memguard, "Job") as stage_job, patch.object(worker.memguard, "finish") as finish,
          patch.object(worker, "_atomic_write"), patch.object(worker, "perform_pool", side_effect=dispatch),
          patch.object(worker, "load_kb_context", side_effect=raw) as load,
          patch.object(worker.discord, "new_thread", side_effect=new_thread) as create,
          patch.object(worker.discord, "edit_thread"), patch.object(worker.discord, "edit_message") as starter,
          patch.object(worker.discord, "post_to") as reply, redirect_stdout(io.StringIO())):
        def perform(**overrides):
            calls.clear()
            for mock in (create, starter, reply):
                mock.reset_mock()
            args = Namespace(**(vars(base) | overrides), brief=brief)
            run = worker.WorkerRun(run_id, base.title)
            run.job = Mock(cap_mb=1000)
            try:
                assert run.await_guard(args) is None
            except SystemExit as exc:
                assert exc.code == 0 and worker.wrap_up_requested(run_id)
            else:
                assert worker.perform(args, brief, run) == 0
            return run

        for overrides in ({"librarian": True}, {}, {"librarian": True, "kb": None}, {"zen": False}):
            with patch.dict(os.environ, {"AUTARCH_TEST_LIBRARIAN_FAIL": "0"}):
                run = perform(**overrides)
            stage, main = calls
            assert stage[0].effort == "medium" and stage[0].zen == main[0].zen and stage[0].model == base.model
            assert worker.LIBRARIAN_SECONDS == 25 * 60 and "You have 25 minutes." in stage[3]
            assert stage[2] and brief in stage[3] and f"kb/packs/{run_id}.md" in stage[3]
            assert all(f"kb.py {command}" in stage[3] for command in ("search", "context", "critical", "related"))
            assert "Critical findings checked and not relevant:" in stage[3]
            assert all(detail in stage[3] for detail in (
                "at most three craft or customer", "putting relevant hinted areas first",
                "applicable platform-rules and writing rules", "for ops or maintenance packs",
                '"covered by worker preamble"', "target, then give any caveat",
            ))
            assert stage[3].index("## Primary references to study first") < stage[3].index("## Rules that apply")
            assert worker.LIBRARIAN_MAKER_INSTRUCTION in stage[3]
            gap_send = 'python autarch/msg.py send principal "<lane/job>: kb gap - <question>; '
            assert gap_send in stage[3] and f'" --from {run_id}`' in stage[3]
            assert f"maker's job title ({base.title})" in stage[3]
            assert "If none qualify, send nothing." in stage[3]
            assert "at most once for this job" in stage[3]
            assert "Combine qualifying gaps in one short" in stage[3]
            assert stage[3].index("After writing the pack") < stage[3].index(gap_send)
            assert all(detail in stage[3] for detail in ("evidence IDs to the exact source notes",
                       "exact video", "prior attempt with its", "what to compare against",
                       "best available substitute", "Optional background only", "every making or critic job",
                       "latest critique or post-mortem", "same lane", '--type style', "across ventures and models",
                       "one to three compact **Try this** bullets", "exact artifact and where to look",
                       "why trying it could address the weakness"))
            assert not main[2] and main[0].effort == "high"
            assert "WHAT AUTARCH ALREADY KNOWS (follow it)" in main[3] and pack.strip() in main[3], run.librarian_note
            assert ("Where the task brief conflicts with this pack, follow the brief only if it gives a reason "
                    "for departing from the pack. Otherwise follow the pack. Report every conflict in your final report."
                    in main[3])
            assert all(f"[{ident}] (open) — Critical detail {i}" in main[3] for i, ident in enumerate(omitted))
            assert f"[{ops_id}]" not in main[3]
            assert main[3].index("## Primary references") < main[3].index("Before making anything")
            assert main[3].index("Before making anything") < main[3].index(references)
            assert main[3].index(references) < main[3].index("## Rules that apply")
            assert "Compare your output against those same references" in main[3]
            assert "Start with the librarian's pack below." in main[3] and "kb.py context" not in main[3]
            assert "only as needed" not in main[3]
            assert run.librarian_job is None
            finish.assert_called_with(stage_job.return_value, workers=worker.WORKERS)
            create.assert_called_once()
            reply.assert_called_once()
            assert f"{len(pack.encode('utf-8'))} bytes" in reply.call_args.args[1]
        load.assert_not_called()

        with patch.dict(os.environ, {"AUTARCH_TEST_LIBRARIAN_FAIL": "0"}):
            for malformed in (legacy_pack, pack.replace(references, ""), pack.replace(
                    worker.LIBRARIAN_MAKER_INSTRUCTION, "Open these if needed.")):
                generated_pack = malformed
                run = perform()
                assert not run.kb_pack and mechanical in calls[-1][3]
                assert "Fallback: mechanical KB context" in run.librarian_note
            generated_pack = pack.replace(references, "- No usable reference is known. Hook craft is unverified.")
            run = perform()
            assert run.kb_pack and "No usable reference is known." in calls[-1][3]
            generated_pack = pack

        path.unlink()
        with patch.dict(os.environ, {"AUTARCH_TEST_LIBRARIAN_FAIL": "1"}):
            perform(librarian=True)
            assert len(calls) == 1 and mechanical in calls[0][3] and brief in calls[0][3]
            assert "Fallback: mechanical KB context" in reply.call_args.args[1] and not path.exists()
            perform(librarian=True, kb=None)
            assert len(calls) == 1 and "WHAT AUTARCH ALREADY KNOWS" not in calls[0][3]
            assert "Fallback: no injected context" in reply.call_args.args[1]
            perform(kb_raw=True)
            assert create.call_args.args[2] == "Working."
            assert len(calls) == 1 and mechanical in calls[0][3] and "Librarian" not in reply.call_args.args[1]
        (wrap / run_id).touch()
        perform(librarian=True)
        assert not calls and not create.called
        (wrap / run_id).unlink()

    for missing in (pack.removesuffix(not_relevant), pack.replace(global_id, global_id + "9")):
        path.write_text(missing, encoding="utf-8")
        repaired, size = store.read_pack(path, ["youtube-shorts"])
        assert f"[{global_id}] (open) — Keep a global rule" in repaired
        assert all(f"[{ident}]" in repaired for ident in omitted)
        assert size == path.stat().st_size and path.read_text(encoding="utf-8") == missing
    full = pack + "x" * (kb.PACK_LIMIT_BYTES - len(pack.encode("utf-8")))
    path.write_text(full, encoding="utf-8", newline="\n")
    repaired, size = store.read_pack(path, ["youtube-shorts"])
    assert size == kb.PACK_LIMIT_BYTES and len(repaired.encode("utf-8")) > size
    for bad in (pack.replace(f"[{first}]", "[F9999]"),
                "## No citations", pack + "á" * kb.PACK_LIMIT_BYTES):
        path.write_text(bad, encoding="utf-8")
        try:
            store.read_pack(path, ["youtube-shorts"])
        except ValueError:
            pass
        else:
            raise AssertionError("a bad librarian pack was accepted")
    path.write_text(pack, encoding="utf-8")
    assert store.lint().packs == 1
    path.write_text(legacy_pack, encoding="utf-8")
    assert store.lint().packs == 1, "historical packs still lint"
    assert not store.search("Show a number", kind="legacy"), "librarian output was indexed as evidence"

    seen = []

    def stalled_pool(a, message, run):
        if run.librarian:
            child = run.spawn([sys.executable, "-B", "-c", "import time; time.sleep(60)"],
                              creationflags=NO_WINDOW)
            seen.append(child.pid)
            return child.wait(timeout=15)
        assert mechanical in worker.preamble(run) and not worker.alive(seen[0])
        return 0

    with (patch.object(worker, "ROOT", root), patch.object(worker, "STATE", state),
          patch.object(worker, "WRAPUP", wrap), patch.object(worker, "WORKERS", state / "workers"),
          patch.dict(os.environ, {"AUTARCH_TEST_LIBRARIAN_FAIL": "0"}),
          patch.object(worker, "LIBRARIAN_SECONDS", 2),
          patch.object(worker, "perform_pool", side_effect=stalled_pool),
          patch.object(worker, "load_kb_context", side_effect=raw), redirect_stdout(io.StringIO())):
        run = worker.WorkerRun(run_id, base.title)
        run.job = Mock(cap_mb=512)
        assert worker.perform(base, brief, run) == 0 and len(seen) == 1
        assert "timed out after 2 seconds" in run.librarian_note and not worker.alive(seen[0])


def check_muse(tmp: Path) -> None:
    """Validate both agent routes and private Drive fallback without contacting Google."""
    import io
    import zipfile
    import muse

    test = tmp / "muse"
    (test / "secrets").mkdir(parents=True)
    hidden = test / "secrets" / "note.txt"
    hidden.write_text("not for sharing", encoding="utf-8")
    hello = test / "hello.txt"
    hello.write_bytes(b"Hello from Autarch.\n")
    from types import SimpleNamespace

    info = hello.lstat()
    fields = {name: getattr(info, name) for name in (
        "st_dev", "st_ino", "st_size", "st_mode", "st_nlink", "st_mtime_ns", "st_atime_ns",
    )}
    before = SimpleNamespace(**(fields | {"st_atime_ns": info.st_atime_ns + 1}))
    after = SimpleNamespace(**(fields | {"st_atime_ns": info.st_atime_ns + 2}))
    with patch.object(muse.os, "fstat", side_effect=[before, after]):
        assert muse.read_checked(hello, info, 1024) == b"Hello from Autarch.\n"

    for field in ("st_size", "st_mtime_ns"):
        changed = SimpleNamespace(**(fields | {field: fields[field] + 1}))
        for checks, phase in (([changed], "checked"), ([before, changed], "read")):
            with patch.object(muse.os, "fstat", side_effect=checks):
                try:
                    muse.read_checked(hello, info, 1024)
                except muse.MuseError as exc:
                    assert str(exc) == f"Input changed while being {phase}."
                else:
                    raise AssertionError(f"Muse accepted a change in {field} while being {phase}")
    (test / "secrets" / "public-scrub.json").write_text(
        '{"deny":["Example Owner","Example Brand","owner@example.com"]}', encoding="utf-8"
    )
    (test / "secrets" / "account.json").write_text(
        '{"email":"owner@example.com","password":"never-share-this-example",'
        '"oauth":{"refresh_token":"example-stored-refresh-value",'
        '"token_uri":"https://example.com/token"}}', encoding="utf-8"
    )
    (test / "secrets" / "service_token.txt").write_text("example-raw-value\n", encoding="utf-8")
    (test / "secrets" / "signup.txt").write_text("Password: example-labeled-value\n", encoding="utf-8")
    profile = test / "secrets" / "edge-profile"
    profile.mkdir()
    (profile / "browser-state.json").write_text("not a credential entry", encoding="utf-8")
    with patch.object(muse, "ROOT", test):
        deny = muse.load_credentials()
    assert set(deny) == {"never-share-this-example", "example-stored-refresh-value",
                         "example-raw-value", "example-labeled-value"}
    public_only = "Example Owner at Example Brand, owner@example.com"
    assert public_only in muse.build_body(public_only, None, deny)
    body = muse.build_body("Please return the file name.", "Thursday", deny)
    assert body == "Please return the file name.\n\nDeadline: Thursday\n\n" + muse.FOOTER + "\n"
    duet_note = "Reply with one line."
    assert duet_note in muse.build_body("Reply.", None, deny, reply_notes=duet_note)
    (test / "autarch").mkdir()
    sender = "sender@example.com"
    routes = {
        "muse_sender": sender,
        "muse": dict(to="muse@example.com", subject_tag="[MUSE-TASK]", reply_format_notes="", max_zip_bytes=123),
        "duet": dict(to="duet@example.com", subject_tag="[DUET-TASK]", reply_format_notes=duet_note, max_zip_bytes=456),
    }
    (test / "autarch/config.json").write_text(json.dumps(routes), encoding="utf-8")
    with patch.object(muse, "ROOT", test):
        assert muse.sender_address(muse.local_config()) == sender
        assert muse.config().tag == "[MUSE-TASK]"
        assert muse.config("duet") == muse.Route("duet@example.com", 456, "[DUET-TASK]", duet_note)
    old, new = {"title": "Legacy Muse"}, {"title": "DUET", "agent": "duet"}
    assert muse.agent_tasks({"old": old, "new": new}, "muse") == [old]
    assert muse.agent_tasks({"old": old, "new": new}, "duet") == [new]
    for argv in (["muse.py", "--agent", "duet", "status"], ["muse.py", "status", "--agent", "duet"]):
        with patch.object(sys, "argv", argv), patch.object(muse, "status") as view:
            assert muse.main() == 0
            view.assert_called_once_with("duet")
    for bad in (lambda: muse.bundle(test, [hidden], deny),
                lambda: muse.build_body(r"Read C:\example\file.txt", "", deny),
                lambda: muse.build_body("Read autarch/state/queue.json", "", deny),
                lambda: muse.build_body("never-share-this-example", "", deny),
                lambda: muse.build_body("xo" + "xb-example123", "", deny),
                lambda: muse.build_body("access" + "_token = example12345678", "", deny)):
        try:
            bad()
        except muse.MuseError:
            pass
        else:
            raise AssertionError("Muse accepted a protected or credential-bearing input")
    assert "C:\\" in muse.build_body(r"Read C:\test", "", deny, allow_paths=True)
    other = test / "another.txt"
    other.write_bytes(b"Second attachment.\n")
    with patch.object(zipfile.time, "localtime", return_value=(2026, 12, 10, 1, 0, 0)) as clock:
        zipped = muse.bundle(test, [hello, other], deny)
        clock.return_value = (2026, 12, 10, 2, 0, 0)
        os.utime(hello, (1_700_000_000, 1_700_000_000))
        assert muse.bundle(test, [other, hello], deny) == zipped, "duplicate sends need a stable archive digest"
        clock.assert_not_called()
    with zipfile.ZipFile(io.BytesIO(zipped)) as archive:
        assert archive.namelist() == ["another.txt", "hello.txt"]
        assert archive.read("another.txt") == b"Second attachment.\n"
        assert archive.read("hello.txt") == b"Hello from Autarch.\n"
    assert muse.delivery(len(zipped), len(zipped)) == "email"
    assert muse.delivery(len(zipped), len(zipped) - 1) == "drive"
    archived = test / "input.zip"
    with zipfile.ZipFile(archived, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sub/example.txt", deny[0].encode("utf-16"))
    try:
        muse.bundle(test, [archived], deny)
    except muse.MuseError:
        pass
    else:
        raise AssertionError("Muse didn't inspect text inside the ZIP")

    owner = {"type": "user", "role": "owner", "emailAddress": sender}
    reader = {"type": "user", "role": "reader", "emailAddress": "muse@example.com"}
    with patch.object(muse, "ROOT", test), patch.object(muse, "checkpoint"), patch.object(muse, "api", side_effect=[
        {"user": {"emailAddress": sender}}, {"files": []}, {"id": "private-root"},
        {"permissions": [owner]}, {"id": "new-task"}, {}, {}, {}, {"permissions": [owner, reader]},
    ]) as api:
        file_id, link = muse.drive_link("fake", "test-task", "muse@example.com", body, zipped)
        assert file_id == "new-task" and link.endswith("/new-task")
        share = api.call_args_list[-2]
        assert "permissions?sendNotificationEmail=false" in share.args[0]
        assert share.kwargs["payload"] == reader
        assert b"TASK.md" in api.call_args_list[5].kwargs["data"]
        assert b"handoff.zip" in api.call_args_list[6].kwargs["data"]


def check_muse_pool(tmp: Path) -> None:
    import muse
    import worker

    at = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
    reset = "2026-12-11T21:30:00+00:00"
    status, reading, cleanup, text = muse.parse_reply(
        "STATUS: done\nTested.\nUSAGE: 18.5% used; resets 2026-12-11 4:30 PM ET\n"
        "\nOn Thu, Autarch wrote:\n> USAGE: 90% used; resets 2030-01-01 00:00 UTC")
    assert status == "done" and cleanup == "unconfirmed" and "90%" not in text
    assert reading == dict(used_percent=18.5, resets_at=reset, estimated=False)
    status, reading, cleanup, _ = muse.parse_reply(
        "<div>STATUS: partial</div><p>OWNER_TRASH: no</p>"
        "<div>USAGE: ~42% used; resets 2026-12-11T21:30Z</div>"
        '<div class="gmail_quote">USAGE: 0% used; resets 2026-12-12 00:00 UTC</div>', "text/html")
    assert (status, reading["used_percent"], reading["resets_at"], reading["estimated"], cleanup) == (
        "partial", 42.0, reset, True, "not_trashed")
    assert muse.parse_reply("No protocol\n> STATUS: done\n> USAGE: 1% used; resets 2026-12-10 19:00 UTC")[:2] == (
        "unreported", None)
    assert muse.parse_reply("STATUS: blocked\nUSAGE: 101% used; resets 2026-12-10 19:00 UTC")[:2] == (
        "blocked", None)
    assert muse.parse_reply("STATUS: needs_owner\nUSAGE: 5% used; resets tomorrow")[:2] == ("needs_owner", None)
    reading["read_at"] = at.isoformat()
    assert muse.admission_reason(reading, 95, at + timedelta(days=7)) is None
    assert "unknown" in muse.admission_reason(reading, 95, at + timedelta(days=7, seconds=1))
    assert muse.admission_reason(dict(reading, resets_at=(at + timedelta(days=10)).isoformat()),
                                95, at + timedelta(days=8)) is None
    assert "stop at 95%" in muse.admission_reason(dict(reading, used_percent=95), 95, at)
    pending = {"legacy": {"status": "sent", "sent_at": at.isoformat()},
               "other": {"agent": "duet", "status": "sent", "sent_at": at.isoformat()}}
    with patch.object(muse, "read_usage", return_value=None):
        try:
            muse.check_admission(pending, 95, 1, timedelta(days=1), at)
        except muse.SendRefused as exc:
            assert "1 task(s) in flight" in str(exc)
        else:
            raise AssertionError("Muse allowed a second active handoff")
        muse.check_admission(pending, 95, 1, timedelta(days=1), at + timedelta(days=1))

    root = tmp / "muse-worker"
    state = root / "autarch" / "state"
    scratch = state / "tmp"
    scratch.mkdir(parents=True)
    (root / "journal").mkdir()
    (root / "secrets").mkdir()
    route = dict(to="muse@example.com", max_zip_bytes=18_000_000, subject_tag="[MUSE-TASK]", reply_format_notes="")
    sender = "sender@example.com"
    (root / "autarch/config.json").write_text(json.dumps({"muse_sender": sender, "muse": route}), encoding="utf-8")
    brief = "Read input.txt and report what you'd change."
    (root / "input.txt").write_text("example", encoding="utf-8")
    for invalid in ("Ask Kevin for the file.", "Read docs/local.md", r"Read C:\example\Desktop\file.txt"):
        try:
            muse.checked_brief("Check", invalid, muse.Route("muse@example.com", 123, "[MUSE-TASK]", ""), (),
                               external=True)
        except muse.MuseError:
            pass
        else:
            raise AssertionError("Muse accepted an internal brief")
    response = muse.EmailMessage()
    response["From"] = route["to"]
    response.set_content("STATUS: needs_owner\nOWNER_TRASH: no\n" + "x" * 1650 + "\nend marker\n"
                         "USAGE: 97% used; resets 2026-12-11 21:30 UTC")
    response.add_attachment(b"saved attachment", maintype="text", subtype="plain", filename="answer.txt")
    events = []

    def gmail(url, *, access, method="GET", payload=None):
        assert access == "fake"
        if url.endswith("/messages/send"):
            sent = muse.BytesParser(policy=muse.policy.default).parsebytes(muse.unb64(payload["raw"]))
            assert sent["Subject"] == "[MUSE-TASK] Review input" and "Read input.txt" in sent.get_body().get_content()
            assert str(sent["From"]) == sender and str(sent["To"]) == route["to"]
            assert re.fullmatch(r"<muse-[0-9a-f]{16}@example\.com>", str(sent["Message-ID"]))
            assert [part.get_filename() for part in sent.iter_attachments()] == ["handoff.zip"]
            assert next(iter(muse.ledger().values()))["status"] == "sending"
            events.append("send")
            return {"id": "sent", "threadId": "test-thread"}
        if url.endswith("/messages/reply?format=raw"):
            return {"raw": muse.b64(response.as_bytes()), "internalDate": int(at.timestamp() * 1000)}
        if url.endswith("/threads/test-thread?format=minimal"):
            labels = ["TRASH"] if "trash" in events else ["INBOX"]
            return {"messages": [{"id": "sent", "labelIds": ["SENT"] + labels}, {"id": "reply", "labelIds": labels}]}
        if url.endswith("/threads/test-thread/trash"):
            record = next(iter(muse.ledger().values()))
            assert method == "POST" and record["replies"] == ["reply"]
            folder = muse.reply_folder(record, "reply")
            assert (folder / "body.txt").is_file()
            assert (folder / "003-answer.txt").read_bytes() == b"saved attachment"
            assert muse.read_usage()["used_percent"] == 97
            events.append("trash")
            return {}
        raise AssertionError("Unexpected Muse API request")

    run_id = "a" * 32
    with (patch.object(worker, "ROOT", root), patch.object(worker, "STATE", state),
          patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "WORKER_RUNS", state / "runs"),
          patch.object(worker, "RESULTS", state / "runs" / "results"), patch.object(worker, "WRAPUP", state / "wrapup"),
          patch.object(worker.nowindow, "install"), patch.object(worker.WorkerRun, "await_guard", return_value=None),
          patch.object(worker, "open_post", return_value=("workflow", "Muse workflow")) as opened,
          patch.object(worker, "close_post") as closed, patch.object(worker.discord, "post_to") as post,
          patch.object(worker.worker_mail, "send") as mail, patch.dict(os.environ),
          patch.object(muse, "ROOT", root), patch.object(muse, "STATE", state / "muse"),
          patch.object(muse, "TMP", scratch), patch.object(muse, "now", return_value=at),
          patch.object(muse, "access_token", return_value="fake"), patch.object(muse, "api", side_effect=gmail)):
        req = dict(title="Review input", brief=brief, muse=True, attach=[str(root / "input.txt")],
                   parent_run_id="director")
        worker.request_path(run_id).write_text(json.dumps(req), encoding="utf-8")
        assert worker.run_detached(run_id) == 1
        result = json.loads((worker.RESULTS / f"{run_id}.json").read_text(encoding="utf-8"))
        assert result["parent_run_id"] == "director"
        assert events == ["send", "trash"]
        assert result["pool"] == "muse" and result["model"] == "Muse (external)"
        assert result["muse_status"] == "needs_owner" and result["code"] == 1
        assert "end marker" not in result["report"] and "did not or could not trash" in result["report"]
        assert "Muse STATUS: needs_owner" in result["report"] and "/reply/body.txt" in result["report"]
        assert "end marker" in post.call_args.args[1]
        assert "needs_owner" in mail.call_args.args[2]
        assert opened.call_args.args[1] == "Muse (external)"
        closed.assert_called_once()
        shown = io.StringIO()
        with redirect_stdout(shown):
            worker.show_results(1)
        assert "Muse STATUS: needs_owner" in shown.getvalue()
        assert "Muse: 97% of weekly limit used, resets" in worker.usage_text()
        assert next(iter(muse.ledger().values()))["trashed_at"]

        refused_id = "b" * 32
        worker.request_path(refused_id).write_text(json.dumps(req), encoding="utf-8")
        assert worker.run_detached(refused_id) == 4 and events == ["send", "trash"]
        refused = json.loads((worker.RESULTS / f"{refused_id}.json").read_text(encoding="utf-8"))
        assert "stop at 95%" in refused["report"]


def check_tell_parser(tmp: Path) -> None:
    import tell

    title, body = "Review the sample", "This is a test approval."
    state = tmp / "tell-state"
    state.mkdir()
    (state / "inbox.jsonl").write_text('{"id":"1","at":"2026-12-10","channel":"chat","text":"test"}\n',
                                        encoding="utf-8")
    note = tmp / "tell-note.txt"
    note.write_text(f"{title}\n{body}\n", encoding="utf-8")
    help_cases = [["--help"], ["approval", "--help"], ["approval", "--task", "--help"],
                  ["approval", "--title", "--help"], ["-h", "approval"]]
    help_cases.extend([command, "-h"] for command in ("chat", "log", "decide", "inbox", "approvals"))
    error_cases = [
        (["approval", "-x"], "unrecognized arguments"),
        (["approval", "--tit", title, body], "unrecognized arguments"),
        (["approval", "--title"], "expected one argument"),
        (["approval", "--title=", body], "title must be at least 10 characters"),
        (["approval", "--title", "Short", body], "title must be at least 10 characters"),
        (["approval", "--title=-Invalid title", body], "title must not start"),
        (["approval", "--title", title, ""], "body must be at least 10 characters"),
        (["approval", "--title", title, "Too short"], "body must be at least 10 characters"),
        (["approval", "--title", title, " -Invalid body"], "body must not start"),
        (["approval", title], "body must be at least 10 characters"),
        (["chat", "  "], "nothing to send"),
        (["chat", "Message", "--unknown"], "unrecognized arguments"),
        (["log", "--file", str(note), "More text"], "either --file or inline text"),
        (["decide", "A1", "approved", "--unknown"], "unrecognized arguments"),
        (["inbox", "--unknown"], "unrecognized arguments"),
        (["approvals", "--unknown"], "unrecognized arguments"),
    ]
    with (patch.object(tell, "STATE", state),
          patch.object(tell.discord, "new_thread", return_value=("T1", ["M1"])) as thread,
          patch.object(tell.discord, "post", return_value=["M2"]) as post,
          patch.object(tell.discord, "post_to") as reply, patch.object(tell.discord, "edit_thread") as edit):
        for argv in help_cases:
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                assert tell.main(argv) == 0, argv
            assert "usage:" in output.getvalue() and not errors.getvalue(), argv
        for argv, message in error_cases:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                assert tell.main(argv) == 2, argv
            assert message in errors.getvalue(), (argv, errors.getvalue())
        for send in (thread, post, reply, edit):
            send.assert_not_called()
        assert sorted(p.name for p in state.iterdir()) == ["inbox.jsonl"]

        with redirect_stdout(io.StringIO()):
            assert tell.main(["approval", "--task", "--keep-url", "example.test", "--file", str(note)]) == 0
            assert tell.main(["chat", "Valid message"]) == 0
        thread.assert_called_once()
        assert thread.call_args.args[0] == "approvals"
        assert thread.call_args.args[1].endswith(title) and body in thread.call_args.args[2]
        record, = tell._records()
        assert (record["title"], record["text"], record["kind"], record["keep_urls"]) == (
            title, body, "task", ["example.test"])
        post.assert_called_once_with("chat", "Valid message")


def check_tell_attachments(tmp: Path) -> None:
    from contextlib import chdir
    from email import policy
    from email.parser import BytesParser

    import tell

    root = tmp / "tell-attachments"
    (root / "secrets").mkdir(parents=True)
    (root / "clip.MP4").write_bytes(b"clip data")
    (root / "still image.png").write_bytes(b"image data")
    (root / "secrets" / "private.jpg").touch()
    (root / "folder.png").mkdir()
    (root / "note.txt").touch()
    outside = tmp / "outside.png"
    outside.touch()
    with (root / "oversize.mp4").open("wb") as large:
        large.truncate(tell.ATTACH_LIMIT + 1)
    refusals = [
        ("secrets/private.jpg", "inside secrets/"),
        (str(outside), "inside the repo"),
        ("../outside.png", "inside the repo"),
        ("note.txt", "unsupported attachment extension"),
        ("folder.png", "regular files"),
        ("missing.png", "cannot read attachment"),
        ("oversize.mp4", "exceeds 10 MB; re-encode"),
    ]
    try:
        (root / "alias.jpg").symlink_to(root / "secrets" / "private.jpg")
    except OSError:  # Windows may require developer mode or elevation.
        pass
    else:
        refusals.append(("alias.jpg", "inside secrets/"))

    def read_form(upload):
        content_type = upload.kwargs["content_type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        parts = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii") + upload.kwargs["data"])
        payload, *files = parts.iter_parts()
        return json.loads(payload.get_payload(decode=True)), files

    title = "Review the clip"
    body = "Please watch this before publication."
    approval_args = ["approval", "--title", title, body]

    with (chdir(root), patch.object(tell, "ROOT", root.resolve()),
          patch.object(tell, "STATE", root / "state"),
          patch.object(tell.discord, "settings",
                       return_value={"channels": {"chat": "chat-id", "approvals": "forum-id"},
                                     "token": "fake"}) as settings,
          patch.object(tell.discord, "_req", side_effect=[{"id": "with-files"}, {"id": "remainder"}]) as request,
          redirect_stdout(io.StringIO())):
        for argv in (["chat", "Review"], approval_args):
            for bad_path, message in refusals:
                with redirect_stderr(io.StringIO()) as errors:
                    assert tell.main([*argv, "--attach", "clip.MP4", "--attach", bad_path]) == 2
                assert message in errors.getvalue(), (argv, bad_path, errors.getvalue())
        with redirect_stderr(io.StringIO()) as errors:
            assert tell.main(["log", "Review", "--attach", "clip.MP4"]) == 2
        assert "unrecognized arguments" in errors.getvalue()
        settings.assert_not_called()
        request.assert_not_called()
        assert not (root / "state").exists()

        first = "Review " + "a" * tell.discord.MAX
        text = first + " tail"
        assert tell.main(["chat", "--attach", "clip.MP4", text, "--attach", "still image.png"]) == 0
        upload, followup = request.call_args_list
        assert upload.args == ("POST", "/channels/chat-id/messages", "fake")
        payload, (clip, image) = read_form(upload)
        chunks = tell.discord._chunks(text)
        assert payload["content"] == chunks[0] and payload["allowed_mentions"] == {"parse": []}
        assert payload["attachments"] == [{"id": 0, "filename": "clip.MP4"},
                                          {"id": 1, "filename": "still_image.png"}]
        for index, (part, data) in enumerate(((clip, b"clip data"), (image, b"image data"))):
            assert part.get_param("name", header="Content-Disposition") == f"files[{index}]"
            assert part.get_filename() == payload["attachments"][index]["filename"]
            assert part.get_payload(decode=True) == data
        assert followup.args == (*upload.args, {"content": chunks[1], "allowed_mentions": {"parse": []}})
        outbox = json.loads((root / "state" / "outbox.jsonl").read_text(encoding="utf-8"))
        assert (outbox["text"], outbox["messages"]) == (text, ["with-files", "remainder"])

        request.reset_mock()
        request.side_effect = [{"id": "approval-thread"}]
        assert tell.main([*approval_args, "--attach", "clip.MP4", "--attach", "still image.png"]) == 0
        request.assert_called_once()
        upload = request.call_args
        assert upload.args == ("POST", "/channels/forum-id/threads", "fake")
        starter, (clip, image) = read_form(upload)
        assert set(starter) == {"name", "message"} and starter["name"].endswith(title)
        message = starter["message"]
        assert body in message["content"] and message["allowed_mentions"] == {"parse": []}
        assert message["attachments"] == payload["attachments"]
        assert [(part.get_param("name", header="Content-Disposition"), part.get_filename(),
                 part.get_payload(decode=True)) for part in (clip, image)] == [
            ("files[0]", "clip.MP4", b"clip data"), ("files[1]", "still_image.png", b"image data")]
        record, = tell._records()
        assert (record["kind"], record["state"], record["thread"], record["messages"]) == (
            "decision", "pending", "approval-thread", ["approval-thread"])


def check_runner_unicode_logging(tmp: Path) -> None:
    import run
    import workflows

    state = tmp / "unicode-runner"
    when = datetime(2026, 12, 11, 10, 32, 53, tzinfo=timezone.utc)
    threads = [
        {"id": str(144 * 10**16 + i), "name": f"\U0001f6e0 Caf\u00e9 {i}",
         "thread_metadata": {"archived": False}}
        for i in range(2)
    ]
    report = "Done \u2014 \U0001f6e0 \u6771\u4eac"
    discord = workflows.discord
    with patch.object(run.feed.threading, "Thread"):
        mirror = run.feed.Feed(run.log, lambda: 1, "opus", "high")
    mirror.sweep_workflows()
    mirror.post("log", report)

    with (io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict") as console,
          redirect_stdout(console),
          patch.object(run, "STATE", state), patch.object(run, "now", return_value=when),
          patch.object(workflows, "active_workers", return_value=[]),
          patch.object(discord, "active_forum_threads", return_value=threads),
          patch.object(discord, "get_thread", side_effect=threads),
          patch.object(discord, "recent", return_value=[]),
          patch.object(discord, "post_to") as notice,
          patch.object(discord, "edit_thread") as archive,
          patch.object(discord, "post") as post,
          patch.object(mirror.q, "get", side_effect=[
              mirror.q.get_nowait(), mirror.q.get_nowait(), SystemExit,
          ])):
        try:
            mirror._run()
        except SystemExit:
            pass  # Terminate the synchronous feed loop after both items.
        output = console.buffer.getvalue().decode("cp1252")

    log = (state / "run.log").read_text(encoding="utf-8")
    assert "feed:" not in log, log
    for thread in threads:
        tid, title = thread["id"], thread["name"]
        assert f"workflows: Closed {tid} {title}" in log
        assert title.encode("cp1252", "backslashreplace").decode("cp1252") in output
        notice.assert_any_call(tid, workflows.ORPHAN_NOTICE, nonce=f"o{tid}")
        archive.assert_any_call(tid, name="\u274c " + title[2:], archived=True, locked=True)
    assert notice.call_count == archive.call_count == 2
    post.assert_called_once_with("log", report)


def check_pacing(tmp):
    import pacing

    h = pacing.HOUR
    now = datetime(2026, 12, 11, 21, tzinfo=timezone.utc).timestamp()
    reset = now + 48 * h
    reading = {"at": now, "seven_day": 55, "seven_day_resets": reset, "five_hour": 14}
    for baseline, verdict in [(50, "under pace"), (33, "on pace"), (0, "over pace")]:
        result = pacing.assess("claude", reading, {now - 24 * h: baseline}, {}, now)
        assert result.verdict == verdict, result
        assert result.recent == (55 - baseline) / 24
        assert result.window == 55 / 120
    crossed = {now - 22 * h: 93, now - 20 * h: 2}
    result = pacing.assess("claude", dict(reading, seven_day=22, seven_day_resets=now + 148 * h),
                           crossed, {}, now)
    assert result.recent == 1 and result.window == 22 / 20
    missing_reset = dict(reading, seven_day=22, seven_day_resets=None)
    assert pacing.assess("claude", missing_reset, crossed, {}, now).reset is None
    crossed.update({at - pacing.WEEK: used for at, used in crossed.items()})
    result = pacing.assess("claude", missing_reset, crossed, {}, now)
    assert result.inferred and result.reset == now - 21 * h + pacing.WEEK and result.recent == 1
    result = pacing.assess("claude", dict(reading, seven_day_resets=now - h), crossed, {}, now)
    assert result.reason == "awaiting post-reset reading" and result.deadline_projection is None

    codex = {"stop_at_used_percent": 90, "plan_change": {"date": "2026-12-13"}}
    cx = {"at": now, "weekly_used_percent": 55, "weekly_resets": reset}
    result = pacing.assess("codex", cx, {now - 24 * h: 30}, codex, now)
    assert result.deadline == now + 32 * h and result.ceiling == 90
    assert result.required == 35 / 29 and result.deadline_projection < result.reset_projection
    assert pacing.plan_change(codex, now + 32 * h) is None
    assert pacing.weekly_reading("codex", {"window": "5-hour", "used_percent": 99}) == (None, None)
    gemini = {"at": now - 3 * h, "left_percent": 1, "resets": reset}
    result = pacing.assess("gemini", gemini, {}, {}, now)
    assert result.used == 99 and result.reason == "stale reading" and result.early_hours == 0

    state = tmp / "pacing"
    state.mkdir()
    (state / "usage.json").write_text(json.dumps({"claude": reading}), encoding="utf-8")
    history = state / "usage-history.jsonl"
    rows = [{"source": "claude", "at": now - 24 * h, "claude_7d": 50},
            {"source": "codex", "at": now - 2 * h, "claude_7d": 1, "codex_weekly": 40}]
    history.write_text("\n".join(map(json.dumps, rows)) + "\n{", encoding="utf-8")
    assert pacing.history(history)["claude"] == {now - 24 * h: 50}
    assert "Claude 7-day under pace (35 points unused)" in pacing.notice(state, now)
    assert pacing.notice(state, now) is None
    later = now + pacing.NOTICE_INTERVAL
    (state / "usage.json").write_text(json.dumps({"claude": dict(reading, at=later, seven_day=99)}),
                                     encoding="utf-8")
    (state / "usage-history.jsonl").write_text(json.dumps(
        {"source": "claude", "at": now, "claude_7d": 55}), encoding="utf-8")
    assert pacing.notice(state, later) is None  # a four-hour sample cannot trigger a projection
    (state / "usage.json").write_text(json.dumps({"claude": dict(reading, at=later, seven_day=100)}),
                                     encoding="utf-8")
    assert "Claude 7-day over pace (44h early)" in pacing.notice(state, later)


def check_release(tmp: Path) -> None:
    import hashlib
    from argparse import Namespace

    import release
    import worker

    repo = tmp / "release-fixture"
    repo.mkdir()
    state = repo / "state"
    state.mkdir()
    artifact = repo / "test artifact.pdf"
    artifact.write_bytes(b"first render")
    sha256 = hashlib.sha256(b"first render").hexdigest()
    report = repo / "critic.md"
    output = io.StringIO()
    finding = "The music could not be heard on the customer surface."
    message_id = str(1 << 57)
    maker, director, sibling, critic, direct_child, unknown = (f"{i:032x}" for i in range(1, 7))
    workers = state / "workers"
    results = workers / "runs" / "results"
    results.mkdir(parents=True)

    def worker_row(run_id, title, parent_run_id=None, *, finished=None):
        folder = workers if finished is None else results
        record = {"title": title, "parent_run_id": parent_run_id}
        if finished is not None:
            record["finished"] = finished
        (folder / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")

    def verdict(result, target=artifact, critic_id=critic, maker_id=None):
        args = ["verdict", str(target), "--result", result,
                "--critic-report", str(report), "--critic-run-id", critic_id,
                "--reference", "Rival demo", "--reference", "Previous catalogue",
                "--finding", finding]
        if maker_id:
            args.extend(("--maker-run-id", maker_id))
        return release.main(args)

    def check():
        return release.main(["check", str(artifact)])

    def override(approval):
        return release.main(["override", str(artifact), "--approval", approval,
                             "--reason", "Kevin explicitly authorized these bytes.",
                             "--finding", "Playback on a phone is still unverified."])

    def save_owner_message(text, channel="chat"):
        record = {"id": message_id, "channel": channel, "text": text}
        (state / "inbox.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

    with (patch.object(release, "STATE", state), patch.object(worker, "ROOT", repo),
          patch.object(worker, "prepare_knowledge") as prepare,
          patch.object(worker, "perform_pool", return_value=0) as pool,
          patch.dict(os.environ, {worker.RUN_ID_ENV: ""}), redirect_stdout(output)):
        assert verdict("PASS") == 1  # A missing report cannot clear the gate.
        report.write_text(finding, encoding="utf-8")
        assert check() == 1 and sha256 in output.getvalue()
        worker_row(maker, "Maker", director, finished=time.time())
        worker_row(director, "Critic and director")
        worker_row(sibling, "Critic from the director", director, finished=time.time())
        worker_row(direct_child, "Critic from the maker", maker)
        assert verdict("PASS", critic_id=unknown) == 1
        assert verdict("PASS", critic_id=maker) == 1
        assert verdict("PASS", critic_id=sibling) == 1  # Missing maker ID cannot hide a shared launcher.
        assert verdict("PASS", critic_id=sibling, maker_id=maker) == 1
        assert verdict("PASS", critic_id=director, maker_id=maker) == 1
        assert verdict("PASS", critic_id=direct_child, maker_id=maker) == 1
        assert check() == 1
        worker_row(critic, "Critic independent")
        assert verdict("PASS", maker_id=critic) == 1
        with patch.dict(os.environ, {worker.RUN_ID_ENV: maker}):
            assert verdict("PASS", maker_id=maker) == 1
        with patch.dict(os.environ, {worker.RUN_ID_ENV: critic}):
            assert verdict("PASS", maker_id=maker) == 0 and check() == 0, output.getvalue()
        decision = release.Decision(artifact)
        row = decision.read("verdict")
        assert row["sha256"] == sha256 and row["artifact"] == str(artifact.resolve())
        assert row["critic_report"] == str(report.resolve()) and row["critic_run_id"] == critic
        assert row["maker_run_id"] == maker
        assert verdict("PASS", critic_id=director) == 1  # Retain known maker provenance across verdicts.
        assert row["date"] and row["references"] == ["Rival demo", "Previous catalogue"]

        artifact.write_bytes(b"second render")
        assert check() == 1
        artifact.write_bytes(b"first render")
        assert verdict("FAIL", critic_id=maker) == 0 and check() == 1 and "has a FAIL verdict" in output.getvalue()
        assert verdict("CANNOT_JUDGE", critic_id=unknown) == 0 and check() == 1
        assert "has a CANNOT_JUDGE verdict" in output.getvalue()

        brief = f"<!-- release: {artifact.name} -->\nUpload the PDF."
        run = Mock()
        assert worker.perform(Namespace(muse=False), brief, run) == 4
        assert "REFUSED (release gate)" in output.getvalue()
        assert worker.perform(Namespace(muse=True), "<!-- release: -->", run) == 4
        prepare.assert_not_called()
        pool.assert_not_called()

        assert override(message_id) == 1
        save_owner_message("Yes, proceed.")
        assert override(message_id) == 1
        save_owner_message(f"Override release {'0' * 64}")
        assert override(message_id) == 1
        save_owner_message(f"Override release {sha256}")
        assert override(message_id) == 0 and check() == 0
        row = decision.read("override")
        assert row["approval"] == row["owner_message_id"] == message_id and row["reason"]
        assert row["open_findings"] == [finding, "Playback on a phone is still unverified."]
        assert "WARNING: owner override" in output.getvalue()

        assert worker.perform(Namespace(muse=False), brief + "\n<!-- release: missing.pdf -->", run) == 4
        pool.assert_not_called()
        assert worker.perform(Namespace(muse=False), brief, run) == 0
        pool.assert_called_once()
        artifact.write_bytes(b"second render")
        assert check() == 1
        artifact.write_bytes(b"first render")

        # A later verdict reopens the gate. An approved decision must cite the override and have an owner reply.
        assert verdict("FAIL") == 0 and check() == 1
        approval_id = "A-test"
        record = {"id": approval_id, "state": "approved", "text": f"Override release {sha256}"}
        (state / "approvals.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        assert override(approval_id) == 1
        save_owner_message(release.APPROVED_REPLY + "Approved.", f"approval {approval_id}")
        assert override(approval_id) == 0 and check() == 0

        package = repo / "listing"
        package.mkdir()
        page = package / "copy.md"
        page.write_text("Listing copy", encoding="utf-8")
        (workers / f"{critic}.json").unlink()
        worker_row(critic, "Critic independent", finished=time.time() - 31 * 86400)
        assert verdict("PASS", package) == 1
        worker_row(critic, "Critic independent", finished=time.time())
        assert verdict("PASS", package) == 0
        assert release.main(["check", str(package)]) == 0
        original = release.artifact_hash(package)
        page.rename(package / "description.md")
        assert release.artifact_hash(package) != original
        page = package / "description.md"
        page.rename(package / "copy.md")
        assert release.artifact_hash(package) == original
        (package / "empty").mkdir()
        assert release.main(["check", str(package)]) == 1


def main() -> int:
    import discord

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--require-clean", action="store_true", help="refuse to load uncommitted code")
    args = ap.parse_args()
    scratch = HERE / "state" / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="selftest-", dir=scratch, ignore_cleanup_errors=True) as folder:
        tmp = Path(folder)
        request_log = tmp / "discord-requests.log"
        # The copied runner and any Python children inherit the same block and audit file.
        with patch.dict(os.environ, {discord.SELFTEST_REQUEST_LOG: str(request_log)}):
            problems = run_checks(tmp, require_clean=args.require_clean)
        if request_log.exists():
            methods = ", ".join(request_log.read_text(encoding="utf-8").splitlines())
            problems.append(f"blocked unmocked Discord requests ({methods}); mock them in the selftest")
    if problems:
        print("SELFTEST FAILED\n" + "\n".join(problems))
        return 1
    print("SELFTEST PASSED")
    return 0


def run_checks(tmp: Path, *, require_clean: bool) -> list[str]:
    problems = []
    for f in sorted([*HERE.glob("*.py"), *HERE.glob("*.pyw")]):
        try:
            compile(f.read_bytes(), str(f), "exec")
        except (OSError, SyntaxError) as e:
            problems.append(f"{f.name} does not compile: {e}")
    if not problems and not check_health_processes():
        problems.append("health process test did not exclude desktop Codex or preserve fallback")
    if not problems and not check_opencode_retry():
        problems.append("opencode retry classifier or thread-name limit check failed")
    if require_clean:
        status = subprocess.run(["git", "status", "--porcelain", "--", "autarch", "start.ps1"], cwd=ROOT,
                                capture_output=True, text=True, creationflags=NO_WINDOW)
        if status.returncode != 0 or status.stdout.strip():
            problems.append("could not verify clean committed code:\n" + (status.stdout or status.stderr).strip())
    if not problems:
        try:
            check_release(tmp)
            check_tell_parser(tmp)
            check_tell_attachments(tmp)
            check_kb(tmp)
            check_kb_sleep(tmp)
            check_handoff_restart(tmp)
            check_maintenance_warnings(tmp)
            check_ytlock(tmp)
            check_watch(tmp)
            check_archive(tmp)
            check_muse(tmp)
            check_muse_pool(tmp)
            check_librarian(tmp)
            check_runner_guard(tmp)
            check_runner_unicode_logging(tmp)
            check_effort(tmp)
            check_reminders(tmp)
            check_status(tmp)
            check_claude_api(tmp)
            check_claude_wrapper(tmp)
            check_worker_mail(tmp)
            check_workflow_chat(tmp)
            check_handoffs(tmp)
            check_handoff_reminders(tmp)
            check_worker_stop(tmp)
            check_memguard(tmp)
            check_health_acks(tmp)
            check_nested_memguard(tmp)
            check_wait_results(tmp)
            check_pacing(tmp)
            with redirect_stdout(io.StringIO()):
                check_scheduler(tmp)
            check_browser_slots(tmp)
            check_browser_handoffs(tmp)
            check_housekeeping_owner_hold(tmp)
            check_open_owner_tab(tmp)
            check_public_sync(tmp)
            check_windowless_guard(tmp)
            check_nowindow(tmp)
            check_sync_safety(tmp)
            check_no_new_consoles(tmp)
            check_principal_api(tmp)
            shutil.copytree(HERE, tmp / "autarch", ignore=shutil.ignore_patterns("state", "__pycache__"))
            (tmp / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
            (tmp / "driver.py").write_text(DRIVER, encoding="utf-8")
            r = subprocess.run([sys.executable, "-B", "-X", "utf8", str(tmp / "driver.py"), str(tmp), str(tmp / "fake_claude.py")],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=200, env=dict(os.environ, PYTHONUNBUFFERED="1"), creationflags=NO_WINDOW)
            if r.returncode != 0:
                reason = r.stderr.strip().splitlines()[-1:] or [f"driver exited with code {r.returncode}"]
                problems.append("offline runner test failed: " + reason[0] + "\n" + r.stdout.strip()[-900:])
        except subprocess.TimeoutExpired:
            problems.append("offline runner test timed out")
        except AssertionError as e:
            frame = traceback.extract_tb(e.__traceback__)[-1]
            problems.append(f"selftest check failed at {frame.name}:{frame.lineno}: {e or frame.line}")
    return problems


if __name__ == "__main__":
    sys.exit(main())
