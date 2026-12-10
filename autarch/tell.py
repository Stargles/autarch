"""The principal's line to the owner.

  python autarch/tell.py chat "text"       say something in #executive-chat (your normal reply
                                           text is streamed there anyway). Kevin does NOT answer
                                           asks in chat: never ask him for anything there.
  python autarch/tell.py approval --title "Open an Etsy shop?" "why, cost, risk, alternatives"
        ONLY for spending money or a critical decision -> its own post in #approvals (rare;
        an answer may take weeks: never wait for one)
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
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discord  # noqa: E402

STATE = Path(__file__).resolve().parent / "state"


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


def approval(title: str, text: str, *, task: bool, keep_urls: list[str]) -> int:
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
    tid, ids = discord.new_thread("approvals", f"{icon} {title}", f"{head}\n{text}\n\n-# {foot}")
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
        elif kind in {"chat", "log"} and not text:
            parser.error("nothing to send")
    except SystemExit as exc:
        return exc.code

    if kind == "inbox":
        inbox()
        return 0
    if kind == "approval":
        return approval(title, text, task=args.task, keep_urls=args.keep_url)
    if kind == "decide":
        return decide([args.id, args.outcome, *args.note])
    if kind == "approvals":
        return list_open()
    ids = discord.post(kind, text)
    _append("outbox.jsonl", {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "channel": kind, "text": text, "messages": ids})
    print(f"posted to #{kind} ({len(ids)} message(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
