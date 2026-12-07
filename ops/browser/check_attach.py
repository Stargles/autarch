"""Check: page() keeps the tab count bounded and attaching stays fast. Starts/stops Autarch's Edge.
Run: python ops/browser/check_attach.py   (uses about:blank pages only, touches no website)"""
import subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import autarch_browser as ab

ab.start(["about:blank"])
try:
    code = ("import sys;sys.path.insert(0,r'%s');import autarch_browser as ab\n"
            "with ab.page() as p: p.context.new_page().goto('about:blank')" % Path(__file__).parent)
    worst = 0.0
    for i in range(25):
        t = time.time()
        subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
        worst = max(worst, time.time() - t)
    n = len(ab.tabs())
    print(f"25 attaches, slowest {worst:.1f}s, {n} pages open")
    sys.exit(0 if n <= ab.MAX_TABS + 1 and worst < 15 else "FAIL: tabs not bounded or attach slow")
finally:
    ab.stop()
