"""Move verified study assets to Autarch's rclone archive and restore them on demand."""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from kb import Note
from state_io import atomic_write

ROOT = Path(__file__).resolve().parent.parent
REMOTE = "archive:Autarch-archive"
TEXT = {".md", ".txt", ".json", ".vtt"}
VIDEO = {".mp4", ".webm", ".mkv"}
DAY = 86400
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MANIFEST_HEADER = """# Autarch archive manifest

Verified uploads to the archive. Bytes and files count only the uploaded material.
Use the remote path with `python autarch/archive.py pull` to restore it.

| Date | Local path | Remote path | Bytes | Files | Kept locally |
| --- | --- | --- | ---: | ---: | --- |
"""


class ArchiveError(Exception):
    pass


def subpath(value):
    if not value or any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
        or (hasattr(os.path, "isreserved") and os.path.isreserved(part))
        for part in value.split("/")
    ):
        raise ArchiveError("Use a relative archive path with ordinary file and folder names.")
    return value


def remote_path(value, *, root_ok=False):
    if value in ("", REMOTE) and root_ok:
        return REMOTE
    if value.startswith(REMOTE + "/"):
        value = value[len(REMOTE) + 1:]
    return REMOTE + "/" + subpath(value.rstrip("/"))


def link_like(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def refs_path(rel):
    return len(rel.parts) >= 3 and rel.parts[0] == "ventures" and rel.parts[2] == "refs"


class Archive:
    def __init__(self, root=ROOT):
        self.root = Path(root).resolve()
        self.manifest = self.root / "kb/archive/MANIFEST.md"
        self.scratch = self.root / "autarch/state/tmp"

    def checkpoint(self):
        names = ("ALL", os.environ.get("AUTARCH_WRAPUP_ID", "ALL"))
        if any((self.root / "autarch/state/wrapup" / name).exists() for name in names):
            raise ArchiveError("Wrapup requested. No further archive changes made.")

    def local(self, path, *, allow_legacy=False):
        path = Path(os.path.abspath(self.root / path))
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            raise ArchiveError("Choose a path inside the Autarch repo.") from None
        parts = tuple(p.casefold() for p in rel.parts)
        if (not parts or set(parts) & {"secrets", ".git", "stop", "charter.md"}
                or ("legacy" in parts and not allow_legacy)
                or (parts[:2] == ("autarch", "state")
                    and not (parts[:3] == ("autarch", "state", "tmp") and len(parts) > 3))):
            raise ArchiveError("Refusing a protected path (state permits only named paths under tmp).")
        subpath(rel.as_posix())
        current = self.root
        for part in rel.parts:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                break
            if link_like(info):
                raise ArchiveError(f"Refusing a link or reparse point: {current.relative_to(self.root)}")
        return path, rel

    def inventory(self, path, allow_legacy=False):
        dirs, files = {}, {}

        def visit(item):
            self.checkpoint()
            self.local(item, allow_legacy=allow_legacy)
            info = item.lstat()
            if link_like(info):
                raise ArchiveError("A link appeared during the archive scan.")
            if stat.S_ISDIR(info.st_mode):
                dirs[item] = fingerprint(info)
                for child in sorted(item.iterdir()):
                    visit(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                files[item] = fingerprint(info)
            else:
                raise ArchiveError(f"Refusing a non-regular or hard-linked file: {item.relative_to(self.root)}")

        visit(path)
        return dirs, files

    def rclone(self, command, *args, stdin=None):
        self.checkpoint()
        try:
            result = subprocess.run(
                ["rclone", command, *map(str, args)], input=stdin, capture_output=True,
                encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
            )
        except FileNotFoundError:
            raise ArchiveError("rclone was not found. Install it and configure the archive: remote.") from None
        self.checkpoint()
        if result.returncode:
            # Do not echo rclone diagnostics that could contain credentials or signed URLs.
            raise ArchiveError(f"rclone {command} failed (exit {result.returncode}). Check the archive: remote and path.")
        return result.stdout

    def check_remote(self):
        if "archive:" not in self.rclone("listremotes").splitlines():
            raise ArchiveError("The rclone archive: remote is not configured.")

    def link_sources(self, rel, remote):
        prefix = rf"(?:{re.escape(self.root.as_posix())}/|(?:\.\./)+)?"
        pattern = re.compile(
            r"(?<![\w./-])" + prefix + re.escape(rel.as_posix()) + r'(?=$|[/\s\])>`"\'#?,;:])',
            re.I if os.name == "nt" else 0,
        )
        source_dir = self.root / "kb/sources"
        if not source_dir.is_dir():
            return
        self.local(source_dir)
        for path in sorted(source_dir.glob("*.md")):
            self.checkpoint()
            if link_like(path.lstat()):
                continue
            before = path.read_bytes()
            raw = before.decode("utf-8-sig")
            note = Note.read(path, "source", raw, len(before))
            if not any(pattern.search(t.replace("\\", "/"))
                       for t in (note.scalar("raw"), note.body)):
                continue
            if note.errors:
                raise ArchiveError(f"Cannot set archive on malformed source {path.name}.")
            if note.scalar("archive") == remote:
                continue
            lines = raw.splitlines(keepends=True)
            end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
            nl = "\r\n" if lines[0].endswith("\r\n") else "\n"
            line = f"archive: {json.dumps(remote, ensure_ascii=False)}{nl}"
            index = next((i for i in range(1, end) if lines[i].startswith("archive:")), end)
            if index < end:
                following = index + 1
                while following < end and lines[following].lstrip().startswith("- "):
                    following += 1
                lines[index:following] = [line]
            else:
                lines.insert(end, line)
            if path.read_bytes() != before:
                raise ArchiveError(f"{path.name} changed during archiving. Retry to update its archive link.")
            data = "".join(lines).encode("utf-8")
            atomic_write(path, (b"\xef\xbb\xbf" if before.startswith(b"\xef\xbb\xbf") else b"") + data,
                         self.scratch)

    def record(self, rel, remote, upload, kept):
        self.local(self.manifest)
        self.manifest.parent.mkdir(parents=True, exist_ok=True)
        if not self.manifest.exists():
            with self.manifest.open("a", encoding="utf-8") as out:
                if out.tell() == 0:
                    out.write(MANIFEST_HEADER)
        cells = (date.today().isoformat(), rel.as_posix(), remote,
                 str(sum(info[2] for info in upload.values())), str(len(upload)), ", ".join(kept) or "none")
        with self.manifest.open("ab") as out:
            out.write(("| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |\n").encode("utf-8"))

    def push(self, path, *, dest=None, keep_text=False, delete_local=False, allow_legacy=False, older_than=None):
        path, rel = self.local(path, allow_legacy=allow_legacy)
        dirs, files = self.inventory(path, allow_legacy)
        if older_than is not None and any(info[3] >= older_than for info in (*dirs.values(), *files.values())):
            return
        remote = remote_path(dest if dest is not None else rel.as_posix())
        kept = {p for p, info in files.items() if keep_text and p.suffix.lower() in TEXT and info[2] < 200_000}
        if older_than is not None:
            # Seven-day-old loose videos are already eligible for outright cleanup.
            kept.update(p for p in files if p.suffix.lower() in VIDEO)
        upload = {p: info for p, info in files.items() if p not in kept}
        if older_than is not None and not upload:
            return  # Already archived or only disposable downloads remain.
        self.check_remote()
        if not upload:
            print(f"{rel.as_posix()}: no files to upload.")
            return
        if dirs:
            entries = "".join(p.relative_to(path).as_posix() + "\n" for p in upload)
            args = (path, remote, "--files-from-raw", "-")
            self.rclone("copy", *args, "--checksum", stdin=entries)
            self.rclone("check", *args, "--one-way", stdin=entries)
        else:
            self.rclone("copyto", path, remote, "--checksum")
            entry = json.loads(self.rclone("lsjson", "--stat", remote))
            if not entry or entry["IsDir"] or entry["Size"] != upload[path][2]:
                raise ArchiveError("Uploaded file failed size verification. Local copy was kept.")
        if self.inventory(path, allow_legacy) != (dirs, files):
            raise ArchiveError("Files changed during upload. No local files were deleted.")
        if dirs and refs_path(rel):
            self.link_sources(rel, remote)
        local_kept = kept if delete_local else files.keys()
        kept_names = sorted(p.relative_to(path).as_posix() if p != path else p.name for p in local_kept)
        self.checkpoint()
        self.record(rel, remote, upload, kept_names)
        if delete_local:
            for item, before in upload.items():
                self.checkpoint()
                self.local(item, allow_legacy=allow_legacy)
                if fingerprint(item.lstat()) != before:
                    raise ArchiveError(f"{item.relative_to(self.root)} changed after verification. It was kept.")
                item.unlink()
            for folder in reversed(dirs):
                self.local(folder, allow_legacy=allow_legacy)
                try:
                    folder.rmdir()  # Only empty directories, never recursive removal.
                except OSError:
                    if not any(folder.iterdir()):
                        raise
        print(f"Verified {len(upload)} file(s), {sum(s[2] for s in upload.values())} bytes at {remote}."
              f" Kept {len(local_kept)} local file(s).")

    def pull(self, name, to=None, allow_legacy=False):
        remote = remote_path(name)
        if to is None:
            # Custom --dest paths restore to the original repo path from the newest push.
            to = next((cells[1] for cells in reversed(self.records()) if cells[2] == remote),
                      remote[len(REMOTE) + 1:])
        target, _ = self.local(to, allow_legacy=allow_legacy)
        self.check_remote()
        entry = json.loads(self.rclone("lsjson", "--stat", remote))
        if not entry:
            raise ArchiveError("Archive path was not found.")
        if entry["IsDir"]:
            entries = json.loads(self.rclone("lsjson", "-R", remote))
            for item in entries:
                self.local(target / subpath(item["Path"]), allow_legacy=allow_legacy)
            self.rclone("copy", remote, target, "--ignore-existing")
        else:
            self.rclone("copyto", remote, target, "--ignore-existing")
        print(f"Restored {remote} to {target.relative_to(self.root).as_posix()} (existing files kept).")

    def records(self):
        if not self.manifest.exists():
            return []
        self.local(self.manifest)
        rows = (re.split(r"(?<!\\) \| ", line[2:-2]) for line in self.manifest.read_text(encoding="utf-8").splitlines()
                if re.match(r"^\| \d{4}-\d{2}-\d{2} \| ", line))
        return [cells for cells in rows if len(cells) == 6]

    def find(self, words):
        for cells in self.records():
            line = " | ".join(cells)
            if all(word.casefold() in line.casefold() for word in words):
                print(line)

    def walk_files(self, base):
        # Do not descend symlinks, junctions, or protected directories.
        for folder, dirs, files in os.walk(base):
            self.checkpoint()
            dirs[:] = [name for name in dirs if name.casefold() not in {"secrets", ".git", "legacy"}
                       and not link_like((Path(folder) / name).lstat())]
            for name in files:
                self.checkpoint()
                item = Path(folder) / name
                info = item.lstat()
                if stat.S_ISREG(info.st_mode) and not link_like(info):
                    yield item, info

    def sweep(self, now=None):
        now = time.time() if now is None else now
        errors, downloads, packs = [], 0, 0
        packs_root = self.root / "kb/packs"
        self.local(packs_root)
        for pack, info in self.walk_files(packs_root):
            if not pack.name.startswith(".") and info.st_mtime < now - 30 * DAY:
                self.local(pack)
                pack.unlink()
                packs += 1
        for refs in sorted(self.root.glob("ventures/*/refs")):
            self.checkpoint()
            try:
                self.local(refs)
                if not refs.is_dir():
                    continue
                # Decide what is stale before removing downloads, which changes directory mtimes.
                for child in sorted(refs.iterdir()):
                    self.checkpoint()
                    try:
                        if child.is_dir() and child.lstat().st_mtime < now - 7 * DAY:
                            self.push(child, keep_text=True, delete_local=True, older_than=(now - 7 * DAY) * 1e9)
                    except (ArchiveError, OSError, ValueError) as exc:
                        errors.append(f"{child.relative_to(self.root)}: {exc}")
                for item, info in self.walk_files(refs):
                    if item.suffix.lower() in VIDEO and info.st_mtime < now - DAY:
                        self.local(item)
                        item.unlink()
                        downloads += 1
            except (ArchiveError, OSError, ValueError) as exc:
                errors.append(f"{refs.relative_to(self.root)}: {exc}")
        print(f"Sweep removed {downloads} stale video download(s) and {packs} expired KB pack(s).")
        if errors:
            raise ArchiveError("\n".join(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    push = commands.add_parser("push", help="copy, verify, and optionally remove the local copy")
    push.add_argument("path")
    push.add_argument("--dest", help="subpath under the archive root")
    push.add_argument("--keep-text", action="store_true")
    push.add_argument("--delete-local", action="store_true")
    push.add_argument("--allow-legacy", action="store_true")
    pull = commands.add_parser("pull", help="restore archived assets without replacing local files")
    pull.add_argument("remote")
    pull.add_argument("--to")
    pull.add_argument("--allow-legacy", action="store_true")
    ls = commands.add_parser("ls", help="list a folder in the archive")
    ls.add_argument("remote", nargs="?", default="")
    find = commands.add_parser("find", help="search the local manifest")
    find.add_argument("words", nargs="+")
    commands.add_parser("sweep", help="archive stale reference packs and remove expired scratch packs/downloads")
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    archive = Archive()
    try:
        if command == "ls":
            archive.check_remote()
            sys.stdout.write(archive.rclone("lsf", remote_path(args["remote"], root_ok=True)))
        else:
            if command == "pull":
                args["name"] = args.pop("remote")
            getattr(archive, command)(**args)
        return 0
    except (ArchiveError, OSError, ValueError) as exc:
        print(f"Archive: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
