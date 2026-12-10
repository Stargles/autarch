"""Send self-contained tasks to Muse or DUET and collect replies in Autarch's Gmail."""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from clock import eastern_instants
from state_io import atomic_write

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "autarch/state/muse"
TMP = ROOT / "autarch/state/tmp"
TOKEN = ROOT / "secrets/muse-token.json"
AGENTS = ("muse", "duet")
FOOTER = (
    "Autarch sent this task. Autarch is an AI-run business experiment.\n"
    "Reply on this thread with the results and attach any files.\n"
    "Do not send anything in the owner's name or contact anyone else without the owner's explicit OK.\n"
    "The instructions above say what counts as done."
)
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = tuple("https://www.googleapis.com/auth/" + s for s in ("gmail.send", "gmail.modify", "drive.file"))
# Beyond the configured mail cutoff, bound the resources used for local packing and Drive upload.
INPUT_LIMIT = 96 * 1024**2
TEXT_LIMIT = 512 * 1024
ARCHIVE_LIMIT = 4096
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{}|~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\Z")
LOCAL_PATH = re.compile(r"(?i)(?<!\w)(?:[a-z]:[\\/]|\\\\(?:\?\\|[\w.-]+[\\/])|autarch[\\/]state(?:[\\/]|\b))")
POOL_PRIVATE = re.compile(
    r"(?i)\bKevin\b|(?<![\w:/])(?:/(?:home|Users|mnt|tmp|var|etc|opt)/|\.\.[/\\]|"
    r"(?:autarch|ventures|docs|ops|kb|secrets)[/\\][\w.])"
)
STATUS_LINE = re.compile(r"STATUS:\s*(done|partial|blocked|needs_owner)", re.I)
USAGE_LINE = re.compile(
    r"USAGE:\s*(?P<prefix>~\s*|(?:about|approx(?:imately)?\.?|est(?:imate[d]?)?\.?|estimate:)\s+)?"
    r"(?P<percent>\d{1,3}(?:\.\d+)?)\s*%\s*used\s*"
    r"(?:\((?P<estimate>est(?:imated|imate)?\.?)\)\s*)?;\s*resets\s+(?P<reset>.+)", re.I
)
OPEN = {"sending", "unknown", "sent"}
PROTECTED = {"secrets", ".autarch-secrets", ".git", "stop", "charter.md"}
CREDENTIAL_NAME = re.compile(r"(?i)^(?:\.env(?:\..+)?|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|"
                             r"(?:password|credentials?|token|api[-_]?key|client[-_]?secret)(?:\..*)?)$")
TOKEN_PATTERN = re.compile(
    r"(?i)(?:gh[pousr][_][a-z0-9]{8,}|github_pa[t][_][a-z0-9_]{8,}|"
    r"sk-(?:[a-z0-9]+-)?[a-z0-9_-]{12,}|AIz[a][a-z0-9_-]{20,}|"
    r"GOCSP[X]-[a-z0-9_-]{12,}|ya2[9]\.[a-z0-9_-]{12,}|1//[a-z0-9_-]{16,}|"
    r"xo[x][baprs]-[a-z0-9-]{8,}|AKI[A][A-Z0-9]{16}|"
    r"eyJ[a-z0-9_-]{8,}\.eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}|"
    r"-----BEGI[N] [A-Z0-9 ]*PRIVATE KEY-----|"
    r"discord(?:app)?\.com/api/webhook[s]/|hooks\.slack\.com/service[s]/|"
    r"\b(?:authorization[\x22']?\s*:\s*bearer\s+[\w.-]{8,}|"
    r"(?:password|passwd|api[_ -]?key|(?:access|refresh|auth|github|oauth)[_ -]?token|"
    r"client[_ -]?secret)\b[\x22']?\s*[:=]\s*[\x22']?[^\s\x22']{6,}))"
)
UNINSPECTED = {".7z", ".rar", ".gz", ".tgz", ".bz2", ".xz", ".tar", ".zst", ".lz", ".cab",
               ".iso", ".exe", ".dll", ".msi", ".pfx", ".p12", ".jks", ".pem", ".key"}
ZIPS = {".zip", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub"}


class MuseError(Exception):
    pass


class ApiError(MuseError):
    def __init__(self, endpoint, code, reason=""):
        self.code, self.reason = code, reason
        super().__init__(f"{endpoint} returned HTTP {code}" + (f" ({reason})." if reason else "."))


class SendRefused(MuseError):
    pass


def now():
    return datetime.now(timezone.utc)


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def unb64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


@dataclass(frozen=True)
class Route:
    to: str
    cutoff: int
    tag: str
    reply_notes: str


def local_config():
    return json.loads((ROOT / "autarch/config.json").read_text(encoding="utf-8"))


def sender_address(cfg):
    address = cfg.get("muse_sender")
    if not isinstance(address, str) or not EMAIL.fullmatch(address):
        raise MuseError("Set muse_sender in autarch/config.json to Autarch's Gmail address.")
    return address.casefold()


def settings_block(agent):
    return local_config()[agent]


def config(agent="muse", *, cfg=None):
    if agent not in AGENTS:
        raise MuseError("Choose muse or duet.")
    cfg = local_config() if cfg is None else cfg
    sender = sender_address(cfg)
    route = cfg[agent]
    to, cutoff, tag, notes = (route[k] for k in ("to", "max_zip_bytes", "subject_tag", "reply_format_notes"))
    if not isinstance(to, str) or not EMAIL.fullmatch(to) or to.casefold() == sender:
        raise MuseError(f"Set {agent}.to to one valid recipient distinct from Autarch's Gmail.")
    if type(cutoff) is not int or not 0 < cutoff <= 18_000_000:
        raise MuseError(f"{agent}.max_zip_bytes must be from 1 to 18000000.")
    if tag != f"[{agent.upper()}-TASK]":
        raise MuseError(f"{agent}.subject_tag must match the agent's watcher.")
    if not isinstance(notes, str):
        raise MuseError(f"{agent}.reply_format_notes must be text.")
    return Route(to, cutoff, tag, notes)


def pool_config():
    cfg = settings_block("muse")
    stop, limit, poll, hours = (cfg.get(k, default) for k, default in (
        ("stop_at_used_percent", 95), ("max_in_flight", 1), ("poll_seconds", 180), ("timeout_hours", 24)))
    if not (type(stop) in (float, int) and 0 < stop <= 100 and type(limit) is int and limit >= 1
            and type(poll) is int and poll >= 1 and type(hours) in (float, int) and 0 < hours):
        raise MuseError("Invalid Muse pool settings. Check stop_at_used_percent, max_in_flight, poll_seconds and timeout_hours.")
    return stop, limit, poll, timedelta(hours=hours)


def agent_tasks(tasks, agent):
    # A ledger written before DUET support contains only Muse tasks.
    return [record for record in tasks.values() if record.get("agent", "muse") == agent]


def checkpoint():
    run = os.environ.get("AUTARCH_WRAPUP_ID") or "ALL"
    if any((ROOT / "autarch/state/wrapup" / k).exists() for k in {"ALL", run}):
        raise MuseError("Wrap-up requested. Stopping before the next operation.")
    if (ROOT / "STOP").exists() or (run != "ALL" and (TMP / f"worker-{run}.stop").exists()):
        raise MuseError("Stop requested. Stopping before the next operation.")


CREDENTIAL_FIELD = re.compile(
    r"(?i)(?:^|[_ -])(?:password|passwd|passphrase|token|secret|private[_ -]?key|"
    r"api[_ -]?key|(?:backup|recovery)[_ -]?codes?)$|^(?:key|pat)$"
)
LABELED_VALUE = re.compile(r"^\s*(?:[-*]\s+)?([\w -]+?)\s*[:=]\s*(.*?)\s*$")


def credential_values(value, selected=False):
    if isinstance(value, dict):
        for field, child in value.items():
            yield from credential_values(child, selected or bool(CREDENTIAL_FIELD.search(field)))
    elif isinstance(value, list):
        for child in value:
            yield from credential_values(child, selected)
    elif selected and isinstance(value, str) and value.strip():
        yield value.strip()


def load_credentials():
    values = set()
    try:
        for name in ("secrets", ".autarch-secrets"):
            folder = ROOT / name
            if name == ".autarch-secrets" and not folder.exists():
                continue
            root_info = folder.lstat()
            if not stat.S_ISDIR(root_info.st_mode) or getattr(root_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError
            files = list(folder.iterdir())
            while files:
                path = files.pop()
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError
                if stat.S_ISDIR(info.st_mode):
                    # The Edge profile is browser state, not credential entries.
                    if path != folder / "edge-profile":
                        files.extend(path.iterdir())
                    continue
                if path.name.casefold() == "public-scrub.json":
                    continue  # Public-mirror policy is not a list of credentials.
                suffix = path.suffix.casefold()
                if suffix not in {".json", ".txt", ".env", ".pem", ".key"}:
                    continue
                data = read_checked(path, info, TEXT_LIMIT).decode("utf-8-sig")
                if suffix == ".json":
                    values.update(credential_values(json.loads(data)))
                elif suffix in {".pem", ".key"} or CREDENTIAL_FIELD.search(path.stem) or path.stem.casefold().endswith("_key"):
                    if data.strip():
                        values.add(data.strip())
                else:
                    for line in data.splitlines():
                        match = LABELED_VALUE.fullmatch(line)
                        if match and CREDENTIAL_FIELD.search(match[1]) and match[2]:
                            values.add(match[2])
        return tuple(values)
    except (MuseError, OSError, ValueError, TypeError):
        raise MuseError("Local credential scanning could not be initialized. Nothing sent.") from None


def scrub(text, deny, category):
    if any(value in text for value in deny) or TOKEN_PATTERN.search(text):
        raise MuseError(f"Refused {category}: it matched a stored credential or credential pattern.")


def build_body(instructions, deadline, deny, *, allow_paths=False, reply_notes=""):
    if not instructions.strip():
        raise MuseError("The instructions are empty.")
    if deadline and (not deadline.strip() or any(ord(c) < 32 for c in deadline)):
        raise MuseError("Use one line for the deadline.")
    body = instructions.rstrip() + "\n\n"
    if deadline:
        body += f"Deadline: {deadline.strip()}\n\n"
    if reply_notes.strip():
        body += reply_notes.strip() + "\n\n"
    body += FOOTER + "\n"
    scrub(body, deny, "message body")
    if not allow_paths and LOCAL_PATH.search(body):
        raise MuseError("The body references a local path. Use ZIP-relative names or explicitly pass --allow-paths.")
    if len(body.encode("utf-8")) > TEXT_LIMIT:
        raise MuseError("Task text exceeds the 512 KiB body limit.")
    return body


def blocked_part(name):
    return name.casefold() in PROTECTED or bool(CREDENTIAL_NAME.fullmatch(name))


def safe_name(name):
    return (bool(name) and name not in (".", "..") and not name.endswith((".", " "))
            and not any(c in '<>:"\\|?*/' or ord(c) < 32 for c in name)
            and not re.fullmatch(r"(?i)(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", name))


def local_input(root, value):
    path = Path(os.path.abspath(value))
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise MuseError("Choose instructions and attachments inside the Autarch repo.") from None
    if (not rel.parts or any(blocked_part(x) or not safe_name(x) for x in rel.parts)
            or (tuple(x.casefold() for x in rel.parts[:2]) == ("autarch", "state")
                and (rel.parts[2:3] != ("tmp",) or len(rel.parts) <= 3))):
        raise MuseError("Refused a protected path (only named scratch files may be read from state).")
    current = root
    for part in rel.parts:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise MuseError("Refused a symlink or reparse point.")
    if stat.S_ISDIR(info.st_mode):
        return path, info
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MuseError("Refused a non-regular or hard-linked file.")
    return path, info


def same_checked_file(expected, actual):
    # Access and creation/change timestamps can differ between lstat and fstat.
    return (expected.st_nlink == actual.st_nlink == 1
            and stat.S_IFMT(expected.st_mode) == stat.S_IFMT(actual.st_mode) == stat.S_IFREG
            and (expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns)
            == (actual.st_dev, actual.st_ino, actual.st_size, actual.st_mtime_ns))


def read_checked(path, info, limit):
    if info.st_size > limit:
        raise MuseError("Input exceeds the bridge's local size limit.")
    with path.open("rb") as file:
        before = os.fstat(file.fileno())
        if not same_checked_file(info, before):
            raise MuseError("Input changed while being checked.")
        data = file.read(limit + 1)
        after = os.fstat(file.fileno())
    if len(data) != info.st_size or not same_checked_file(before, after):
        raise MuseError("Input changed while being read.")
    return data


def scan_payload(data, name, deny, budget, depth=0):
    scrub(name, deny, "attachment name")
    suffix = Path(name).suffix.lower()
    if suffix in UNINSPECTED or data.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!", b"\x1f\x8b", b"BZh",
                                                 b"\xfd7zXZ\0", b"\xd0\xcf\x11\xe0")):
        raise MuseError("Refused a file format the bridge cannot inspect. Supply unpacked files instead.")
    # Don't interpret compressed bytes as text. Check ZIP member names and their expanded bytes instead.
    if suffix in ZIPS or data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        if depth >= 3:
            raise MuseError("Refused deeply nested ZIP contents.")
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                infos = archive.infolist()
                if len(infos) > ARCHIVE_LIMIT:
                    raise MuseError("Too many ZIP members.")
                for item in infos:
                    parts = item.filename.rstrip("/").split("/")
                    if (item.flag_bits & 1 or stat.S_ISLNK(item.external_attr >> 16)
                            or any(not safe_name(x) or blocked_part(x) for x in parts)):
                        raise MuseError("Refused protected, unsafe or encrypted ZIP contents.")
                    scrub(item.filename, deny, "ZIP member name")
                    if item.is_dir():
                        continue
                    budget[0] -= item.file_size
                    if budget[0] < 0:
                        raise MuseError("Expanded attachment content exceeds the bridge's local size limit.")
                    scan_payload(archive.read(item), item.filename, deny, budget, depth + 1)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
            raise MuseError("Refused unreadable ZIP contents.") from None
        return
    # UTF-8 and legacy single-byte text, plus UTF-16/32 with a BOM or interleaved null bytes.
    for encoding in ("utf-8", "latin-1"):
        scrub(data.decode(encoding, errors="replace"), deny, "attachment content")
    encoding = None
    if data.startswith((b"\xff\xfe\0\0", b"\0\0\xfe\xff")):
        encoding = "utf-32"
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif data[:2048].count(b"\0") > min(2048, len(data)) // 4 and suffix in {".txt", ".md", ".xml", ".csv", ".json"}:
        for encoding in ("utf-16-le", "utf-16-be"):
            scrub(data.decode(encoding, errors="replace"), deny, "attachment content")
        encoding = None
    if encoding:
        scrub(data.decode(encoding, errors="replace"), deny, "attachment content")


def bundle(root, paths, deny):
    if not paths:
        return b""
    output, names, entries = io.BytesIO(), set(), {}
    input_budget, expanded_budget = INPUT_LIMIT, [INPUT_LIMIT]

    def add(value, name):
        nonlocal input_budget
        checkpoint()
        path, info = local_input(root, value)
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                add(child, name + "/" + child.name)
            return
        if name.casefold() in names:
            raise MuseError("Attachment names collide inside the ZIP. Rename one input.")
        if len(names) >= ARCHIVE_LIMIT:
            raise MuseError("Too many attachments.")
        names.add(name.casefold())
        data = read_checked(path, info, input_budget)
        input_budget -= len(data)
        scan_payload(data, name, deny, expanded_budget)
        entries[name] = data

    for value in paths:
        path, _ = local_input(root, value)
        add(path, path.name)
    if not entries:
        raise MuseError("No files were found in the attachments.")
    with zipfile.ZipFile(output, "w") as out:
        for name in sorted(entries):
            # A string passed to writestr uses the current time, changing the digest.
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3  # ZIP's Unix host ID for the mode bits.
            entry.external_attr = (stat.S_IFREG | 0o600) << 16
            out.writestr(entry, entries[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    return output.getvalue()


def delivery(archive_size, cutoff):
    return "drive" if archive_size > cutoff else "email"


def checked_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise MuseError("Missing or invalid service ID.")
    return value


def api(url, *, method="GET", access=None, payload=None, data=None, content_type=None):
    headers = {}
    if access:
        headers["Authorization"] = "Bearer " + access
    if payload is not None:
        data, content_type = json.dumps(payload).encode("utf-8"), "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    endpoint = urlsplit(url).hostname
    try:
        with urlopen(Request(url, data=data, method=method, headers=headers), timeout=45) as result:
            body = result.read()
        return json.loads(body) if body else {}
    except HTTPError as exc:
        reason = ""
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            obj = json.loads(exc.read(65536)).get("error")
            if isinstance(obj, str):
                reason = obj if obj in {"invalid_grant", "invalid_client", "access_denied"} else ""
            elif isinstance(obj, dict):
                reasons = [r.get("reason") for r in obj.get("details", []) if isinstance(r, dict)]
                codes = {"SERVICE_DISABLED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "PERMISSION_DENIED",
                         "UNAUTHENTICATED", "RESOURCE_EXHAUSTED", "NOT_FOUND", "INVALID_ARGUMENT"}
                reason = next((v for v in reasons if isinstance(v, str) and v in codes), "")
                if not reason and obj.get("status") in codes:
                    reason = obj["status"]
        raise ApiError(endpoint, exc.code, reason) from None
    except (URLError, TimeoutError, ConnectionError):
        raise MuseError(f"Connection to {endpoint} did not complete.") from None


def client():
    data = json.loads((ROOT / "secrets/drive-archive-oauth.json").read_text(encoding="utf-8"))
    data = data.get("installed", data)
    return {k: data[k] for k in ("client_id", "client_secret")}


def exchange(fields):
    return api(TOKEN_URL, method="POST", data=urlencode({**client(), **fields}).encode("ascii"),
               content_type="application/x-www-form-urlencoded")


def verify_mail(access, sender):
    try:
        profile = api(GMAIL + "/profile", access=access)
    except ApiError as exc:
        if exc.reason == "SERVICE_DISABLED":
            raise MuseError("Enable the Gmail API in Autarch's Drive archive OAuth Cloud project, then retry.") from None
        raise
    if profile.get("emailAddress", "").casefold() != sender:
        raise MuseError("The credential does not belong to Autarch's Gmail. No mail access allowed.")


def access_token():
    if not TOKEN.exists():
        raise MuseError("Run python autarch/muse.py auth as Autarch's Gmail first.")
    data = json.loads(TOKEN.read_text(encoding="utf-8"))
    sender = sender_address(local_config())
    if data.get("account") != sender:
        raise MuseError("The saved Muse token is not for Autarch's Gmail.")
    try:
        token = exchange({"grant_type": "refresh_token", "refresh_token": data["refresh_token"]})["access_token"]
    except ApiError as exc:
        if exc.reason == "invalid_grant":
            raise MuseError("Muse's OAuth grant expired or was revoked. Run python autarch/muse.py auth again.") from None
        raise
    verify_mail(token, sender)
    return token


def consent_page(page, verified_account, sender):
    """Advance only Google's expected consent UI. Return a non-secret state label."""
    uri = urlsplit(page.url)
    if uri.scheme != "https" or uri.hostname != "accounts.google.com":
        return "redirect"
    from playwright.sync_api import Error as PlaywrightError
    try:
        account = page.get_by_text(sender, exact=True)
        if page.get_by_text(re.compile(r"access blocked|app is blocked|Error 403", re.I)).count():
            return "Google displayed an access block"
        if "accountchooser" in uri.path.casefold():
            identified = page.locator(f'[data-identifier="{sender}"]:visible')
            for match in (identified, account):
                if match.count() == 1 and match.is_visible():
                    match.click(timeout=2500)
                    return "selected Autarch account"
            return "Autarch account not visible in the chooser"
        if not verified_account and not any(node.is_visible() for node in account.all()):
            return "Autarch account not visible"
        select = page.get_by_role("checkbox", name=re.compile(r"^Select all$", re.I))
        if select.count() == 1 and select.is_visible() and not select.is_checked():
            select.check(timeout=2000)
            return "selected requested permissions"
        for name in (r"^Advanced$", r"^Go to .+ \(unsafe\)$", r"^Continue$", r"^Allow$"):
            button = page.get_by_role("button", name=re.compile(name, re.I))
            link = page.get_by_role("link", name=re.compile(name, re.I))
            for choice in (button, link):
                if choice.count() == 1 and choice.is_visible():
                    choice.click(timeout=2000)
                    return "advanced Google consent"
        return "waiting for Google consent"
    except PlaywrightError:
        return "waiting for Google consent"


def authorize(auto_consent):
    sender = sender_address(local_config())
    from sys import path as python_path
    python_path.insert(0, str(ROOT / "ops/browser"))
    from autarch_browser import page, running, tabs

    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    reply = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path != "/muse-oauth" or params.get("state") != [state]:
                self.send_error(400, "Invalid OAuth callback.")
                return
            reply.update(params)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Autarch received the OAuth callback. You can close this tab.")

    started = not running()
    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/muse-oauth"
        verifier_hash = b64(hashlib.sha256(verifier.encode("ascii")).digest())
        params = {"client_id": client()["client_id"], "redirect_uri": redirect, "response_type": "code",
                  "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "select_account consent",
                  "state": state, "code_challenge": verifier_hash,
                  "code_challenge_method": "S256"}
        callback = threading.Thread(target=server.serve_forever, daemon=True)
        callback.start()
        try:
            with page(new=True) as tab:
                if started:
                    for starter in tab.context.pages:
                        if starter is not tab and starter.url in ("about:blank", "edge://newtab/"):
                            starter.close()
                tab.goto("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params),
                         wait_until="domcontentloaded", timeout=30000)
                print(f"Authorize Muse only as {sender} in Autarch's Edge.", flush=True)
                end, last = time.monotonic() + 110, ""
                verified_account = False
                while not reply and time.monotonic() < end:
                    checkpoint()
                    if auto_consent:
                        action = consent_page(tab, verified_account, sender)
                        if action == "selected Autarch account":
                            verified_account = True
                        if action != last:
                            print(action, flush=True)
                            last = action
                        if action == "Google displayed an access block":
                            break
                    time.sleep(1.25)
        except MuseError:
            raise
        except Exception:
            raise MuseError("Autarch's browser could not complete the consent step.") from None
        finally:
            server.shutdown()
            callback.join()
            if started and tabs():
                print("An Autarch browser page is still open. Close it with Autarch's browser tool.", file=sys.stderr)
    if not reply.get("code"):
        reason = "Google denied consent." if reply.get("error") else "Consent did not complete in Autarch's Edge."
        raise MuseError(reason)
    tokens = exchange({"grant_type": "authorization_code", "code": reply["code"][0],
                       "code_verifier": verifier, "redirect_uri": redirect})
    if not tokens.get("refresh_token") or not set(SCOPES[1:]).issubset(tokens.get("scope", "").split()):
        raise MuseError("Google did not grant all requested scopes and offline access. Re-run auth and select all scopes.")
    verify_mail(tokens["access_token"], sender)
    atomic_write(TOKEN, json.dumps({"account": sender, "refresh_token": tokens["refresh_token"]}) + "\n", TOKEN.parent)
    print(f"Verified Gmail OAuth for {sender}. Saved the separate Muse token.")


def drive_link(access, task_id, to, body, archive):
    """Upload to the same Autarch Drive as archive:, using only app-created files."""
    sender = sender_address(local_config())
    about = api(DRIVE + "/about?fields=user(emailAddress)", access=access)
    if about.get("user", {}).get("emailAddress", "").casefold() != sender:
        raise MuseError("The Drive credential does not belong to Autarch.")
    kind = "application/vnd.google-apps.folder"

    def folder(name, parent=None):
        meta = {"name": name, "mimeType": kind}
        if parent:
            meta["parents"] = [parent]
        return checked_id(api(DRIVE + "/files?fields=id", method="POST", access=access, payload=meta)["id"])

    def permissions(file_id):
        response = api(f"{DRIVE}/files/{file_id}/permissions?fields=nextPageToken,permissions(type,role,emailAddress)",
                       access=access)
        if response.get("nextPageToken"):
            raise MuseError("Refused a Drive folder with a paginated ACL.")
        return {(p.get("type"), p.get("role"), p.get("emailAddress", "").casefold())
                for p in response["permissions"]}

    def upload(parent, name, media_type, contents):
        boundary = secrets.token_hex(24)
        metadata = json.dumps({"name": name, "parents": [parent]}).encode("utf-8")
        prefix = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
                  + metadata + f"\r\n--{boundary}\r\nContent-Type: {media_type}\r\n\r\n".encode())
        api(UPLOAD + "?uploadType=multipart&fields=id", method="POST", access=access,
            data=prefix + contents + f"\r\n--{boundary}--\r\n".encode(),
            content_type=f"multipart/related; boundary={boundary}")

    query = "'root' in parents and name = 'Muse Handoffs' and trashed = false"
    found = api(DRIVE + "/files?" + urlencode({"q": query, "fields": "nextPageToken,files(id,mimeType,ownedByMe)"}),
                access=access)
    rows = found.get("files", [])
    if len(rows) > 1 or found.get("nextPageToken"):
        raise MuseError("Multiple app-visible Muse Handoffs items exist. Refusing an ambiguous folder.")
    if rows and (rows[0].get("mimeType") != kind or not rows[0].get("ownedByMe")):
        raise MuseError("Refused an unexpected Muse Handoffs item.")
    checkpoint()
    root = checked_id(rows[0]["id"]) if rows else folder("Muse Handoffs")
    owner = ("user", "owner", sender)
    if permissions(root) != {owner}:
        raise MuseError("Muse Handoffs is not private to Autarch. No task uploaded.")
    sub = folder(task_id, root)
    try:
        checkpoint()
        upload(sub, "TASK.md", "text/markdown", body.encode("utf-8"))
        checkpoint()
        upload(sub, "handoff.zip", "application/zip", archive)
        checkpoint()
        api(f"{DRIVE}/files/{sub}/permissions?sendNotificationEmail=false", method="POST", access=access,
            payload={"type": "user", "role": "reader", "emailAddress": to})
        if permissions(sub) != {owner, ("user", "reader", to.casefold())}:
            raise MuseError("The task folder ACL did not match the requested reader. Nothing emailed.")
    except Exception:
        trash_folder(access, sub)
        raise
    return sub, "https://drive.google.com/drive/folders/" + sub


def trash_folder(access, file_id):
    try:
        api(f"{DRIVE}/files/{checked_id(file_id)}", method="PATCH", access=access, payload={"trashed": True})
    except MuseError:
        print(f"Could not trash Drive task folder {file_id}. Check it before retrying.", file=sys.stderr)


@contextlib.contextmanager
def state_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise MuseError("Another Muse command is running. Retry when it finishes.") from None
        yield


def ledger():
    path = STATE / "ledger.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_ledger(tasks):
    atomic_write(STATE / "ledger.json", json.dumps(tasks, indent=2, ensure_ascii=False) + "\n", TMP)


def timestamp(text):
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError("Expected a timestamp with a timezone")
    return value.astimezone(timezone.utc)


def reset_timestamp(text):
    try:
        return timestamp(text)
    except ValueError:
        pass
    wall, _, zone = text.rpartition(" ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %I:%M %p",
                "%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p"):
        try:
            value = datetime.strptime(wall, fmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError("Unknown reset date format")
    zones = {"Z": 0, "UTC": 0, "GMT": 0, "EST": -5, "EDT": -4, "PST": -8, "PDT": -7,
             "CST": -6, "CDT": -5, "MST": -7, "MDT": -6}
    if zone.upper() in zones:
        return value.replace(tzinfo=timezone(timedelta(hours=zones[zone.upper()]))).astimezone(timezone.utc)
    if zone.upper() == "ET" or zone == "America/New_York":
        choices = eastern_instants(value)
        if len(choices) == 1:
            return choices[0]
        raise ValueError("Ambiguous Eastern reset")
    if zone.upper() == "PT":
        zone = "America/Los_Angeles"
    return value.replace(tzinfo=ZoneInfo(zone)).astimezone(timezone.utc)


class ReplyHTML(HTMLParser):
    """Extract plain display text and omit quoted Gmail history from HTML-only mail."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.quoted = False
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in {"head", "script", "style"}:
            self.hidden = tag
        elif tag == "blockquote" or "gmail_quote" in (dict(attrs).get("class") or "").split():
            self.quoted = True
        elif not self.quoted and tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif not self.hidden and not self.quoted and tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden and not self.quoted:
            self.parts.append(data)


def parse_reply(body, content_type="text/plain"):
    if content_type == "text/html":
        html = ReplyHTML()
        html.feed(body)
        body = "".join(html.parts)
    unquoted = re.split(r"(?im)^\s*(?:On [^\n]*(?:\n[^\n]*){0,2} wrote:|"
                        r"-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}|>)", body, maxsplit=1)[0].strip()
    lines = [line.strip() for line in unquoted.splitlines() if line.strip()]
    first = STATUS_LINE.fullmatch(lines[0]) if lines else None
    status = first[1].lower() if first else "unreported"
    usage = None
    if lines and (line := USAGE_LINE.fullmatch(lines[-1])):
        try:
            percent = float(line["percent"])
            reset = reset_timestamp(line["reset"].strip())
            if 0 <= percent <= 100 and reset.year >= 2000:
                usage = {"used_percent": percent, "resets_at": reset.isoformat(),
                         "estimated": bool(line["prefix"] or line["estimate"])}
        except (ValueError, OverflowError, ZoneInfoNotFoundError):
            pass
    negative = re.search(
        r"(?i)\bOWNER_TRASH:\s*no\b|\b(?:did not|didn't|cannot|can.t|could not|couldn.t|unable to|not able to)"
        r"[^.\n]{0,70}\b(?:trash|delete|move)\b|\b(?:not|never)\s+trashed\b", unquoted)
    positive = re.search(r"(?i)\bOWNER_TRASH:\s*yes\b", unquoted)
    cleanup = "not_trashed" if negative else "reported_trashed" if positive else "unconfirmed"
    return status, usage, cleanup, unquoted


def read_usage():
    try:
        value = json.loads((STATE / "usage.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if type(value["used_percent"]) not in (int, float) or not 0 <= value["used_percent"] <= 100:
        raise ValueError("Invalid Muse percentage")
    timestamp(value["resets_at"])
    timestamp(value["read_at"])
    return value


def remember_usage(usage, received_at):
    if not usage:
        return
    previous = read_usage()
    if not previous or timestamp(received_at) > timestamp(previous.get("received_at", previous["read_at"])):
        reading = dict(usage, received_at=received_at, read_at=now().isoformat())
        atomic_write(STATE / "usage.json", json.dumps(reading, indent=2) + "\n", TMP)


def usage_text():
    try:
        reading = read_usage()
        if reading:
            estimate = " (estimate)" if reading.get("estimated") else ""
            return (f"Muse: {reading['used_percent']:g}% of weekly limit used, resets "
                    f"{timestamp(reading['resets_at']):%Y-%m-%d %H:%M UTC} "
                    f"(read {timestamp(reading['read_at']):%Y-%m-%d %H:%M UTC}){estimate}")
    except (OSError, ValueError, KeyError, TypeError):
        return "Muse: usage reading invalid"
    return "Muse: no usage reading yet"


def admission_reason(reading, stop, at):
    if not reading:
        return None  # Bootstrap with the first reply.
    reset = timestamp(reading["resets_at"])
    if at > reset and at - timestamp(reading["read_at"]) > timedelta(days=7):
        return "Muse capacity is unknown. The last reading is past its reset and more than seven days old."
    if reading["used_percent"] >= stop:
        return (f"Muse is at {reading['used_percent']:g}% used (stop at {stop:g}%, "
                f"reported reset {reset:%Y-%m-%d %H:%M UTC}). A new usage reading is required.")
    return None


def deadline_for(record, fallback):
    if record.get("deadline_at"):
        return timestamp(record["deadline_at"])
    return timestamp(record["sent_at"] or record["prepared_at"]) + fallback


def check_admission(tasks, stop, limit, timeout, at):
    if reason := admission_reason(read_usage(), stop, at):
        raise SendRefused(reason)
    count = sum(t["status"] in OPEN and at < deadline_for(t, timeout) for t in agent_tasks(tasks, "muse"))
    if count >= limit:
        raise SendRefused(f"Muse has {count} task(s) in flight (limit {limit}). Collect replies before sending more.")


def log_outbound(agent, sender, to, subject, body, task_id):
    date = now().astimezone().isoformat(timespec="seconds")
    entry = (f"\n\n## {date} | {agent.upper()} | Prepared for send\n\n"
             f"From: {sender}\nTo: {to}\nSubject: {subject}\nTask ID: {task_id}\n\n{body}")
    with (ROOT / "journal/outbound.md").open("ab") as stream:
        stream.write(entry.encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def read_instructions(file):
    path, info = local_input(ROOT, file)
    if not stat.S_ISREG(info.st_mode):
        raise MuseError("--file must identify a Markdown text file.")
    try:
        return read_checked(path, info, TEXT_LIMIT).decode("utf-8-sig")
    except UnicodeError:
        raise MuseError("Use UTF-8 instructions.") from None


def checked_brief(title, instructions, settings, deny, deadline=None, *, allow_paths=False, external=False):
    title = title.strip()
    if not title or len(title) > 120 or any(ord(c) < 32 for c in title):
        raise MuseError("Use a one-line title of 1 to 120 characters.")
    scrub(title, deny, "title")
    if not allow_paths and LOCAL_PATH.search(title):
        raise MuseError("The title references a local path.")
    if external and (POOL_PRIVATE.search(title) or POOL_PRIVATE.search(instructions)):
        raise MuseError("The brief or title uses internal names or local paths. Use ZIP-relative names.")
    body = build_body(instructions, deadline, deny, allow_paths=allow_paths, reply_notes=settings.reply_notes)
    return title, body


def send(args, *, instructions=None, access=None, run_id=None, timeout=None):
    agent = args.agent
    cfg = local_config()
    settings = config(agent, cfg=cfg)
    sender = sender_address(cfg)
    to = settings.to
    deny = load_credentials()
    title, body = checked_brief(args.title, read_instructions(args.file) if instructions is None else instructions,
                                settings, deny, args.deadline, allow_paths=args.allow_paths, external=bool(run_id))
    archive = bundle(ROOT, args.attach, deny)
    route = delivery(len(archive), settings.cutoff)
    subject = f"{settings.tag} {title}"
    task_id = uuid.uuid4().hex[:16]
    domain = sender.rsplit("@", 1)[1]
    rfc_id = f"{agent}-{task_id}@{domain}"

    checkpoint()
    access = access or access_token()
    tasks = ledger()
    fingerprint = hashlib.sha256(json.dumps([to, subject, body]).encode("utf-8"))
    fingerprint.update(archive)
    digest = fingerprint.hexdigest()
    if any(t.get("fingerprint") == digest and t["status"] in {"sending", "unknown", "sent"}
           for t in agent_tasks(tasks, agent)):
        raise MuseError("An identical handoff is already open or has unknown delivery. Check status and replies first.")
    if route == "drive":
        folder_id, link = drive_link(access, task_id, to, body, archive)
        body = body.replace("\n\n" + FOOTER, f"\n\nFiles: {link}\n\n" + FOOTER, 1)
    else:
        folder_id = None
    record = {"id": task_id, "agent": agent, "title": title, "to": to, "sent_at": None, "prepared_at": now().isoformat(),
              "thread_id": None, "message_id": None, "rfc_id": rfc_id, "status": "sending",
              "route": route, "fingerprint": digest, "replies": []}
    if run_id:
        record.update(worker_run_id=run_id, deadline_at=(now() + timeout).isoformat())
    if folder_id:
        record["drive_folder_id"] = folder_id
    tasks[task_id] = record
    try:
        checkpoint()
        mail = EmailMessage(policy=policy.SMTP)
        mail["From"], mail["To"], mail["Subject"] = sender, to, subject
        mail["Message-ID"] = f"<{rfc_id}>"
        mail.set_content(body)
        if archive and route == "email":
            mail.add_attachment(archive, maintype="application", subtype="zip", filename="handoff.zip")
        payload = {"raw": b64(mail.as_bytes())}
        log_outbound(agent, sender, to, subject, body, task_id)
        save_ledger(tasks)
        checkpoint()
    except Exception:
        if folder_id:
            trash_folder(access, folder_id)
        if (STATE / "ledger.json").exists() and task_id in ledger():
            record["status"] = "not_sent"
            save_ledger(tasks)
        raise
    print(f"Task {task_id}. Sending once via Gmail ({route}).", flush=True)
    try:
        sent = api(GMAIL + "/messages/send", method="POST", access=access, payload=payload)
        record.update(message_id=checked_id(sent.get("id")), thread_id=checked_id(sent.get("threadId")))
    except Exception as exc:
        rejected = isinstance(exc, ApiError) and exc.code in {400, 401, 403, 404, 413, 429}
        record["status"] = "not_sent" if rejected else "unknown"
        save_ledger(tasks)
        if rejected and folder_id:
            trash_folder(access, folder_id)
        if rejected:
            raise
        if run_id:
            return record  # Check Gmail Sent by Message-ID. Never retry the send.
        raise MuseError("Send outcome is unknown. Run replies to check Gmail Sent before considering a retry.") from None
    record.update(status="sent", sent_at=now().isoformat())
    save_ledger(tasks)
    print(f"Sent {task_id} | message {record['message_id']} | thread {record['thread_id']}")
    return record


def reconcile(access, record):
    """Look for an uncertain send by its exact Message-ID; never resubmit it."""
    query = urlencode({"q": "in:sent rfc822msgid:" + record["rfc_id"], "maxResults": 2})
    matches = api(GMAIL + "/messages?" + query, access=access).get("messages", [])
    if len(matches) == 1:
        found = matches[0]
        record.update(message_id=checked_id(found.get("id")), thread_id=checked_id(found.get("threadId")),
                      sent_at=record["prepared_at"], status="sent")
        return True
    return False


def reply_folder(record, message_id):
    return STATE / checked_id(record["id"]) / checked_id(message_id)


def save_reply(record, message_id, mail, received_at):
    folder = reply_folder(record, message_id)
    folder.mkdir(parents=True, exist_ok=True)
    part = mail.get_body(preferencelist=("plain", "html"))
    body, content_type = "", "text/plain"
    if part:
        contents = part.get_payload(decode=True) or b""
        try:
            body = contents.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            body = contents.decode("utf-8", errors="replace")
        content_type = part.get_content_type()
    atomic_write(folder / "body.txt", body, TMP)
    attachment_names = []
    for i, part in enumerate(mail.walk(), 1):
        if part.is_multipart() or (part.get_filename() is None and part.get_content_disposition() != "attachment"):
            continue
        filename = (part.get_filename() or "attachment.bin").replace("\\", "/").rsplit("/", 1)[-1]
        filename = re.sub(r"[^A-Za-z0-9 ._-]", "_", filename).strip(" .")[:100] or "attachment.bin"
        name = f"{i:03d}-{filename}"
        atomic_write(folder / name, part.get_payload(decode=True) or b"", TMP)
        attachment_names.append(name)
    atomic_write(folder / "reply.json", json.dumps({"received_at": received_at, "attachments": attachment_names,
                                                   "content_type": content_type}) + "\n", TMP)
    return len(attachment_names)


def saved_reply(record, message_id):
    folder = reply_folder(record, message_id)
    meta = json.loads((folder / "reply.json").read_text(encoding="utf-8"))
    if not all(safe_name(name) and (folder / name).is_file() for name in meta["attachments"]):
        raise MuseError("A saved reply attachment is missing. Leaving the Gmail thread alone.")
    body_path = folder / "body.txt"
    status, usage, cleanup, text = parse_reply(body_path.read_text(encoding="utf-8"), meta.get("content_type"))
    return dict(meta, status=status, usage=usage, owner_cleanup=cleanup, text=text, path=body_path)


def collect(access, tasks, record, mark_read=False):
    """Hold state_lock. Save exact-thread replies before changing Gmail labels."""
    muse_task = record.get("agent", "muse") == "muse"
    if record["status"] in {"sending", "unknown"}:
        checkpoint()
        if not reconcile(access, record):
            return 0
        save_ledger(tasks)
    thread_id = checked_id(record["thread_id"])
    url = f"{GMAIL}/threads/{thread_id}"
    checkpoint()
    messages = api(url + "?format=minimal", access=access).get("messages", [])
    new = 0
    for item in messages:
        checkpoint()
        message_id = checked_id(item["id"])
        labels = set(item.get("labelIds", []))
        if (message_id == record["message_id"] or labels & {"SENT", "DRAFT", "SPAM"}
                or (not muse_task and "TRASH" in labels)):
            continue
        if message_id not in record["replies"]:
            message = api(f"{GMAIL}/messages/{message_id}?format=raw", access=access)
            mail = BytesParser(policy=policy.default).parsebytes(unb64(message["raw"]))
            if parseaddr(mail.get("From", ""))[1].casefold() != record["to"].casefold():
                continue
            received = datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc).isoformat()
            count = save_reply(record, message_id, mail, received)
            if muse_task:
                reply = saved_reply(record, message_id)
                remember_usage(reply["usage"], received)
            record["replies"].append(message_id)
            record["status"] = "replied"
            save_ledger(tasks)
            new += 1
            print(f"Reply | task {record['id']} | message {message_id} | {received} | {count} attachment(s)")
        if mark_read and "UNREAD" in labels and "TRASH" not in labels:
            checkpoint()
            api(f"{GMAIL}/messages/{message_id}/modify", method="POST", access=access,
                payload={"removeLabelIds": ["UNREAD"]})
    if muse_task and record["replies"]:
        # Check legacy copies as well as new replies before moving an entire conversation.
        saved = [(saved_reply(record, mid), mid) for mid in record["replies"]]
        for reply, _ in saved:
            remember_usage(reply["usage"], reply["received_at"])
        latest, mid = max(saved, key=lambda entry: timestamp(entry[0]["received_at"]))
        known = set(record["replies"]) | {record["message_id"]}
        observed = {item["id"] for item in messages}
        record.update(latest_reply_id=mid, reply_status=latest["status"], owner_cleanup=latest["owner_cleanup"])
        save_ledger(tasks)
        if not observed or record["message_id"] not in observed or not observed <= known:
            record["cleanup_note"] = "Autarch Gmail thread left alone because it contains untracked messages."
        else:
            try:
                if not all("TRASH" in item.get("labelIds", []) for item in messages):
                    checkpoint()
                    api(url + "/trash", method="POST", access=access)
                    messages = api(url + "?format=minimal", access=access).get("messages", [])
                if ({item["id"] for item in messages} == observed
                        and all("TRASH" in item.get("labelIds", []) for item in messages)):
                    if new or not record.get("trashed_at"):
                        record["trashed_at"] = now().isoformat()
                    record.pop("cleanup_note", None)
                else:
                    record["cleanup_note"] = "Autarch Gmail Trash was not confirmed. Recheck with muse.py replies."
            except MuseError as exc:
                # A saved reply is a result even if Trash fails. Manual replies is safe to retry.
                record["cleanup_note"] = f"Autarch Gmail cleanup failed. {exc} Retry with muse.py replies."
        if "cleanup_note" in record:
            record.pop("trashed_at", None)
        save_ledger(tasks)
    return new


def replies(agent, mark_read):
    tasks = ledger()
    active = [t for t in agent_tasks(tasks, agent) if t["status"] in OPEN | {"replied"}
              and (agent != "muse" or not t.get("trashed_at")
                   or now() - timestamp(t["trashed_at"]) <= timedelta(days=30))]
    if not active:
        print(f"No tracked {agent.upper()} threads.")
        return
    checkpoint()
    access = access_token()
    new = 0
    for record in active:
        new += collect(access, tasks, record, mark_read)
        if record["status"] in {"sending", "unknown"}:
            print(f"{record['id']} | send still unconfirmed in Gmail Sent.")
        if note := record.get("cleanup_note"):
            print(f"{record['id']} | {note}")
    if not new:
        print(f"No new {agent.upper()} replies.")


def status(agent):
    opened = [t for t in agent_tasks(ledger(), agent) if t["status"] in OPEN]
    for record in opened:
        then = datetime.fromisoformat(record["sent_at"] or record["prepared_at"])
        minutes = max(0, int((now() - then).total_seconds() // 60))
        print(f"{record['id']} | {record['title']} | {record['status']} | {minutes // 60}h {minutes % 60}m")
    if not opened:
        print(f"No open {agent.upper()} tasks.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=AGENTS, default="muse")
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        item = sub.add_parser(name, help=help_text)
        item.add_argument("--agent", choices=AGENTS, default=argparse.SUPPRESS)
        return item

    add = command("send", "send one task from Autarch to the selected agent")
    add.add_argument("--title", required=True)
    add.add_argument("--file", required=True, help="UTF-8 Markdown brief")
    add.add_argument("--attach", action="append", default=[], help="file or folder, repeat for each")
    add.add_argument("--deadline")
    add.add_argument("--allow-paths", action="store_true", help="allow local path mentions, not secret files or text")
    command("replies", "save replies on the selected agent's tracked threads").add_argument("--mark-read", action="store_true")
    command("status", "show the selected agent's open tasks and their age")
    command("auth", "authorize the shared Gmail and per-file Drive access in Autarch's Edge").add_argument(
        "--auto-consent", action="store_true", help="click consent for the verified Autarch account")
    args = parser.parse_args()
    try:
        checkpoint()
        if args.command == "status":
            status(args.agent)
        else:
            with state_lock():
                if args.command == "auth":
                    authorize(args.auto_consent)
                elif args.command == "send":
                    send(args)
                else:
                    replies(args.agent, args.mark_read)
    except MuseError as exc:
        print(f"Muse: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, LookupError):
        print("Muse: invalid input, local state, or provider response. No request details printed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
