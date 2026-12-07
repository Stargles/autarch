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
import traceback
from contextlib import nullcontext, redirect_stdout
from datetime import date, datetime, timedelta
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
        out({"type": "system", "subtype": "init", "session_id": sid})
        out({"type": "assistant", "parent_tool_use_id": None, "message": {"model": "claude-opus-5-5",
             "content": [{"type": "thinking", "thinking": "checking"}, {"type": "text", "text": "Did the work."}],
             "usage": {"input_tokens": 10}}})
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
        else:
            checks = {
                "long sleep woke fresh": "waking from a long sleep" in log and R.rt["generation"] == 2,
                "fresh turn completed": R.rt["turn"] == 1 and R.mode == "sleeping",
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
            else:
                assert launches[3:] == [("high", None)], launches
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
            assert argv[argv.index("--max-budget-usd") + 1] == "8"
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
        with patch.dict(cfg, stop_at_usd=25):
            cap, held = meter.reserve(cfg, "in-flight", model)
            assert cap == 8 and held == Decimal("13.280")
            try:
                meter.reserve(cfg, "overlapping", model)
            except meter.Refused:
                pass
            else:
                raise AssertionError("the same available credit was reserved twice")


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
    if args.require_clean:
        status = subprocess.run(["git", "status", "--porcelain", "--", "autarch", "start.ps1"], cwd=ROOT,
                                capture_output=True, text=True)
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
            check_worker_stop(tmp)
            check_public_sync(tmp)
            check_principal_api(tmp)
            shutil.copytree(HERE, tmp / "autarch", ignore=shutil.ignore_patterns("state", "__pycache__"))
            (tmp / "fake_claude.py").write_text(FAKE_CLAUDE, encoding="utf-8")
            (tmp / "driver.py").write_text(DRIVER, encoding="utf-8")
            r = subprocess.run([sys.executable, "-B", "-X", "utf8", str(tmp / "driver.py"), str(tmp), str(tmp / "fake_claude.py")],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=200, env=dict(os.environ, PYTHONUNBUFFERED="1"))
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
