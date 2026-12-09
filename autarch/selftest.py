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
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
from contextlib import nullcontext, redirect_stdout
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
    discord.owner_messages_since = lambda cursor, threads=None: ([], cursor)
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
        "2:00 PM": "2026-12-07T19:00Z",
        "tomorrow 9:30 AM": "2026-12-07T14:30Z",
    }
    for value, expected in cases.items():
        assert remind.parse_when(value, at) == stamp(expected), value
    assert remind.parse_when("1:30 AM", stamp("2026-11-01T05:35Z")) == stamp("2026-11-01T06:30Z")
    assert remind.parse_when("2:30 AM", stamp("2026-03-08T06:30Z")) == stamp("2026-03-09T06:30Z")
    for value, relative_to in (("+0m", at), ("Dec 6 2:00 PM", at), ("2026-12-01T00:00Z", at),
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
          patch.object(wait, "workers", return_value=set()), patch.object(sys, "argv", ["wait.py"])):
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
        assert not {"Agent", "Task", "WebSearch"} & allow
        assert argv[argv.index("--disallowedTools") + 1:][:3] == ["Agent", "Task", "WebSearch"]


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
        one = meter.money(cfg["per_run_max_usd"]) + Decimal("5.280")  # Sonnet cushion: 1M input + 128K output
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

    def spawn(cmd):
        started.append(cmd)
        return 1

    with (patch.object(worker, "WORKERS", workers), patch.object(worker, "STATE", state),
          patch.object(worker, "ROOT", tmp / "no-stop-here"),
          patch.object(worker, "spawn_detached", side_effect=spawn)):
        workers.mkdir(parents=True)
        (state / "tmp").mkdir()
        a = Namespace(title="Big job", brief="Do the big job.", claude_api=True, model="sonnet", effort=None)
        line = worker.continue_after_handoff(a, "r0", report)
        assert "Continuation started" in line and len(started) == 1, line
        assert not (notes / "r0.md").exists(), "the note outlived the start of its continuation"
        request = json.loads(next((state / "tmp").glob("worker-*.json")).read_text(encoding="utf-8"))
        assert request["title"] == "Big job (cont.)" and request["cont"] == 1 and request["claude_api"] is True
        assert request["model"] == "sonnet" and request["brief"].startswith("Do the big job.")
        assert "Left: step two" in request["brief"] and request["original_brief"] == "Do the big job."
        for p in (state / "tmp").glob("worker-*.json"):
            p.unlink()
        assert "Continuation started" in worker.continue_after_handoff(Namespace(**request), "r1", report)
        assert len(started) == 2
        request2 = json.loads(next((state / "tmp").glob("worker-*.json")).read_text(encoding="utf-8"))
        assert request2["cont"] == 2 and request2["title"] == "Big job (cont. 2)"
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
# memory; one heavy job at a time; Kevin rejected any percentage-based killer.

MEMGUARD_ALLOC = ("import sys\nchunks = []\ntry:\n    while len(chunks) < 40:\n"
                  "        chunks.append(bytearray(50 * 1024 * 1024))\nexcept MemoryError:\n    sys.exit(3)\n")


def check_memguard(tmp: Path) -> None:
    import ast
    import health
    import memguard as mg
    import worker
    from argparse import Namespace

    if sys.platform != "win32":
        return
    state = tmp / "memguard"
    (state / "tmp").mkdir(parents=True)
    log = state / "guard.log"
    cfg = dict(mg.DEFAULTS)
    MB = mg.MB

    # 1. Admission for given available-memory readings: light needs cap + 2048 MB free, heavy is lowered to fit
    #    (never below 2048), a running heavy job's headroom counts as used, and the refusal says how much is free.
    assert mg.plan_cap(False, 4096, cfg) == 2048
    assert mg.plan_cap(True, 9000, cfg) == 5120 and mg.plan_cap(True, 6000, cfg) == 3952
    assert mg.plan_cap(True, 4096, cfg) == 2048 and mg.plan_cap(True, 9000, cfg, cap_mb=3000) == 3000
    assert mg.plan_cap(False, 6000, cfg, cap_mb=1024, reserved_mb=2900) == 1024
    for heavy, avail, reserved in ((False, 4095, 0), (True, 4095, 0), (False, 6000, 2000)):
        try:
            mg.plan_cap(heavy, avail, cfg, reserved_mb=reserved)
            raise AssertionError(f"admitted heavy={heavy} at {avail} MB available, {reserved} MB reserved")
        except mg.Refused as e:
            assert f"only {avail} MB" in str(e), e
    assert mg.looks_heavy("Lamplit ep 2: render the video") and mg.looks_heavy("x", "Kokoro TTS for ep 3")
    assert not mg.looks_heavy("Check the rendered pages", "fix the listing")

    # 2. One heavy job at a time (an OS lock: a second holder is refused with the first one's title).
    lock_path = state / "heavy.lock"
    with patch.object(mg, "HEAVY_LOCK", lock_path), patch.object(mg, "LOG", log):
        first = mg.HeavyLock()
        first.acquire({"pid": os.getpid(), "born": mg.created_at(os.getpid()), "title": "render A", "cap_mb": 4000,
                       "used_mb": 1000})
        assert mg.HeavyLock.holder()["title"] == "render A" and mg.reserved_mb() == 3000
        try:
            mg.HeavyLock().acquire({"pid": os.getpid(), "title": "render B"})
            raise AssertionError("a second heavy job got the lock")
        except mg.Refused as e:
            assert "render A" in str(e), e
        try:
            mg.admit("worker render B", heavy=True, avail=20000)
            raise AssertionError("admit() let a second heavy job start")
        except mg.Refused:
            pass
        first.release()
        assert mg.HeavyLock.holder() is None and mg.reserved_mb() == 0
        job, lock = mg.admit("worker render B", heavy=True, avail=6000)
        try:
            assert job.cap_mb == 3952 and mg.HeavyLock.holder()["cap_mb"] == 3952
        finally:
            mg.finish(job, lock)
        assert mg.HeavyLock.holder() is None
        text = log.read_text(encoding="utf-8")
        assert "REFUSE worker render B (heavy)" in text and "ADMIT worker render B (heavy): cap 3952 MB" in text, text

    # 3. A real job: the limits are set at creation (cap, below-normal CPU, kill-on-close, no breakaway), a child
    #    started through WorkerRun.spawn is inside it with low memory priority, a child allocating past the cap
    #    is stopped by the cap while the system stays fine, and ending the run ends everything left in the job.
    with patch.object(mg, "LOG", log):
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
            with patch.object(worker, "ROOT", tmp / "no-stop-here"), patch.object(worker, "STATE", state):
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
            patch.object(mg, "available_mb", return_value=100000), patch("sys.stderr", err):
        rc = mg.main(["run", "--cap-mb", "300", "--title", "selftest hog", "--", sys.executable, "-c", MEMGUARD_ALLOC])
        assert rc == 3 and "memory cap hit" in err.getvalue(), (rc, err.getvalue())
        assert mg.main(["run", "--", sys.executable, "-c", "raise SystemExit(7)"]) == 7
    with patch.object(mg, "LOG", log), patch.object(mg, "ROOT", tmp / "no-stop-here"), \
            patch.object(mg, "available_mb", return_value=3000), patch("sys.stderr", err):
        assert mg.main(["run", "--", sys.executable, "-c", "0"]) == mg.REFUSED_EXIT and "REFUSED" in err.getvalue()

    # 5. Workers: --heavy or a render/TTS brief asks for a heavy job, a refusal never starts the agent and is
    #    reported, and the guard line lands in the result.
    with patch.object(mg, "admit", side_effect=mg.Refused("only 1000 MB of memory is available")) as admit:
        run = worker.WorkerRun("e" * 32, "Render ep 2")
        with patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "STATE", state):
            (state / "workers").mkdir(exist_ok=True)
            assert "1000 MB" in run.guard(Namespace(title="Render ep 2", cap_mb=None), "brief")
            assert admit.call_args.kwargs == {"heavy": True, "cap_mb": None}
            run.guard(Namespace(title="Fix a page", heavy=False, cap_mb=1024), "edit the html")
            assert admit.call_args.kwargs == {"heavy": False, "cap_mb": 1024}
        req = dict(title="Render ep 2", brief="render it", heavy=True, cap_mb=None, claude_api=False, zen=False,
                   free=False, gemini=False, model=None, effort=None)
        (state / "tmp" / f"worker-{'f' * 32}.json").write_text(json.dumps(req), encoding="utf-8")
        with (patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "STATE", state),
              patch.object(worker, "RESULTS", state / "results"), patch.object(worker, "ROOT", tmp / "no-stop-here"),
              patch.object(worker.nowindow, "install"), patch.object(worker, "perform") as perform):
            assert worker.run_detached("f" * 32) == 4
            perform.assert_not_called()
            row = json.loads((state / "results" / f"{'f' * 32}.json").read_text(encoding="utf-8"))
            assert "REFUSED (memory guard): only 1000 MB" in row["report"] and row["memory_cap_hit"] is False, row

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
    with (patch.object(worker, "WORKERS", state / "workers"), patch.object(worker, "STATE", state),
          patch.object(worker, "RESULTS", state / "results"), patch.object(worker, "ROOT", tmp / "no-stop-here"),
          patch.object(worker.nowindow, "install"), patch.object(worker, "perform", side_effect=perform),
          patch.object(mg, "LOG", log), patch.object(mg, "available_mb", return_value=100000)):
        assert worker.run_detached("9" * 32) == 1
    assert handles, "the fake agent did not start: " + (state / "results" / f"{'9' * 32}.json").read_text("utf-8")
    try:
        assert _winapi.WaitForSingleObject(handles[0], 5000) == _winapi.WAIT_OBJECT_0, \
            "the agent's background process outlived the worker"
    finally:
        _winapi.CloseHandle(handles[0])
    row = json.loads((state / "results" / f"{'9' * 32}.json").read_text(encoding="utf-8"))
    assert "[guard] 1 process(es) still running at the end were ended with the job (python.exe)" in row["report"], row

    # 6. Orphan sweep: a live process whose parent was in the job but which is not, is killed (and its children);
    #    a child of a PID that is alive again (reused by someone else) or born before the parent joined is not.
    import process_guard as pg
    P = pg.Process
    table = {200: P(200, 100, "ffmpeg.exe"), 300: P(300, 101, "notepad.exe"), 101: P(101, 4, "explorer.exe"),
             400: P(400, 100, "old.exe"), 500: P(500, 200, "python.exe")}
    born = {200: 50.0, 300: 60.0, 400: 5.0, 500: 70.0}
    killed = []
    with patch.object(pg, "snapshot", side_effect=lambda: {p: r for p, r in table.items() if p not in killed}), \
            patch.object(mg, "created_at", side_effect=born.get), \
            patch.object(mg, "kill_pid", side_effect=lambda pid: killed.append(pid) or True):
        got = mg.sweep_orphans({100: 40.0, 101: 40.0})
    assert sorted(p for p, _ in got) == [200, 500] and sorted(killed) == [200, 500], got

    # 7. health.py reports cap hits, orphans and survivors from guard.log, not routine admissions.
    lines = ["[2026-12-09T01:00:00Z] ADMIT worker x (light): cap 2048 MB, 6000 MB available",
             "[2026-12-09T01:00:01Z] CAP-HIT worker x: the job reached its 2048 MB memory cap",
             "[2026-12-09T01:00:02Z] ORPHAN worker x: killed 1 orphan process(es) outside the job: ffmpeg.exe",
             "[2026-12-09T01:00:03Z] STUCK worker x: 1 process(es) still in the job after termination: 9"]
    got = [(p, m.split(":")[0]) for p, _, m in health.guard_events(lines)]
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--require-clean", action="store_true", help="refuse to load uncommitted code")
    args = ap.parse_args()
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
    if args.require_clean:
        status = subprocess.run(["git", "status", "--porcelain", "--", "autarch", "start.ps1"], cwd=ROOT,
                                capture_output=True, text=True, creationflags=NO_WINDOW)
        if status.returncode != 0 or status.stdout.strip():
            problems.append("could not verify clean committed code:\n" + (status.stdout or status.stderr).strip())
    if not problems:
        scratch = HERE / "state" / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="selftest-", dir=scratch))
        try:
            check_runner_guard(tmp)
            check_effort(tmp)
            check_reminders(tmp)
            check_status(tmp)
            check_claude_api(tmp)
            check_claude_wrapper(tmp)
            check_handoffs(tmp)
            check_handoff_reminders(tmp)
            check_worker_stop(tmp)
            check_memguard(tmp)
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
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if problems:
        print("SELFTEST FAILED\n" + "\n".join(problems))
        return 1
    print("SELFTEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
