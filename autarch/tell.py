"""The principal's line to the owner.

  python autarch/tell.py chat "text"       say something in #executive-chat (your normal reply
                                           text is streamed there anyway). Kevin does NOT answer
                                           asks in chat: never ask him for anything there.
  python autarch/tell.py chat "text" --attach path/to/clip.mp4 [--attach ...]
        Attach clips, images, audio or PDFs from inside the repo, excluding secrets/.
        Allowed: .mp4 .webm .png .jpg .jpeg .gif .wav .mp3 .pdf, up to 10 MB per file.
  python autarch/tell.py approval --title "Open an Etsy shop?" "why, cost, risk, alternatives"
        ONLY for spending money or a critical decision -> its own post in #approvals (rare;
        an answer may take weeks: never wait for one)
        Add --attach <file> (repeatable) to include files in the post under the chat rules above.
  python autarch/tell.py approval --task --title "Create a Gumroad API token" "exact steps, why no other route"
        ONLY for something essential that only Kevin can physically do and no other route
        exists (rare; keep his intervention to a bare minimum)
        Add --keep-url <substring> (repeatable) for each browser tab the task needs left open;
        the browser tidy closes every other tab even while the task is open.
  python autarch/tell.py approvals         list open approvals
  python autarch/tell.py decide A20261205-034916 approved|denied|withdrawn "one-line note"
        close an approval once Kevin answers (or it is no longer needed): marks its post
  python autarch/tell.py inbox             owner messages not yet seen by `inbox`
  python autarch/tell.py log "text"        #executive-log; normally the runner posts your
                                           session report there, so you rarely need this
  Text may also come from a file:  tell.py chat --file note.md
  Without --title, use the first line for the approval title and the rest for the body.
  Approval titles and bodies both need at least 10 characters and cannot start with '-'.
  Kevin's replies inside an approval post reach you as OWNER MESSAGE, labelled with its id.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import re
import stat
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discord  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch" / "state"
ATTACH_LIMIT = 10 * 1024 * 1024
ATTACH_EXTS = {".mp4", ".webm", ".png", ".jpg", ".jpeg", ".gif", ".wav", ".mp3", ".pdf"}


def _text(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str:
    if args.file is None:
        return " ".join(args.text).strip()
    if args.text:
        parser.error("use either --file or inline text, not both")
    try:
        return args.file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        parser.error("cannot read --file as UTF-8 text")


def _append(name: str, rec: dict) -> None:
    STATE.mkdir(exist_ok=True)
    with (STATE / name).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _attach_path(path: Path) -> Path:
    # Check the supplied path and the resolved target (including links and junctions).
    for candidate in (path.absolute(), path.resolve()):
        if not candidate.is_relative_to(ROOT):
            raise ValueError("attachments must be inside the repo")
        parts = candidate.relative_to(ROOT).parts
        if any(part.casefold() == "secrets" for part in parts):
            raise ValueError("attachments cannot be inside secrets/")
        if any(":" in part for part in parts):
            raise ValueError("attachments must be regular files")
        if candidate.suffix.lower() not in ATTACH_EXTS:
            raise ValueError(f"unsupported attachment extension (allowed: {' '.join(sorted(ATTACH_EXTS))})")
    return candidate


def _attachment_form(payload: dict, paths: list[Path], *,
                     forum: bool = False) -> tuple[bytes, str]:
    nonce = uuid.uuid4().hex
    boundary = f"----AutarchForm{nonce}"
    attachments, files = [], []
    size = 0
    for index, path in enumerate(paths):
        file_stat = path.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("attachments must be regular files")
        too_large = f"attachment {index + 1} exceeds 10 MB; re-encode or resize it before sending"
        if file_stat.st_size > ATTACH_LIMIT:
            raise ValueError(too_large)
        with path.open("rb") as source:
            data = source.read(ATTACH_LIMIT + 1)
        if len(data) > ATTACH_LIMIT:
            raise ValueError(too_large)
        name = re.sub(r"[^a-zA-Z0-9._-]", "_", path.name)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        attachments.append({"id": index, "filename": name})
        part = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files[{index}]"; filename="{name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n").encode("ascii") + data + b"\r\n"
        size += len(part)
        if size >= 25 * 1024 * 1024:
            raise ValueError("Discord requests are limited to 25 MiB; send fewer attachments at once")
        files.append(part)
    if forum:
        payload = {**payload, "message": {**payload["message"], "attachments": attachments}}
    else:
        payload = {**payload, "nonce": nonce[:24], "enforce_nonce": True, "attachments": attachments}
    encoded = json.dumps(payload).encode("utf-8")
    head = (f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="payload_json"\r\n'
            "Content-Type: application/json\r\n\r\n").encode("ascii")
    tail = f"--{boundary}--\r\n".encode("ascii")
    if size + len(head) + len(encoded) + 2 + len(tail) > 25 * 1024 * 1024:
        raise ValueError("Discord requests are limited to 25 MiB; send fewer attachments at once")
    return b"".join([head, encoded, b"\r\n", *files, tail]), f"multipart/form-data; boundary={boundary}"


def _prepare_attachments(parser: argparse.ArgumentParser, payload: dict,
                         paths: list[Path], *, forum: bool = False) -> tuple[bytes, str]:
    try:
        return _attachment_form(payload, [_attach_path(path) for path in paths], forum=forum)
    except (OSError, RuntimeError):
        parser.error("cannot read attachment; check that each file exists and is readable")
    except ValueError as exc:
        parser.error(str(exc))


def _post_attachments(chunks: list[str], data: bytes, content_type: str) -> list[str]:
    settings = discord.settings()
    route = f"/channels/{settings['channels']['chat']}/messages"
    token = settings["token"]
    ids = [discord._req("POST", route, token, data=data, content_type=content_type)["id"]]
    for part in chunks[1:]:
        ids.append(discord._req("POST", route, token,
                                {"content": part, "allowed_mentions": {"parse": []}})["id"])
    return ids


def inbox() -> None:
    path = STATE / "inbox.jsonl"
    seen_path = STATE / "inbox.seen"
    seen = seen_path.read_text().strip() if seen_path.exists() else "0"
    new = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = json.loads(line)
            if int(m["id"]) > int(seen):
                new.append(m)
    if not new:
        print("No new owner messages.")
        return
    for m in new:
        print(f"[{m['at'][:16]} #{m['channel']} id={m['id']}] {m['text']}")
        for a in m.get("attachments") or []:
            print(f"   attachment: {a}")
    seen_path.write_text(new[-1]["id"])


MARK = {"approved": "✅", "denied": "❌", "withdrawn": "🚫", "done": "☑️"}


def _records() -> list[dict]:
    path = STATE / "approvals.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def _save_records(recs: list[dict]) -> None:
    (STATE / "approvals.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")


def approval(title: str, text: str, *, task: bool, keep_urls: list[str],
             encode_form: discord.FormEncoder | None = None) -> int:
    aid = time.strftime("A%Y%m%d-%H%M%S")
    taken = {r["id"] for r in _records()}
    base, n = aid, 1
    while aid in taken:
        n += 1
        aid = f"{base}-{n}"
    kind = "task" if task else "decision"
    icon = "🔧" if task else "⚖️"
    head = ("**Task only you can do**" if task else "**Decision needed**") + f" · `{aid}`"
    foot = ("Reply in this thread when it's done, or if you're stuck."
            if task else "Reply in this thread: yes / no, and any conditions.")
    tid, ids = discord.new_thread("approvals", f"{icon} {title}", f"{head}\n{text}\n\n-# {foot}",
                                  encode_form=encode_form)
    _append("approvals.jsonl", {"id": aid, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": kind,
                                "title": title, "text": text, "thread": tid, "messages": ids, "state": "pending",
                                **({"keep_urls": keep_urls} if keep_urls else {})})
    print(f"posted {kind} {aid} to #approvals (thread {tid})")
    return 0


def decide(args: list[str]) -> int:
    if len(args) < 2 or args[1] not in MARK:
        print('usage: tell.py decide <id> approved|denied|withdrawn|done "note"')
        return 2
    aid, outcome, note = args[0], args[1], " ".join(args[2:]).strip()
    recs = _records()
    rec = next((r for r in recs if r["id"] == aid), None)
    if not rec:
        print(f"no approval {aid}")
        return 2
    if rec.get("state") not in (None, "pending"):
        print(f"{aid} is already {rec['state']}" + (f" ({rec.get('note')})" if rec.get("note") else ""))
        return 0
    rec.update(state=outcome, decided_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), note=note)
    if rec.get("thread"):
        discord.post_to(rec["thread"], f"{MARK[outcome]} **{outcome.capitalize()}**" + (f" — {note}" if note else ""))
        discord.edit_thread(rec["thread"], name=f"{MARK[outcome]} {rec.get('title', aid)}"[:100],
                            archived=True, locked=True)
    _save_records(recs)
    print(f"{aid} -> {outcome}")
    return 0


def list_open() -> int:
    open_ = [r for r in _records() if r.get("state") == "pending"]
    for r in open_:
        print(f"{r['id']} [{r.get('kind', 'decision')}] {r.get('title') or r['text'][:80]}")
    if not open_:
        print("No open approvals.")
    return 0


def main(argv: list[str]) -> int:
    commands = {"log", "chat", "approval", "approvals", "decide", "inbox"}
    # Help wins even after a malformed option or a positional argument.
    help_requested = any(arg in {"--help", "-h"} for arg in argv)
    if help_requested or not argv or argv[0] not in commands:
        print("usage: tell.py <command> [arguments]\n\n" + __doc__)
        return 0 if help_requested else 2
    kind, rest = argv[0], argv[1:]
    parser = argparse.ArgumentParser(prog=f"tell.py {kind}", allow_abbrev=False)
    if kind in {"chat", "log", "approval"}:
        parser.add_argument("--file", type=Path)
        parser.add_argument("text", nargs="*")
    if kind in {"chat", "approval"}:
        parser.add_argument("--attach", type=Path, action="append", default=[])
    if kind == "approval":
        parser.add_argument("--title")
        parser.add_argument("--task", action="store_true")
        parser.add_argument("--keep-url", action="append", default=[])
    elif kind == "decide":
        parser.add_argument("id")
        parser.add_argument("outcome", choices=MARK)
        parser.add_argument("note", nargs="*")
    try:
        args = parser.parse_intermixed_args(rest)
        if kind in {"chat", "log", "approval"}:
            text = _text(args, parser)
        if kind == "approval":
            title = args.title
            if title is None:
                title, _, text = text.partition("\n")
            title, text = title.strip(), text.strip()
            for field, value in (("title", title), ("body", text)):
                if value.startswith("-"):
                    parser.error(f"approval {field} must not start with '-'")
                if len(value) < 10:
                    parser.error(f"approval {field} must be at least 10 characters")
            def encode_form(payload: dict) -> tuple[bytes, str]:
                return _prepare_attachments(parser, payload, args.attach, forum=True)

            return approval(title, text, task=args.task, keep_urls=args.keep_url,
                            encode_form=encode_form if args.attach else None)
        elif kind in {"chat", "log"} and not text:
            parser.error("nothing to send")
        if kind == "chat" and args.attach:
            chunks = discord._chunks(text)
            form = _prepare_attachments(parser, {"content": chunks[0], "allowed_mentions": {"parse": []}},
                                        args.attach)
    except SystemExit as exc:
        return exc.code

    if kind == "inbox":
        inbox()
        return 0
    if kind == "decide":
        return decide([args.id, args.outcome, *args.note])
    if kind == "approvals":
        return list_open()
    if kind == "chat" and args.attach:
        ids = _post_attachments(chunks, *form)
    else:
        ids = discord.post(kind, text)
    _append("outbox.jsonl", {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "channel": kind, "text": text, "messages": ids})
    print(f"posted to #{kind} ({len(ids)} message(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
