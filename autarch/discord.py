"""Minimal Discord REST client for Autarch (no gateway, no dependencies).

The bot token and channel ids live outside the repo in ~/.config/autarch/bridge.json
(written by the old bridge setup). Channel roles used here:

  chat       two-way conversation with the owner (#executive-chat); approval requests too
  log        progress reports from the principal (#executive-log)
  commands   the old #chat channel; the owner's /status lands here
  approvals  forum channel: one post (thread) per decision or owner-only task
"""
from __future__ import annotations

import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = Path(os.environ.get("AUTARCH_BRIDGE_SETTINGS") or Path.home() / ".config" / "autarch" / "bridge.json")
API = "https://discord.com/api/v10"
MAX = 1900
SELFTEST_REQUEST_LOG = "AUTARCH_SELFTEST_DISCORD_LOG"
FormEncoder = Callable[[dict], tuple[bytes, str]]


class DiscordError(RuntimeError):
    pass


def settings() -> dict:
    raw = json.loads(SETTINGS.read_text(encoding="utf-8"))
    config = ROOT / "autarch" / "config.json"
    if not config.exists():   # fresh checkout: config.json is git-ignored
        config = ROOT / "autarch" / "config.example.json"
    cfg = json.loads(config.read_text(encoding="utf-8"))
    return {
        "token": raw["token"].strip(),
        "channels": cfg["discord"]["channels"],
        "owner_ids": cfg["discord"]["owner_ids"],
    }


def _req(method: str, path: str, token: str, body: dict | None = None,
         *, data: bytes | None = None, content_type: str = "application/json") -> object:
    if log := os.environ.get(SELFTEST_REQUEST_LOG):
        # Report even attempts caught by a worker or the feed's retry/error handling.
        with Path(log).open("a", encoding="utf-8") as f:
            f.write(f"{method}\n")
        raise DiscordError(f"selftest blocked an unmocked Discord {method} request")
    if data is None and body is not None:
        data = json.dumps(body).encode()
    for attempt in range(5):
        headers = {
            "Authorization": f"Bot {token}",
            "User-Agent": "DiscordBot (autarch, 2.0)",
        }
        if data is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read().decode()).get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(min(wait, 30) + 0.25)
                continue
            raise DiscordError(f"{method} {path}: HTTP {e.code} {e.read().decode()[:300]}") from e
        except urllib.error.URLError as e:
            if attempt == 4:
                raise DiscordError(f"{method} {path}: {e}") from e
            time.sleep(2 * (attempt + 1))
    raise DiscordError(f"{method} {path}: rate limited")


def _chunks(text: str) -> list[str]:
    text = text.strip() or "(empty)"
    out = []
    while len(text) > MAX:
        cut = text.rfind("\n", 0, MAX)
        if cut < MAX // 2:
            cut = MAX
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    out.append(text)
    return out


def post(role: str, text: str) -> list[str]:
    s = settings()
    channel = s["channels"][role]
    ids = []
    for part in _chunks(text):
        msg = _req("POST", f"/channels/{channel}/messages", s["token"],
                   {"content": part, "allowed_mentions": {"parse": []}})
        ids.append(msg["id"])
    return ids


def active_forum_threads(forum_role: str) -> list[dict]:
    s = settings()
    forum = s["channels"][forum_role]
    ch = _req("GET", f"/channels/{forum}", s["token"])
    active = _req("GET", f"/guilds/{ch['guild_id']}/threads/active", s["token"])
    return [t for t in active["threads"] if t.get("parent_id") == forum]


def recently_archived_threads(forum_role: str, since: datetime):
    """Public threads archived since the previous poll, newest archive first."""
    s = settings()
    forum = s["channels"][forum_role]
    query = {"limit": 100}
    while True:
        page = _req("GET", f"/channels/{forum}/threads/archived/public?{urllib.parse.urlencode(query)}", s["token"])
        for thread in page["threads"]:
            archived_at = thread["thread_metadata"]["archive_timestamp"]
            if datetime.fromisoformat(archived_at) < since:
                return
            yield thread
        if not page["has_more"] or not page["threads"]:
            return
        query["before"] = archived_at


def get_thread(thread_id: str) -> dict:
    return _req("GET", f"/channels/{thread_id}", settings()["token"])


def new_thread(forum_role: str, title: str, text: str,
               *, on_create: Callable[[str], None] | None = None,
               encode_form: FormEncoder | None = None) -> tuple[str, list[str]]:
    """Create a forum post, optionally encoding files in its starter message."""
    parts = _chunks(text)
    payload = {"name": title[:100], "message": {"content": parts[0], "allowed_mentions": {"parse": []}}}
    request = {"body": payload}
    if encode_form is not None:
        data, content_type = encode_form(payload)
        request = {"data": data, "content_type": content_type}
    s = settings()
    th = _req("POST", f"/channels/{s['channels'][forum_role]}/threads", s["token"], **request)
    if on_create:
        on_create(th["id"])  # record ownership before attempting any follow-up messages
    ids = [th["id"]]  # a forum post's starter message shares the thread id
    for part in parts[1:]:
        ids.append(_req("POST", f"/channels/{th['id']}/messages", s["token"],
                        {"content": part, "allowed_mentions": {"parse": []}})["id"])
    return th["id"], ids


def post_to(channel_id: str, text: str, *, nonce: str | None = None) -> list[str]:
    s = settings()
    parts = _chunks(text)
    if nonce is not None and len(parts) != 1:
        raise ValueError("A message nonce requires a single message")
    extra = {"nonce": nonce, "enforce_nonce": True} if nonce is not None else {}
    return [_req("POST", f"/channels/{channel_id}/messages", s["token"],
                 {"content": part, "allowed_mentions": {"parse": []}, **extra})["id"] for part in parts]


def post_file(role_or_channel_id: str, text: str, path: str | Path) -> list[str]:
    """Post a message with an attached file via multipart/form-data."""
    if len(text) > MAX:
        raise ValueError(f"Attachment message exceeds {MAX} characters")
    s = settings()
    channel = s["channels"].get(role_or_channel_id, role_or_channel_id)
    file_path = Path(path)
    file_bytes = file_path.read_bytes()
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    nonce = uuid.uuid4().hex
    boundary = f"----AutarchForm{nonce}"
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in file_path.name)
    payload = json.dumps({"content": text, "allowed_mentions": {"parse": []},
                          "nonce": nonce[:24], "enforce_nonce": True,
                          "attachments": [{"id": 0, "filename": safe_name}]}).encode("utf-8")
    body = b"".join([
        f"--{boundary}\r\n".encode("ascii"),
        b'Content-Disposition: form-data; name="payload_json"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        payload,
        b"\r\n",
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="files[0]"; filename="{safe_name}"\r\n'.encode("utf-8"),
        f"Content-Type: {mime}\r\n\r\n".encode("ascii"),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ])
    msg = _req("POST", f"/channels/{channel}/messages", s["token"],
               data=body, content_type=f"multipart/form-data; boundary={boundary}")
    return [msg["id"]]


def edit_message(channel_id: str, message_id: str, content: str) -> None:
    s = settings()
    _req("PATCH", f"/channels/{channel_id}/messages/{message_id}", s["token"],
         {"content": content, "allowed_mentions": {"parse": []}})


def edit_thread(thread_id: str, **fields) -> None:
    """e.g. edit_thread(id, name="✅ ...", archived=True)"""
    s = settings()
    _req("PATCH", f"/channels/{thread_id}", s["token"], fields)


def recent(role_or_id: str, limit: int = 50, after: str | None = None) -> list[dict]:
    """Messages oldest-first."""
    s = settings()
    channel = s["channels"].get(role_or_id, role_or_id)
    q = f"?limit={limit}" + (f"&after={after}" if after else "")
    msgs = _req("GET", f"/channels/{channel}/messages{q}", s["token"]) or []
    return sorted(msgs, key=lambda m: int(m["id"]))


def owner_messages_since(cursor: dict, threads: dict[str, str] | None = None,
                         *, on_thread_error=None) -> tuple[list[dict], dict]:
    """New owner-authored messages in every owner-facing channel since `cursor`.

    cursor maps channel id -> last seen message id. A channel with no cursor starts
    from its newest message (history is not replayed). `threads` maps extra channel ids
    (open approval threads) to the label reported as the message's channel; a new
    thread is read from its start."""
    s = settings()
    cursor = dict(cursor)
    found = []
    sources = [(s["channels"][r], r) for r in ("chat", "commands")] + list((threads or {}).items())
    for ch, role in sources:
        is_thread = ch in (threads or {})
        if ch not in cursor and not is_thread:
            latest = recent(ch, limit=1)
            cursor[ch] = latest[-1]["id"] if latest else "0"
            continue
        start = cursor.get(ch, ch)  # a forum starter shares its thread's ID
        try:
            msgs = recent(ch, limit=100, after=start)
        except DiscordError as e:
            if not is_thread or on_thread_error is None:
                raise
            on_thread_error(ch, e)
            continue
        cursor[ch] = start
        for m in msgs:
            cursor[ch] = m["id"]
            author = m.get("author") or {}
            if (author.get("id") in s["owner_ids"] and not author.get("bot") and not m.get("webhook_id")
                    and (m.get("content") or m.get("attachments"))):
                found.append({
                    "channel": role,
                    "id": m["id"],
                    "at": m["timestamp"],
                    "text": m.get("content", ""),
                    "attachments": [a.get("url") for a in m.get("attachments", [])],
                })
    return found, cursor
