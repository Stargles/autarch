"""Autarch on/off window (replaces the v1 tray app the desktop shortcut used to open).

Shows whether Autarch is running, what it is doing, and Turn on / Turn off buttons.
Turn off writes STOP: the principal checkpoints and stops, and the runner keeps reading
Discord so /start still works from a phone. Turn on removes STOP (a running runner picks it
up) and starts the runner if it isn't running.
"""
from __future__ import annotations

import json
import subprocess
import tkinter as tk
from pathlib import Path

from clock import localize_log
import nowindow

nowindow.install()   # this window has no console: every child it starts must get a hidden one

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch" / "state"
STOP = ROOT / "STOP"


def runner_alive() -> bool:
    try:
        pid = json.loads((STATE / "run.lock").read_text(encoding="utf-8"))["pid"]
    except (OSError, ValueError, KeyError):
        return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                         creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return str(pid) in out


def status() -> str:
    alive = runner_alive()
    try:
        rt = json.loads((STATE / "runtime.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rt = {}
    mode = rt.get("mode", "unknown") if alive else "off"
    if STOP.exists() and alive and mode != "stopped":
        mode = "stopping (finishing its current step)"
    lines = [f"Autarch: {mode}"]
    if alive and rt.get("wake_at") and mode == "sleeping":
        lines.append(localize_log(f"Sleeping until {rt['wake_at']}"))
    if alive and mode == "stopped":
        lines.append("Stopped. Discord /start or Turn on brings it back.")
    try:
        u = json.loads((STATE / "usage.json").read_text(encoding="utf-8"))
        if u.get("codex"):
            lines.append(f"Codex: {u['codex'].get('used_percent')}% of the week used")
        if u.get("claude"):
            lines.append(f"Claude: {u['claude'].get('five_hour')}% (5h), {u['claude'].get('seven_day')}% (week)")
    except (OSError, ValueError):
        pass
    try:
        tail = (STATE / "run.log").read_text(encoding="utf-8").splitlines()[-4:]
        lines.append("")
        lines += [localize_log(t)[:110] for t in tail]
    except OSError:
        pass
    return "\n".join(lines)


def turn_on() -> None:
    STOP.unlink(missing_ok=True)
    if not runner_alive():
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "start.ps1")],
                         cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    refresh()


def turn_off() -> None:
    if not STOP.exists():
        STOP.write_text("turned off from the Autarch window\n", encoding="utf-8")
    refresh()


def refresh() -> None:
    label.config(text=status())
    win.after(5000, refresh)


win = tk.Tk()
win.title("Autarch")
win.geometry("620x260")
label = tk.Label(win, justify="left", anchor="nw", font=("Segoe UI", 10))
label.pack(fill="both", expand=True, padx=12, pady=10)
row = tk.Frame(win)
row.pack(pady=8)
tk.Button(row, text="Turn on", width=14, command=turn_on).pack(side="left", padx=8)
tk.Button(row, text="Turn off", width=14, command=turn_off).pack(side="left", padx=8)
refresh()
win.mainloop()
