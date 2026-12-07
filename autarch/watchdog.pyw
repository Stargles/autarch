"""Autarch's watchdog: keeps the runner alive without anyone watching.

Restores what v1's "Autarch tray" --tick task did (legacy/docs/CONTRACTS.md section 13), after
the runner died unnoticed on 2026-12-06 when a Claude desktop app update closed it at
10:51 AM ET and nothing brought it back (Kevin: "this should never happen old autarch
specifically had measures for these kinds of things").

Run by the "Autarch watchdog" scheduled task at logon and every 2 minutes (pythonw: no console
window, ever). Each tick:
  - STOP present: do nothing (Kevin turned Autarch off).
  - A fresh heartbeat, a live runner, or an inconclusive process check: do nothing.
  - With no recent heartbeat, start a replacement only after ruling out all live runners.
  - Never kill a live runner, even if its heartbeat is old.
Every restart is logged to autarch/state/watchdog.log and reported in #executive-chat.

  pythonw autarch/watchdog.pyw          one tick (what the task runs)
  python autarch/watchdog.pyw --install register or refresh the scheduled task
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from process_guard import FRESH_HEARTBEAT, HANDOFF_WINDOW, heartbeat_age, read_state, scan, startup_gate

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE = HERE / "state"
LOCK = STATE / "run.lock"
RUNTIME = STATE / "runtime.json"
STOP = ROOT / "STOP"
LOG = STATE / "watchdog.log"
TASK = "Autarch watchdog"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB: the runner must outlive the task's job


def log(msg: str) -> None:
    STATE.mkdir(exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")


def python_exe() -> str:
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")
    return str(console if console.exists() else exe)


def start_runner() -> int:
    args = [python_exe(), "-u", str(HERE / "run.py")]
    with ((STATE / "runner.out.log").open("a", encoding="utf-8") as out,
          (STATE / "runner.err.log").open("a", encoding="utf-8") as err):
        for extra in (NEW_GROUP | BREAKAWAY, NEW_GROUP):
            try:
                return subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        creationflags=NO_WINDOW | extra).pid
            except OSError:
                continue  # this job may not allow breakaway
    raise RuntimeError("could not start the runner")


def tell(text: str) -> None:
    try:
        sys.path.insert(0, str(HERE))
        import discord
        discord.post("chat", text)
    except Exception as e:
        log(f"could not post to Discord: {e}")


def tick() -> None:
    if STOP.exists():
        return
    with startup_gate(HERE, timeout_ms=0) as allowed:
        if not allowed or STOP.exists():
            return
        held, rt = read_state(LOCK), read_state(RUNTIME)
        if held is None or rt is None:
            log("runner state unreadable; leaving it alone")
            return
        pid, runtime_pid = held.get("pid"), rt.get("pid")
        age = heartbeat_age(rt)
        if rt and age is None:
            log("runner heartbeat unreadable; leaving it alone")
            return
        limit = HANDOFF_WINDOW if rt.get("mode") == "restarting" else FRESH_HEARTBEAT
        if age is not None and age < limit:
            return
        runners, unknown = scan(HERE, "runner", watch=(pid, runtime_pid))
        if unknown:
            log(f"runner identity unreadable for PID(s) {', '.join(map(str, sorted(unknown)))}; leaving it alone")
        if runners or unknown or STOP.exists():
            return
        STATE.mkdir(exist_ok=True)
        why = "had stopped" + (f" (last heartbeat {age / 60:.0f} minutes ago)" if age is not None else "")
        log(f"runner not running (lock pid {pid}); starting it")
        # Do not unlink the lock. Only the runner can replace it after its own startup check.
        new = start_runner()
        log(f"started runner pid {new}")
    tell(f"⚠️ Autarch's runner {why}, so the watchdog restarted it. It resumes from where it left off.")


def install() -> None:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    script = f"""
$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '"{HERE / 'watchdog.pyw'}"' -WorkingDirectory '{ROOT}'
$t1 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 2)
$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$s = New-ScheduledTaskSettingsSet -Hidden -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger @($t1, $t2) -Principal $p -Settings $s -Description 'Keeps the Autarch runner alive (autarch/watchdog.pyw). Restarts it only when no runner is alive; does nothing while STOP exists.' -Force | Out-Null
(Get-ScheduledTask -TaskName '{TASK}').State
"""
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    print((r.stdout + r.stderr).strip())


if __name__ == "__main__":
    import nowindow
    nowindow.install()   # pythonw has no console: every child it starts must get a hidden one
    if "--install" in sys.argv:
        install()
    else:
        try:
            tick()
        except Exception as e:
            log(f"tick failed: {e!r}")
