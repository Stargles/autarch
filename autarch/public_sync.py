"""Mirror Autarch's system code to a scrubbed public repository, automatically.

The private repo holds everything (businesses, journals, accounts). The public mirror holds only an explicit
allow-list of system paths. This script builds the mirror content, scrubs it, scans it, tests it, and only then
commits (and, with --push, pushes).

  python autarch/public_sync.py --dry-run     show what would change; touches nothing
  python autarch/public_sync.py               sync the working tree into the mirror and commit
  python autarch/public_sync.py --push        ... and push it
  python autarch/public_sync.py --from-head   use committed content (HEAD) instead of the working tree
  python autarch/public_sync.py --hook        what .git/hooks/post-commit calls: start a background
                                              `--push --from-head` run if the commit touched synced paths
  python autarch/public_sync.py --force       ignore the "one sync per 2 minutes" rule (manual runs only)

Safety rules (a runaway sync once opened ~575 Windows Terminal tabs and froze the screen):
  * The background run is started with CREATE_NO_WINDOW (a hidden console its children inherit), never with
    DETACHED_PROCESS, and every subprocess call here passes creationflags=CREATE_NO_WINDOW (see run_proc).
  * Only one sync runs at a time; a second one exits at once and logs "SYNC SKIPPED".
  * At most one sync per 2 minutes; a later commit is picked up by the next run.
  * A sync that would start more than MAX_PROCS (150) child processes aborts.

Allow-list: ALLOW_DIRS / ALLOW_FILES below. Everything under public/ is mirrored to the mirror's root (README,
.gitignore, examples ...). Scrub rules live in secrets/public-scrub.json (git-ignored: it lists the identity
strings, so it is never published). Config: autarch/config.json "public_mirror": path, remote, branch,
author_name, author_email (the GitHub noreply address, filled in once from `gh api user`).

Any hit from the scan, any compile error or a failing self-test of the mirror aborts the sync before anything is
committed: exit code 1 (scan), 2 (tests), 3 (git or push), 4 (setup). Hits are reported as file:line and the kind
of match, never the matched text. Progress goes to autarch/state/public_sync.log; the last "SYNC RESULT:" line
there is what health.py reports.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATE = HERE / "state"
LOG = STATE / "public_sync.log"
LOCK = STATE / "public_sync.lock"
LAST = STATE / "public_sync.last"              # epoch seconds when the last sync started (coalescing)
SCRUB_FILE = ROOT / "secrets" / "public-scrub.json"
LOG_LIMIT = 512 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
MIN_INTERVAL = 120                              # seconds between two syncs
MAX_PROCS = int(os.environ.get("AUTARCH_SYNC_MAX_PROCS") or 150)   # child processes one sync may start

# What may leave the private repo. Directories are walked; "public/" is mapped to the mirror's root.
ALLOW_DIRS = ("autarch", "public")
ALLOW_FILES = (
    "CHARTER.md", "start.ps1", "stop.ps1",
    "docs/LESSONS.md", "docs/WRITING.md", "docs/HOUSEKEEPING.md",
    "ops/browser/autarch_browser.py", "ops/browser/check_attach.py",
)
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".git"}
SKIP_SUFFIXES = (".pyc", ".pyo")
SKIP_PATHS = ("autarch/config.json",)           # the real config (the example is mirrored)
SKIP_PREFIXES = ("autarch/state/",)             # runtime state
GIT_PATHSPEC = [*ALLOW_DIRS, *ALLOW_FILES, ":(exclude)autarch/config.json", ":(exclude)autarch/state"]

# Generic secret patterns (case-sensitive). Written with a bracketed letter ("gh[p]_") so that this file does
# not contain the very strings it looks for and does not trip its own scan.
SECRET_PATTERNS = [
    ("GitHub token", re.compile(r"gh[p]_|gh[o]_|gh[usr]_[A-Za-z0-9]{8}|github_pa[t]_")),
    ("Anthropic key", re.compile(r"sk-an[t]")),
    ("Google API key", re.compile(r"AIz[a][0-9A-Za-z_\-]{8,}")),
    ("Slack token", re.compile(r"xo[x]")),
    ("private key block", re.compile(r"-----BEGI[N]")),
    ("webhook URL", re.compile(r"(?i)discord(?:app)?\.com/api/webhook[s]|hooks\.slack\.com/service[s]|webhook\.office\.com")),
    ("personal email address", re.compile(r"(?i)@(?:gmail\.com|proton\.me|protonmail\.com|pm\.me|outlook\.com|hotmail\.com|yahoo\.com|icloud\.com)")),
    ("long number (id?)", re.compile(r"(?<![\w.])\d{17,20}(?![\w])")),
    ("Windows user path", re.compile(r"(?i)[a-z]:\\+Users\\")),
]
DIGITS_LABEL = "long number (id?)"

EXIT_SCAN, EXIT_TESTS, EXIT_GIT, EXIT_SETUP = 1, 2, 3, 4
_procs = 0                                      # child processes started by this run


class SyncError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- logging

def log(message: str, *, quiet: bool = False) -> None:
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {message}"
    if not quiet:
        print(line, flush=True)
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > LOG_LIMIT:
            LOG.write_bytes(LOG.read_bytes()[-LOG_LIMIT // 3:])
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- child processes

def run_proc(args: list, **kwargs) -> subprocess.CompletedProcess:
    """The only way this file starts a child process: hidden console, counted, capped."""
    global _procs
    _procs += 1
    if _procs > MAX_PROCS:
        raise SyncError(EXIT_SETUP, f"aborted: more than {MAX_PROCS} child processes in one sync")
    return subprocess.run(args, creationflags=NO_WINDOW, **kwargs)


def has_console() -> bool:
    """True when this process owns a console (a hidden one counts). DETACHED_PROCESS leaves none."""
    if os.name != "nt":
        return True
    import ctypes
    ids = (ctypes.c_uint * 4)()
    return ctypes.windll.kernel32.GetConsoleProcessList(ids, 4) > 0


# ---------------------------------------------------------------- config and scrub rules

def load_config() -> dict:
    path = HERE / "config.json"
    if not path.exists():
        path = HERE / "config.example.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8")).get("public_mirror", {})
    except (OSError, ValueError) as e:
        raise SyncError(EXIT_SETUP, f"cannot read {path.name}: {type(e).__name__}")
    return {
        "path": cfg.get("path") or str(ROOT.parent / "autarch-public"),
        "remote": cfg.get("remote") or "",
        "branch": cfg.get("branch") or "main",
        "author_name": cfg.get("author_name") or "Kevin",
        "author_email": cfg.get("author_email") or "",
    }


def gh_exe() -> str:
    return shutil.which("gh") or r"C:\Program Files\GitHub CLI\gh.exe"


def author_email(cfg: dict) -> str:
    """The GitHub noreply address from config, fetched once from `gh api user` and saved there."""
    if cfg["author_email"]:
        return cfg["author_email"]
    r = run_proc([gh_exe(), "api", "user", "--jq", '"\\(.id)+\\(.login)@users.noreply.github.com"'],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    email = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"\d+\+[\w-]+@users\.noreply\.github\.com", email):
        raise SyncError(EXIT_SETUP, "cannot get the GitHub noreply address (gh api user failed; is gh signed in?)")
    path = HERE / "config.json"
    try:
        text = path.read_text(encoding="utf-8")
        new = re.sub(r'("author_email"\s*:\s*)""', lambda m: m.group(1) + json.dumps(email), text, count=1)
        if new != text:
            path.write_bytes(new.encode("utf-8") if "\r\n" not in text else new.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
            log("stored author_email in config.json public_mirror")
    except OSError:
        log("could not store author_email in config.json (using it for this run only)")
    return email


def load_scrub() -> dict:
    try:
        data = json.loads(SCRUB_FILE.read_text(encoding="utf-8"))
        rules = data["replacements"]
        for r in rules:
            assert isinstance(r["find"], str) and r["find"] and isinstance(r["replace"], str)
        deny = [d for d in data["deny"] if isinstance(d, str) and d]
    except (OSError, ValueError, KeyError, AssertionError, TypeError):
        raise SyncError(EXIT_SETUP, "secrets/public-scrub.json is missing or invalid; refusing to mirror without scrub rules")
    # every replaced string must be gone from the result too (unless its replacement contains it)
    deny += [r["find"] for r in rules if r["find"] not in r["replace"]]
    return {"rules": rules, "deny": deny, "allow_digits": data.get("allow_digits", [])}


def apply_rules(rel: str, text: str, rules: list, hits: dict | None = None) -> str:
    for i, r in enumerate(rules):
        files = r.get("files")
        if files and rel not in files:
            continue
        if r["find"] in text:
            if hits is not None:
                hits[i] = hits.get(i, 0) + text.count(r["find"])
            text = text.replace(r["find"], r["replace"])
    return text


# ---------------------------------------------------------------- scanning

def scan_files(files: dict, deny: list, allow_digits: list | None = None) -> list:
    """files: {relative path: bytes}. Returns [(path, line, label)]; never the matched text."""
    allow_digits = allow_digits or []
    deny_low = [(i, d.lower()) for i, d in enumerate(deny)]
    found = []
    for rel, data in sorted(files.items()):
        low_rel = rel.lower().replace("\\", "/")
        for i, d in deny_low:
            if d.replace("\\", "/") in low_rel:
                found.append((rel, 0, f"deny string #{i} in the file name"))
        text = data.decode("utf-8", errors="replace")
        low = text.lower()
        for i, d in deny_low:
            start = 0
            while (at := low.find(d, start)) != -1:
                found.append((rel, low.count("\n", 0, at) + 1, f"deny string #{i}"))
                start = at + len(d)
        for n, line in enumerate(text.splitlines(), 1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    if label == DIGITS_LABEL and any(a.get("file") == rel and a.get("contains", "\0") in line for a in allow_digits):
                        continue
                    found.append((rel, n, label))
    return sorted(set(found))


def read_tree(root: Path) -> dict:
    out = {}
    for p in root.rglob("*"):
        if p.is_file() and ".git" not in p.relative_to(root).parts:
            out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


def scan_tree(root: Path, deny: list | None = None, allow_digits: list | None = None) -> list:
    return scan_files(read_tree(Path(root)), deny or [], allow_digits)


def report(hits: list) -> None:
    for rel, line, label in hits:
        log(f"SCAN HIT {rel}:{line}: {label}")


# ---------------------------------------------------------------- sources

def clean_env(extra: dict | None = None) -> dict:
    """os.environ without the GIT_* variables a git hook sets (GIT_INDEX_FILE, GIT_DIR, GIT_WORK_TREE ...).
    `git commit -o <paths>` points GIT_INDEX_FILE at a temporary index that is gone once the commit ends; a
    detached child that inherits it fails ("git cat-file failed", exit 3). The child must find its repo from cwd."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(extra or {})
    return env


def git(*args, cwd: Path = ROOT, check: bool = True, input: bytes | None = None, env: dict | None = None,
        detail: str = "") -> subprocess.CompletedProcess:
    r = run_proc(["git", *args], cwd=cwd, capture_output=True, input=input, env=clean_env(env), timeout=300)
    if check and r.returncode != 0:
        why = r.stderr.decode("utf-8", "replace").strip()[:300]
        raise SyncError(EXIT_GIT, f"git {args[0]} failed (exit {r.returncode}{', ' + detail if detail else ''}, "
                                  f"stdout {len(r.stdout)} bytes): {why}")
    return r


def is_synced(path: str) -> bool:
    path = path.replace("\\", "/")
    if path in SKIP_PATHS or any(path.startswith(p) for p in SKIP_PREFIXES):
        return False
    parts = path.split("/")
    if SKIP_PARTS & set(parts) or path.endswith(SKIP_SUFFIXES):
        return False
    return path in ALLOW_FILES or parts[0] in ALLOW_DIRS and len(parts) > 1


def mirror_name(path: str) -> str:
    return path[len("public/"):] if path.startswith("public/") else path


def source_files(from_head: bool) -> dict:
    """{private path: raw bytes} of every allow-listed file, from the working tree or from HEAD."""
    if from_head:
        names = git("ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *ALLOW_DIRS, *ALLOW_FILES).stdout
    else:
        names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *ALLOW_DIRS, *ALLOW_FILES).stdout
    out = {}
    for raw in names.split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8")
        if not is_synced(path):
            continue
        if from_head:
            out[path] = git("cat-file", "blob", f"HEAD:{path}", detail=f"path {path}").stdout
        elif (ROOT / path).is_file():
            out[path] = (ROOT / path).read_bytes()
    return out


def build_desired(from_head: bool, scrub: dict) -> dict:
    """{mirror path: scrubbed bytes}. Text is normalised to LF; rules run in order."""
    desired, hits = {}, {}
    for path, data in sorted(source_files(from_head).items()):
        name = mirror_name(path)
        if name in desired:
            raise SyncError(EXIT_SETUP, f"{name} comes from two places (public/ and the same path outside it)")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            desired[name] = data
            continue
        text = apply_rules(name, text.replace("\r\n", "\n"), scrub["rules"], hits)
        desired[name] = text.encode("utf-8")
    unused = [i + 1 for i, r in enumerate(scrub["rules"]) if i not in hits and not r.get("optional")]
    if unused:
        log(f"note: scrub rule(s) {unused} matched nothing (stale, or the text they fix is gone)")
    return desired


def commit_subject(scrub: dict, from_head: bool) -> str:
    r = git("log", "-1", "--format=%h%x00%s", "HEAD", "--", *GIT_PATHSPEC, check=False)
    short, _, subject = r.stdout.decode("utf-8", "replace").strip().partition("\0")
    dirty = False
    if not from_head:
        dirty = bool(git("status", "--porcelain", "--", *GIT_PATHSPEC, check=False).stdout.strip())
    subject = apply_rules("", subject, scrub["rules"]).strip()
    if not short:
        short, subject = "none", "initial sync"
    if scan_files({"subject": subject.encode("utf-8")}, scrub["deny"]) or not subject:
        subject = "subject withheld"
    if len(subject) > 100:
        subject = subject[:100].rsplit(" ", 1)[0].rstrip(" ,;:(") + " ..."
    return f"Sync from Autarch {short}{'+wip' if dirty else ''}: {subject}"


# ---------------------------------------------------------------- the mirror

def diff_mirror(mirror: Path, desired: dict) -> tuple[list, list, list]:
    existing = read_tree(mirror) if mirror.exists() else {}
    added = sorted(set(desired) - set(existing))
    removed = sorted(set(existing) - set(desired))
    changed = sorted(n for n in desired if n in existing and existing[n] != desired[n])
    return added, changed, removed


def remove_file(p: Path) -> None:
    try:
        p.unlink()
    except PermissionError:
        os.chmod(p, 0o700)
        p.unlink()


def write_tree(root: Path, desired: dict, delete_extra: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name, data in desired.items():
        p = root / name
        if not p.exists() or p.read_bytes() != data:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
    if delete_extra:
        for name in set(read_tree(root)) - set(desired):
            remove_file(root / name)
        for d in sorted((d for d in root.rglob("*") if d.is_dir() and ".git" not in d.relative_to(root).parts),
                        key=lambda d: len(d.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()


def run_tests(stage: Path, desired: dict) -> None:
    shutil.rmtree(stage, ignore_errors=True)
    write_tree(stage, desired, delete_extra=False)
    sources = sorted(n for n in desired if n.endswith((".py", ".pyw")))
    r = run_proc([sys.executable, "-m", "py_compile", *sources], cwd=stage, capture_output=True, text=True, env=clean_env(),
                       encoding="utf-8", errors="replace", timeout=300)
    if r.returncode != 0:
        raise SyncError(EXIT_TESTS, "py_compile failed: " + (r.stderr.strip().splitlines() or ["?"])[-1][:200])
    log(f"py_compile ok ({len(sources)} files)")
    r = run_proc([sys.executable, "autarch/selftest.py"], cwd=stage, capture_output=True, text=True,
               env=clean_env({"AUTARCH_SELFTEST_SKIP_CONSOLE_PROBE": "1"}),
                       encoding="utf-8", errors="replace", timeout=900)
    if "SELFTEST PASSED" not in r.stdout or r.returncode != 0:
        tail = " | ".join((r.stdout + r.stderr).strip().splitlines()[-4:])
        raise SyncError(EXIT_TESTS, "the mirror's self-test failed: " + tail[:400])
    log("mirror self-test passed")


def ensure_repo(mirror: Path, cfg: dict) -> None:
    mirror.mkdir(parents=True, exist_ok=True)
    if not (mirror / ".git").exists():
        git("init", "-b", cfg["branch"], cwd=mirror)
        log(f"initialised a git repo in the mirror ({cfg['branch']})")
    if cfg["remote"]:
        remotes = git("remote", cwd=mirror).stdout.decode().split()
        if "origin" not in remotes:
            git("remote", "add", "origin", cfg["remote"], cwd=mirror)
        elif git("remote", "get-url", "origin", cwd=mirror).stdout.decode().strip() != cfg["remote"]:
            git("remote", "set-url", "origin", cfg["remote"], cwd=mirror)


def commit(mirror: Path, cfg: dict, message: str) -> str | None:
    git("add", "-A", cwd=mirror)
    if not git("status", "--porcelain", cwd=mirror).stdout.strip():
        return None
    who, mail = cfg["author_name"], author_email(cfg)
    env = dict(GIT_AUTHOR_NAME=who, GIT_AUTHOR_EMAIL=mail, GIT_COMMITTER_NAME=who, GIT_COMMITTER_EMAIL=mail)
    git("-c", "commit.gpgsign=false", "commit", "--no-verify", "-q", "-m", message, cwd=mirror, env=env)
    return git("rev-parse", "--short", "HEAD", cwd=mirror).stdout.decode().strip()


def push(mirror: Path, cfg: dict) -> None:
    if not cfg["remote"]:
        raise SyncError(EXIT_GIT, "no public_mirror.remote in config; cannot push")
    env = clean_env({"GIT_TERMINAL_PROMPT": "0"})
    helper = '!"' + gh_exe().replace("\\", "/") + '" auth git-credential'   # quoted: the path has spaces
    r = run_proc(["git", "-c", "credential.helper=", "-c", f"credential.helper={helper}",
                        "push", "-q", "origin", f"HEAD:refs/heads/{cfg['branch']}"],
                       cwd=mirror, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300)
    if r.returncode != 0:
        raise SyncError(EXIT_GIT, "git push failed: " + " ".join(r.stderr.split())[:300])


# ---------------------------------------------------------------- lock

class Busy(Exception):
    """Another sync holds the lock."""


class Lock:
    """One sync at a time. A second run does not wait: it raises Busy and the caller exits at once."""

    def __enter__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {int(time.time())}".encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - LOCK.stat().st_mtime > 1800:
                        LOCK.unlink()      # stale: a crashed run
                        continue
                except OSError:
                    continue
                raise Busy()
        raise Busy()

    def __exit__(self, *exc):
        try:
            LOCK.unlink()
        except OSError:
            pass


def coalesced(now: float | None = None) -> float | None:
    """Seconds left of the quiet period after the last sync started, or None when a sync may run."""
    try:
        age = (time.time() if now is None else now) - float(LAST.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return MIN_INTERVAL - age if 0 <= age < MIN_INTERVAL else None

# ---------------------------------------------------------------- main

def sync(args) -> int:
    cfg = load_config()
    mirror = Path(cfg["path"])
    scrub = load_scrub()
    desired = build_desired(args.from_head, scrub)
    log(f"{len(desired)} files from {'HEAD' if args.from_head else 'the working tree'}, {len(scrub['rules'])} scrub rules, "
        f"{len(scrub['deny'])} scanned strings")
    hits = scan_files(desired, scrub["deny"], scrub["allow_digits"])
    if hits:
        report(hits)
        raise SyncError(EXIT_SCAN, f"scan found {len(hits)} hit(s); nothing was committed")
    added, changed, removed = diff_mirror(mirror, desired)
    for label, names in (("add", added), ("change", changed), ("delete", removed)):
        for n in names:
            log(f"{'would ' if args.dry_run else ''}{label}: {n}")
    if args.dry_run:
        log("dry run: no changes" if not (added or changed or removed) else
            f"dry run: {len(added)} to add, {len(changed)} to change, {len(removed)} to delete")
        return 0
    stage = STATE / "tmp" / "public-sync-stage"
    sha = None
    try:
        if added or changed or removed:
            run_tests(stage, desired)
            ensure_repo(mirror, cfg)
            message = commit_subject(scrub, args.from_head)
            write_tree(mirror, desired, delete_extra=True)
            tree_hits = scan_files(read_tree(mirror), scrub["deny"], scrub["allow_digits"])
            if tree_hits:
                report(tree_hits)
                if (mirror / ".git" / "HEAD").exists() and git("rev-parse", "--verify", "-q", "HEAD", cwd=mirror, check=False).returncode == 0:
                    git("reset", "--hard", "-q", "HEAD", cwd=mirror)
                    git("clean", "-fdq", cwd=mirror)
                raise SyncError(EXIT_SCAN, f"scan of the mirror tree found {len(tree_hits)} hit(s); nothing was committed")
            sha = commit(mirror, cfg, message)
            log(f"committed {sha}: {message}" if sha else "nothing to commit")
        else:
            ensure_repo(mirror, cfg)
            log("no changes")
        if args.push:
            push(mirror, cfg)
            log("pushed" if sha else "push checked (up to date or pushed earlier commits)")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return 0


def hook() -> int:
    """post-commit: start a background sync when the commit touched synced paths. Returns at once."""
    r = git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", "HEAD", check=False)
    touched = [p.decode("utf-8", "replace") for p in r.stdout.split(b"\0") if p]
    if not any(is_synced(p) for p in touched):
        return 0
    short = git("rev-parse", "--short", "HEAD", check=False).stdout.decode().strip()
    log(f"hook: commit {short} touched synced paths; starting a background sync", quiet=True)
    launch_sync()
    return 0


def launch_sync() -> None:
    """Start `--push --from-head` in the background with a hidden console of its own (CREATE_NO_WINDOW).

    Never DETACHED_PROCESS: a process with no console gives every console program it runs a new console, and on
    Windows 11 each of those opens as a Windows Terminal tab. selftest.py guards this."""
    STATE.mkdir(parents=True, exist_ok=True)
    # The child writes public_sync.log itself; only a crash before logging reaches stderr.
    with open(STATE / "public_sync.err.log", "wb") as err:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--push", "--from-head", "--hook-child"], cwd=ROOT,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                         creationflags=NO_WINDOW | NEW_GROUP, close_fds=True, env=clean_env())

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--push", action="store_true", help="push the mirror to its remote after committing")
    ap.add_argument("--dry-run", action="store_true", help="show what would change; commit and write nothing")
    ap.add_argument("--from-head", action="store_true", help="mirror committed content (HEAD), not the working tree")
    ap.add_argument("--hook", action="store_true", help="post-commit entry point (see above)")
    ap.add_argument("--hook-child", action="store_true", help=argparse.SUPPRESS)   # set by launch_sync()
    ap.add_argument("--force", action="store_true", help="ignore the one-sync-per-2-minutes rule")
    args = ap.parse_args(argv)
    if args.hook:
        try:
            return hook()
        except Exception as e:   # a hook must never break a commit
            log(f"hook error: {type(e).__name__}", quiet=True)
            return 0
    if args.hook_child and not has_console():
        # Started without a console (DETACHED_PROCESS): refuse before running a single child process.
        log("SYNC RESULT: FAILED: the background sync has no console, so it would open a window for every command "
            f"it runs; not running [exit {EXIT_SETUP}]")
        return EXIT_SETUP
    try:
        with Lock():
            wait = None if args.dry_run or args.force else coalesced()
            if wait is not None:
                log(f"SYNC SKIPPED: the last sync started less than {MIN_INTERVAL // 60} minutes ago "
                    f"({wait:.0f}s left); a later commit is picked up by the next run")
                return 0
            if not args.dry_run:
                try:
                    LAST.write_text(str(int(time.time())), encoding="utf-8")
                except OSError:
                    pass
                log(f"SYNC START{' (push)' if args.push else ''}")
            try:
                code = sync(args)
            except SyncError as e:
                log(f"ERROR: {e}")
                if not args.dry_run:
                    log(f"SYNC RESULT: FAILED: {e} [exit {e.code}]")
                return e.code
            except Exception as e:
                for line in traceback.format_exc().splitlines()[-6:]:
                    log("  " + line)
                if not args.dry_run:
                    log(f"SYNC RESULT: FAILED: unexpected {type(e).__name__} [exit 5]")
                return 5
            if not args.dry_run:
                log("SYNC RESULT: ok")
            return code
    except Busy:
        log("SYNC SKIPPED: another sync is running")
        return 0
    except SyncError as e:
        log(f"ERROR: {e}")
        return e.code


if __name__ == "__main__":
    import nowindow
    nowindow.install()   # backstop: any Popen in this process gets CREATE_NO_WINDOW
    sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())