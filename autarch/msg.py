"""Local worker mail and replies in the worker's #workflows post.

    python autarch/msg.py send <run-id|pid|exact title|principal|owner> "text" [--from <run-id>]
    python autarch/msg.py inbox [--for <run-id|principal>] [--mark-read]
    python autarch/msg.py list

Use literal, non-secret text only. Mail to the principal stays in its mailbox.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from clock import fmt_local
from state_io import atomic_write

STATE = Path(__file__).resolve().parent / "state"
RUN_ID_ENV = "AUTARCH_RUN_ID"
MAX_BYTES = 4096
RUN_ID = re.compile(r"[0-9a-f]{32}")
SECRET_PATH = re.compile(r"\bsecrets[/\\]", re.IGNORECASE)


class MailError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse errors can include raw user input. Never echo it back on failure.
        super().error("invalid mailbox arguments; use --help")


def address(value: str) -> str:
    if value != "principal" and not RUN_ID.fullmatch(value):
        raise MailError("Use principal or a full worker run ID.")
    return value


def mailbox(state: Path, who: str, *, read: bool = False) -> Path:
    path = state.resolve() / "mail" / address(who)
    if read:
        path /= "read"
    if path.resolve() != path:
        raise MailError("The mailbox path must not be redirected.")
    return path


def unread_paths(state: Path, who: str) -> list[Path]:
    return sorted(p for p in mailbox(state, who).glob("*.json")
                  if p.resolve() == p and p.is_file())


def notice(state: Path) -> str | None:
    count = len(unread_paths(state, "principal"))
    if count:
        return f"{count} unread message(s): python autarch/msg.py inbox --for principal --mark-read"
    return None


def active_by_id(state: Path) -> dict[str, dict]:
    from worker import active_workers

    return {p.stem: w for w in active_workers(state / "workers")
            if RUN_ID.fullmatch((p := Path(w["registry"])).stem)}


def recipient(target: str, active: dict[str, dict]) -> str:
    if target == "principal" or target in active:
        return target
    ids = [run_id for run_id, w in active.items()
           if target == str(w["pid"]) or target == w["title"]]
    if len(ids) > 1:
        raise MailError("More than one worker matches. Use a run ID from msg.py list.")
    if not ids:
        raise MailError("No active worker matches that run ID, PID or exact title (unknown or finished).")
    return ids[0]


def mirror(state: Path, active: dict[str, dict], mail: dict) -> None:
    import discord

    for who in dict.fromkeys((mail["from"], mail["to"])):
        if who == "principal":
            continue
        try:
            row = active[who]
            thread = row.get("thread_id")
            if not thread:
                # It may have opened its post since we resolved the address.
                thread = active_by_id(state).get(who, {}).get("thread_id")
            if not thread:
                print(f"Mail delivered; worker {who} has no #workflows post yet.", file=sys.stderr)
                continue
            other = mail["to"] if who == mail["from"] else mail["from"]
            peer = "principal" if other == "principal" else f"worker {other}"
            if who == mail["from"] == mail["to"]:
                direction = "this worker → this worker"
            else:
                direction = f"this worker → {peer}" if who == mail["from"] else f"{peer} → this worker"
            line = f"✉ {direction}: " + " ".join(mail["text"].splitlines())
            # Keep one Discord line. Unicode may take two UTF-16 units per character.
            encoded = line.encode("utf-16-le")
            if len(encoded) > 2 * discord.MAX:
                line = encoded[:2 * (discord.MAX - 1)].decode("utf-16-le", errors="ignore") + "…"
            discord.post_to(str(thread), line)
        except Exception:
            print(f"Mail delivered; Discord mirror failed for worker {who}.", file=sys.stderr)


def store(state: Path, sender: str, to: str, text: str, now: datetime, key: str) -> None:
    folder = mailbox(state, to)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{now:%Y%m%dT%H%M%S.%fZ}-{key}-{sender}.json"
    if path.exists() or (mailbox(state, to, read=True) / path.name).exists():
        return  # a Discord retry must not redeliver even after the inbox was read
    data = {"from": sender, "to": to, "at": now.isoformat(timespec="microseconds"), "text": text}
    atomic_write(path, json.dumps(data, ensure_ascii=False), state / "tmp")


def deliver_owner(state: Path, thread: str, message: dict, run_id: str | None, destination: str) -> None:
    """File authenticated Discord mail and notify the principal."""
    text = "\n".join(part for part in (message["text"].strip(), *filter(None, message["attachments"])) if part)
    if SECRET_PATH.search(text):
        raise MailError("Keep secrets and their paths out of thread chat.")
    at = datetime.fromisoformat(message["at"])
    key = f"discord-{int(message['id'])}"
    if run_id:
        store(state, "owner", run_id, f"OWNER (in your thread): {text}", at, key)
    summary = " ".join(text.splitlines())
    store(state, "owner", "principal", f"To {destination} in #workflows <#{thread}>: {summary}", at, key)


def reply_to_owner(active: dict[str, dict], sender: str, text: str) -> None:
    import discord

    if sender == "principal" or not (thread := active[sender].get("thread_id")):
        raise MailError("Only an active worker with a #workflows post can reply to the owner.")
    try:
        discord.post_to(str(thread), f"**Agent reply**\n{text}")
    except Exception as exc:
        raise MailError("Could not post the agent reply to Discord.") from exc
    print("Posted to your #workflows thread.", flush=True)


def send(state: Path, target: str, text: str, sender: str | None, caller: str) -> None:
    if not text.strip() or len(text.encode("utf-8")) > MAX_BYTES:
        raise MailError(f"Message must be nonempty and at most {MAX_BYTES} UTF-8 bytes.")
    if SECRET_PATH.search(text) or SECRET_PATH.search(target):
        raise MailError("Do not send anything from secrets/ or refer to files there.")
    sender = address(caller if sender is None else sender)
    if caller != "principal" and caller != sender:
        raise MailError("A worker can only send as its own run ID.")
    active = active_by_id(state)
    if sender != "principal" and sender not in active:
        raise MailError("Sender is not an active worker.")
    if target == "owner":
        if caller != sender:
            raise MailError("An owner reply must come from the worker itself.")
        reply_to_owner(active, sender, text)
        return
    to = recipient(target, active)
    store(state, sender, to, text, datetime.now(timezone.utc), uuid.uuid4().hex)
    print(f"Delivered to {to}.", flush=True)
    if to != "principal":
        mirror(state, active, {"from": sender, "to": to, "text": text})


def inbox(state: Path, who: str, mark_read: bool) -> None:
    paths = sorted(unread_paths(state, who), key=lambda path: not path.name.endswith("-owner.json"))
    shown = False
    for path in paths:
        try:
            msg = json.loads(path.read_text(encoding="utf-8"))
            sender = "owner" if msg["from"] == "owner" else address(msg["from"])
            at = fmt_local(datetime.fromisoformat(msg["at"]), date=True)
            content = msg["text"]
            if msg["to"] != who or not isinstance(content, str) or SECRET_PATH.search(content):
                raise MailError("invalid mail")
            if mark_read:
                archive = mailbox(state, who, read=True)
                archive.mkdir(exist_ok=True)
                path.replace(archive / path.name)
        except FileNotFoundError:
            continue  # another reader already moved it
        except (KeyError, TypeError, ValueError):
            print("Skipped an invalid mail file without displaying it.", file=sys.stderr)
            continue
        print(f"[{at}] {sender}: {content}")
        shown = True
    if not shown:
        print("No unread messages.")


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="cmd", required=True)
    delivery = commands.add_parser("send", help="send literal, non-secret text")
    delivery.add_argument("to")
    delivery.add_argument("text")
    delivery.add_argument("--from", dest="sender")
    receive = commands.add_parser("inbox", help="show unread messages")
    receive.add_argument("--for", dest="who")
    receive.add_argument("--mark-read", action="store_true")
    commands.add_parser("list", help="list active workers")
    args = parser.parse_args(argv)
    caller = os.environ.get(RUN_ID_ENV, "principal")
    try:
        if args.cmd == "send":
            send(STATE, args.to, args.text, args.sender, caller)
        elif args.cmd == "inbox":
            inbox(STATE, caller if args.who is None else args.who, args.mark_read)
        else:
            active = active_by_id(STATE)
            for run_id, w in sorted(active.items(), key=lambda pair: pair[1]["started"]):
                status = " | queued" if w.get("status") == "queued" else ""
                print(f"{run_id} | PID {w['pid']} | {w['title']} | {w.get('pool', 'starting')} | "
                      f"{fmt_local(w['started'], date=True)}{status}")
            if not active:
                print("No active workers.")
    except MailError as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError:
        print("Could not access mailbox state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    sys.exit(main())
