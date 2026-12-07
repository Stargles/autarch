"""Keep every child process Autarch starts from opening a console window (Windows).

Why this exists: a process started with DETACHED_PROCESS has no console, so each console program it runs
(git, python, powershell) is given a brand-new console, and on Windows 11 every new console opens as a Windows
Terminal tab. One detached sync ran ~40 git commands, and a few runs left ~575 tabs and froze the screen.

Every Autarch subprocess call already passes creationflags=CREATE_NO_WINDOW (selftest.py checks this statically).
install() is the backstop for processes that run without a console: it makes subprocess.Popen in the current
process add CREATE_NO_WINDOW to any call that does not ask for DETACHED_PROCESS or CREATE_NEW_CONSOLE itself.
Call it once, from a script's entry point (never at import time).
"""
from __future__ import annotations

import functools
import subprocess
import sys

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED, _NEW_CONSOLE = 0x00000008, 0x00000010   # a call that asks for either of these is left alone
_POSITIONAL_CREATIONFLAGS = 13                      # index of creationflags in Popen's positional parameters
_installed = False


def install() -> bool:
    global _installed
    if _installed or sys.platform != "win32" or not NO_WINDOW:
        return False
    original = subprocess.Popen.__init__

    @functools.wraps(original)
    def init(self, *args, **kwargs):
        if len(args) <= _POSITIONAL_CREATIONFLAGS:
            flags = kwargs.get("creationflags", 0)
            if not flags & (_DETACHED | _NEW_CONSOLE):
                kwargs["creationflags"] = flags | NO_WINDOW
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = init
    _installed = True
    return True
