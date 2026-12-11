"""Autarch's Markdown knowledge base. SQLite is a disposable search index."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import combinations
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
AREAS = """youtube-shorts youtube-longform youtube-packaging youtube-channel-ops
video-production 3d-animation hooks-attention writing competitors gumroad pinterest
outreach sites-seo kdp marketplaces platform-rules worker-ops research-method reddit-forums""".split()
GLOBAL_AREAS = {"platform-rules", "writing", "worker-ops"}
PACK_LIMIT_BYTES = 14 * 1024
FINDING_CITATION = re.compile(r"\[(F[0-9]{4,}(?:\s*,\s*F[0-9]{4,})*)\]")
VENTURES = ("ai-youtube", "quote-kit", "puzzles", "kdp", "all")
SOURCE_TYPES = ("video", "channel", "article", "doc", "experiment", "owner-feedback")
STRENGTHS = ("anecdote", "several-sources", "our-data", "owner-judgement")
STATUSES = ("open", "adopted", "refuted", "superseded")
FOLDERS = {"finding": "findings", "source": "sources", "playbook": "playbooks", "style": "styles"}
LIMITS = {"playbook": 8, "style": 10, "finding": 4, "source": 12}
DATE_ALIASES = {"date published": "date_published", "date studied": "date_studied",
                "published": "date_published", "studied": "date_studied"}
NOTE_ID = r"[FS][0-9]{4,}"
TEMP_ID = r"[FS]-tmp-[0-9]+"
REF = re.compile(rf"\b(?:{NOTE_ID}|{TEMP_ID})\b")
H2 = re.compile(r"^ {0,3}##[ \t]+(.+?)[ \t]*#*[ \t]*$")
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
STYLE_PATH = re.compile(r"\b(?:kb/)?styles/([\w.-]+)\.md\b", re.I)
# Dec 10 real-KB calibration: keeps the 11-barge/lake-eruption restatement
# (F0179/F0411 scored 0.565 with F0179 replayed as active), without matching
# same-template Studio snapshots. The curated KB had one active finding flag
# (F0029/F0070, corroborated in the note bodies) at this cutoff.
DUPE_THRESHOLD = 0.52
SCHEMA_VERSION = 2
STOPWORDS = set("a an and are as at be by for from has have in is it its of on or so that the their them then they this to was were will with you your".split())
DUPE_STOPWORDS = STOPWORDS | set(
    "about after all also another any before both but can could did does during each get had here how into just "
    "like many may more most much must new now off one only other our out over per same see should some than "
    "these through too under use using very want what when where which while who why would yet".split())
AREA_TERMS = {
    "youtube-shorts": "shorts", "youtube-longform": "longform long-form",
    "youtube-packaging": "thumbnail thumbnails packaging", "youtube-channel-ops": "cadence monetization monetisation",
    "video-production": "editing rendering tts footage voiceover", "3d-animation": "blender animation",
    "hooks-attention": "hook hooks", "writing": "writing copywriting", "competitors": "competitor competitors rivals",
    "gumroad": "gumroad", "pinterest": "pinterest", "outreach": "outreach", "sites-seo": "seo",
    "kdp": "kdp", "marketplaces": "marketplace marketplaces",
    "platform-rules": "policy policies", "worker-ops": "workers worker", "research-method": "research",
    "reddit-forums": "reddit forum subreddit",
}
VENTURE_AREAS = {
    "ai-youtube": {"youtube-shorts", "youtube-longform", "youtube-packaging", "youtube-channel-ops",
                   "video-production", "hooks-attention", "3d-animation"},
    "quote-kit": {"gumroad"}, "puzzles": {"gumroad", "pinterest", "sites-seo"}, "kdp": {"kdp"},
}


def slug(value):
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", value).lower()
                  .encode("ascii", "ignore").decode()).strip("-")[:65].rstrip("-") or "note"


def words(value):
    return re.findall(r"[^\W_]+", value.casefold())


def one_line(value, limit=160):
    line = " ".join(value.split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def plain_scalar(raw):
    raw = raw.strip()
    if raw.startswith('"'):
        value, end = json.JSONDecoder().raw_decode(raw)
        if not isinstance(value, str) or (raw[end:].strip() and not raw[end:].lstrip().startswith("#")):
            raise ValueError("invalid quoted scalar")
        return value
    if raw.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", raw)
        if not match:
            raise ValueError("invalid quoted scalar")
        return match[1].replace("''", "'")
    return re.split(r"(?:^|\s+)#", raw, maxsplit=1)[0].strip()


def parse_value(raw):
    if raw.lstrip().startswith("["):
        match = re.fullmatch(r"\s*\[(.*)\]\s*(?:#.*)?", raw)
        if not match:
            raise ValueError("invalid inline list")
        values = match[1]
        # Lists in the KB schema contain slugs or IDs, not arbitrary YAML objects.
        return [plain_scalar(part) for part in values.split(",")] if values.strip() else []
    return plain_scalar(raw)


def parse_note(text):
    """Read the KB's flat frontmatter subset, not general-purpose YAML."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text, ["missing frontmatter"]
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        return {}, text, ["unclosed frontmatter"]
    fields, errors = {}, []
    block = None
    for line in lines[1:end]:
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r"\s*-\s+(.+)", line)
        match = re.fullmatch(r"([a-z][a-z0-9_ -]*):[ \t]*(.*)", line)
        try:
            if item and block:
                value = plain_scalar(item[1])
                if fields[block] == "":
                    fields[block] = []
                fields[block].append(value)
            elif match:
                key = DATE_ALIASES.get(match[1], match[1])
                if key in fields:
                    raise ValueError(f"duplicate key {key}")
                fields[key] = parse_value(match[2])
                block = key if fields[key] == "" else None
            else:
                raise ValueError("expected a field or list item")
        except ValueError as exc:
            errors.append(f"bad frontmatter ({exc})")
    return fields, "".join(lines[end + 1:]).lstrip("\n"), errors


def markdown_lines(text):
    """Yield lines outside fenced blocks with their original one-based line numbers."""
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        mark = FENCE.match(line)
        if fence:
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = None
            continue
        if mark:
            fence = mark[1]
        else:
            yield number, line


def sections(text, path):
    all_lines = text.splitlines()
    headings = [(n, m[1]) for n, line in markdown_lines(text) if (m := H2.match(line))]
    top = next((line[2:].strip() for _, line in markdown_lines(text) if line.startswith("# ")), path.stem)
    if not headings or headings[0][0] > 1:
        yield "", top, "\n".join(all_lines[:headings[0][0] - 1] if headings else all_lines)
    seen = set()
    for i, (n, title) in enumerate(headings):
        anchor = re.sub(r"[^\w -]", "", title.casefold()).replace(" ", "-")
        base, suffix = anchor, 0
        while anchor in seen:
            suffix += 1
            anchor = f"{base}-{suffix}"
        seen.add(anchor)
        end = headings[i + 1][0] - 1 if i + 1 < len(headings) else len(all_lines)
        yield f"#{anchor}" if anchor else f":{n}", title, "\n".join(all_lines[n - 1:end])


@dataclass
class Note:
    path: Path
    kind: str
    raw: str
    fields: dict
    body: str
    errors: list
    size: int

    @classmethod
    def read(cls, path, kind, raw=None, size=None):
        if raw is None:
            data = path.read_bytes()
            size, raw = len(data), data.decode("utf-8-sig")
        fields, body, errors = parse_note(raw)
        if kind in {"playbook", "style"} and errors == ["missing frontmatter"]:
            errors = []  # README also allows plain Markdown playbooks and style bibles.
        return cls(path, kind, raw, fields, body, errors, size)

    def scalar(self, key, default=""):
        value = self.fields.get(key, default)
        return value if isinstance(value, str) else default

    def items(self, key):
        value = self.fields.get(key)
        return value if isinstance(value, list) else []

    @property
    def id(self):
        return self.scalar("id")

    @property
    def title(self):
        return (self.scalar("claim") or self.scalar("title")
                or next((line[2:].strip() for _, line in markdown_lines(self.body) if line.startswith("# ")),
                        self.path.stem))

    @property
    def critical(self):
        return self.scalar("critical") == "true"

    @property
    def active(self):
        return self.scalar("status") in {"open", "adopted"} and not self.scalar("superseded_by")

    @property
    def importance(self):
        return int(self.scalar("importance")) if self.scalar("importance") in {"1", "2", "3"} else 0


def format_note(fields, body):
    lines = ["---"]
    for key, value in fields.items():
        if isinstance(value, list):
            value = "[" + ", ".join(value) + "]"
        elif value == "" or not re.fullmatch(r"[A-Za-z0-9_./-]+", value) or value in {"null", "~"}:
            value = json.dumps(value, ensure_ascii=False)
        lines.append(f"{key}: {value}")
    return "\n".join([*lines, "---", "", body.strip(), ""])


def valid_archive(value):
    prefix = "archive:Autarch-archive/"
    return (isinstance(value, str) and value.startswith(prefix)
            and all(part not in {"", ".", ".."} and not part.endswith((" ", "."))
                    and not re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                    for part in value[len(prefix):].split("/")))


def archive_hint(value):
    if not valid_archive(value):
        return ""
    argument = value if re.fullmatch(r"[\w:./-]+", value) else "'" + value.replace("'", "''") + "'"
    return f"archived at {value}, fetch with `python autarch/archive.py pull {argument}`, or re-pack from the URL with refpack.py"


def field_warnings(note):
    f, kind = note.fields, note.kind
    warnings = list(note.errors)
    required = {"finding": ("id", "claim", "areas", "venture", "evidence", "strength", "status", "date"),
                "source": ("id", "type", "title", "url", "creator", "date_published",
                           "date_studied", "venture", "raw")}.get(kind, ())
    for key in required:
        if key not in f or (not f[key] and key not in {"url", "creator", "date_published", "raw", "evidence"}):
            warnings.append(f"missing {key}")
    for key, allowed in {"venture": VENTURES, "strength": STRENGTHS, "status": STATUSES,
                         "type": SOURCE_TYPES, "critical": ("true", "false"),
                         "importance": ("1", "2", "3")}.items():
        if key in f and (kind in {"finding", "source"} or key in {"critical", "importance"}) and f[key] not in allowed:
            warnings.append(f"invalid {key}")
    for key in ("claim", "title", "url", "creator", "raw"):
        if key in f and not isinstance(f[key], str):
            warnings.append(f"{key} must be text")
    if kind == "source" and f.get("archive", "") != "" and not valid_archive(f["archive"]):
        warnings.append("archive must be an archive:Autarch-archive/<path> value")
    for key in ("date", "date_published", "date_studied"):
        if key in f and (key != "date_published" or f[key] != ""):
            value = note.scalar(key)
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                warnings.append(f"{key} must be a date (YYYY-MM-DD)")
    for key, pattern in {"areas": r"[a-z0-9][a-z0-9-]*", "evidence": r"S[0-9]{4,}",
                         "contradicts": r"F[0-9]{4,}", "tested_by": r"S[0-9]{4,}",
                         "related": r"F[0-9]{4,}"}.items():
        if key in f and (not isinstance(f[key], list) or any(not re.fullmatch(pattern, v) for v in f[key])):
            warnings.append(f"invalid {key} list")
    if "related" in f:
        if kind != "finding":
            warnings.append("related is only for findings")
        related = note.items("related")
        if note.id in related:
            warnings.append("related links to itself")
        if len(related) != len(set(related)):
            warnings.append("duplicate related id")
    for area in note.items("areas"):
        if area not in AREAS:
            warnings.append(f"unknown area {area}")
    supersession_prefix = "S" if kind == "source" else "F"
    if "superseded_by" in f and not re.fullmatch(supersession_prefix + r"[0-9]{4,}", note.scalar("superseded_by")):
        warnings.append("invalid superseded_by")
    if kind in {"finding", "source"}:
        prefix = "F" if kind == "finding" else "S"
        if not re.fullmatch(prefix + r"[0-9]{4,}", note.id):
            warnings.append("invalid id")
        elif not note.path.name.startswith(note.id + "-"):
            warnings.append("id does not match filename")
    if kind == "finding" and not note.items("evidence"):
        warnings.append("finding without evidence")
    if kind == "playbook":
        area = note.path.stem
        if area not in AREAS and not area.startswith("channel-"):
            warnings.append(f"unknown area {area}")
        in_rules = False
        for number, line in markdown_lines(note.body):
            if match := H2.match(line):
                in_rules = match[1].strip().casefold() == "rules"
            elif in_rules and re.match(r"^\s*(?:[-*+]|\d+[.)])\s+\S", line):
                if not re.search(r"\[F\d{4,}(?:\s*,\s*F\d{4,})*\]\s*$", line):
                    warnings.append(f"uncited rule (body line {number})")
    return warnings


class KB:
    def __init__(self, root=ROOT, *, state=None):
        self.root = Path(root).resolve()
        self.kb = self.root / "kb"
        self.state = Path(state) if state is not None else self.root / "autarch" / "state"

    def path(self, path):
        return path.relative_to(self.root).as_posix()

    def notes(self, *kinds):
        for kind in kinds or FOLDERS:
            for path in sorted((self.kb / FOLDERS[kind]).glob("*.md")):
                try:
                    yield Note.read(path, kind)
                except FileNotFoundError:
                    continue  # edited or moved by a curator after the directory listing
                except UnicodeError:
                    yield Note(path, kind, "", {}, "", ["not UTF-8"], path.stat().st_size)

    def files(self):
        for path in self.kb.rglob("*"):
            if (path.is_file() and not path.is_symlink() and not path.name.startswith(".")
                    and "__pycache__" not in path.parts):
                parts = path.relative_to(self.kb).parts
                if parts[0] == "packs":
                    continue  # Packs summarize the KB; don't recycle them as search evidence.
                kind = next((k for k, folder in FOLDERS.items() if folder == parts[0]), "legacy")
                yield path, kind
        for pattern in ("docs/research/*.md", "docs/LESSONS.md", "docs/WRITING.md",
                        "ventures/*/README.md", "ventures/ai-youtube/METHOD.md", "ventures/ai-youtube/PLAN-*.md"):
            for path in self.root.glob(pattern):
                if path.is_file() and not path.is_symlink():
                    yield path, "legacy"

    @contextmanager
    def db(self):
        self.state.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.state / "kb.sqlite", timeout=20)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def signature(stat):
        return stat.st_mtime_ns, stat.st_size

    def sync(self, db):
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            db.execute("DROP TABLE IF EXISTS search")
            db.execute("DROP TABLE IF EXISTS files")
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER)")
        db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
                   title, body, metadata, path UNINDEXED, location UNINDEXED, kind UNINDEXED,
                   areas UNINDEXED, id UNINDEXED, source_ids UNINDEXED, archive UNINDEXED)""")
        existing = {row["path"]: (row["mtime"], row["size"]) for row in db.execute("SELECT * FROM files")}
        for path, kind in self.files():
            rel = self.path(path)
            try:
                sig = self.signature(path.stat())
                if existing.get(rel) == sig:
                    existing.pop(rel)
                    continue
                # Don't bless a partial read with the signature of a newer file.
                for _ in range(3):
                    with path.open("rb") as handle:
                        sig = self.signature(os.fstat(handle.fileno()))
                        data = handle.read()
                    if sig == self.signature(path.stat()) and len(data) == sig[1]:
                        break
                else:
                    raise OSError(f"{rel} changed repeatedly while indexing")
            except FileNotFoundError:
                continue
            existing.pop(rel, None)
            db.execute("DELETE FROM search WHERE path = ?", (rel,))
            if b"\0" not in data:
                raw = data.decode("utf-8-sig", errors="replace")
                db.executemany("INSERT INTO search VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               self.entries(path, kind, raw, len(data)))
            db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)", (rel, *sig))
        for rel in existing:
            db.execute("DELETE FROM search WHERE path = ?", (rel,))
            db.execute("DELETE FROM files WHERE path = ?", (rel,))

    def entries(self, path, kind, raw, size):
        rel = self.path(path)
        if kind == "legacy":
            venture = path.relative_to(self.root).parts[1] if rel.startswith("ventures/") else None
            for anchor, title, body in sections(raw, path):
                areas = set(VENTURE_AREAS.get(venture, ()))
                tokens = set(words(f"{rel} {title} {body}"))
                areas.update(a for a, terms in AREA_TERMS.items() if tokens.intersection(words(terms)))
                yield title, body, rel, rel, rel + anchor, kind, ",".join(sorted(areas)), "", "", ""
        else:
            note = Note.read(path, kind, raw, size)
            areas = set(note.items("areas"))
            if kind == "playbook":
                areas.add(path.stem)
            metadata = "\n".join(f"{key}: {value}" for key, value in note.fields.items())
            source_ids = ",".join(note.items("evidence") + note.items("tested_by")) if kind == "finding" else ""
            archive = note.scalar("archive") if kind == "source" else ""
            yield note.title, note.body, metadata, rel, rel, kind, ",".join(sorted(areas)), note.id, source_ids, archive

    @staticmethod
    def matches(db, query="", *, areas=(), kind=None, limit=None, legacy_context=False):
        terms = list(dict.fromkeys(words(query)))[:60]
        clauses, args = [], []
        if terms:
            clauses.append("search MATCH ?")
            args.append(" OR ".join(f'"{term}"' for term in terms))
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        if areas:
            area_clause = " OR ".join("instr(',' || areas || ',', ?) > 0" for _ in areas)
            related = ""
            if kind in (None, "source"):
                evidence = {sid for row in db.execute(f"SELECT source_ids FROM search WHERE kind = 'finding' "
                                                       f"AND ({area_clause})", [f",{a}," for a in areas])
                            for sid in row[0].split(",") if sid}
                if evidence:
                    related = " OR (kind = 'source' AND id IN (SELECT value FROM json_each(?)))"
            clauses.append(f"({area_clause}{related})")
            args.extend(f",{area}," for area in areas)
            if related:
                args.append(json.dumps(sorted(evidence)))
        if legacy_context:
            clauses.append("path NOT LIKE 'kb/%'")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rank = "bm25(search, 6.0, 1.0, 2.0)" if terms else "0.0"
        snippet = "snippet(search, 1, '', '', ' … ', 24)" if terms else "substr(body, 1, 180)"
        sql = (f"SELECT *, {rank} AS score, {snippet} AS excerpt FROM search{where} "
               "ORDER BY score, path, rowid")
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return db.execute(sql, args).fetchall()

    def search(self, query, area=None, kind=None, limit=10):
        if not words(query):
            return []
        with self.db() as db:
            self.sync(db)
            return self.matches(db, query, areas=(area,) if area else (), kind=kind, limit=limit)

    def related(self, ids, limit=12):
        """Return direct neighbours, including backlinks, without crawling a second hop."""
        by_id = {note.id: note for note in self.notes("finding") if note.id}
        seeds = set(ids)
        if missing := seeds - by_id.keys():
            raise ValueError("unknown finding(s): " + ", ".join(sorted(missing)))
        links = defaultdict(set)
        for ident in seeds:
            for ref in by_id[ident].items("related"):
                if ref in by_id and ref not in seeds:
                    links[ref].add(ident)
        for ident, note in by_id.items():
            if ident not in seeds and (backlinks := seeds.intersection(note.items("related"))):
                links[ident].update(backlinks)
        ordered = sorted(links, key=lambda ident: (not by_id[ident].active, -len(links[ident]),
                                                     -by_id[ident].importance, ident))
        return [(by_id[ident], sorted(links[ident])) for ident in ordered[:limit]]

    @staticmethod
    def pack_critical(note, areas):
        tagged = set(note.items("areas"))
        return note.critical and (bool(tagged & areas) or
                                  (note.scalar("venture") == "all" and bool(tagged & GLOBAL_AREAS)))

    def read_pack(self, path, hints):
        """Validate the saved pack and supplement it in memory without counting against its file limit."""
        if not path.is_file() or path.is_symlink():
            raise ValueError("no pack file was written")
        with path.open("rb") as handle:
            data = handle.read(PACK_LIMIT_BYTES + 1)
        if len(data) > PACK_LIMIT_BYTES:
            raise ValueError("pack exceeds 14 KB")
        text = data.decode("utf-8-sig")
        lines = [line for _, line in markdown_lines(text)]
        cited = {ident for line in lines for group in FINDING_CITATION.findall(line)
                 for ident in csv_items(group)}
        if not cited:
            raise ValueError("pack contains no finding citations")
        area_line = re.match(r"^Areas:[ \t]*([^\r\n]*)", text)
        if not area_line:
            raise ValueError("pack is missing its first-line Areas declaration")
        areas = set(csv_items(area_line[1])) | set(hints)
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]*", area) for area in areas):
            raise ValueError("pack contains invalid area slugs")
        mentioned = {ident for line in lines for ident in REF.findall(line)}
        known, missing = set(), []
        for note in self.notes("finding"):
            known.add(note.id)
            if self.pack_critical(note, areas) and note.id not in mentioned:
                missing.append(f"- [{note.id}] ({note.scalar('status')}) — {one_line(note.title, 220)}")
        if cited - known:
            raise ValueError("pack cites unknown findings")
        if missing:
            text = text.rstrip() + "\n\n## Critical findings added from the KB\n\n" + "\n".join(missing) + "\n"
        return text, len(data)

    def context(self, areas, task="", budget_kb=40):
        areas = tuple(dict.fromkeys(areas))
        if not areas or any(not re.fullmatch(r"[a-z0-9][a-z0-9-]*", area) for area in areas):
            raise ValueError("provide one or more lowercase area slugs")
        wanted = set(areas)
        findings = [n for n in self.notes("finding") if n.active]
        critical = [n for n in findings if n.critical and (
            n.scalar("venture") == "all" or (wanted | GLOBAL_AREAS).intersection(n.items("areas")))]
        open_notes = [n for n in findings if not n.critical and n.scalar("status") == "open"
                      and wanted.intersection(n.items("areas"))]
        style_query = " ".join(term for term in words(task) if term not in STOPWORDS)
        with self.db() as db:
            self.sync(db)
            scores = ({row["path"]: row["score"] for row in self.matches(db, task, kind="finding")}
                      if words(task) else {})
            style_matches = self.matches(db, style_query, kind="style") if style_query else []
            legacy = self.matches(db, task, areas=areas, kind="legacy", limit=20, legacy_context=True)
            legacy_default = self.matches(db, areas=areas, kind="legacy", limit=10, legacy_context=True)
        def rank(n):
            return (-n.importance, scores.get(self.path(n.path), 0),
                    -(date.fromisoformat(n.scalar("date")).toordinal()
                      if valid_date(n.scalar("date")) else 0), n.id)
        output = Budget(int(budget_kb * 1024))
        shown = []
        for note in sorted(critical, key=rank):
            if output.add("Critical findings", self.finding_text(note, output.remaining())):
                shown.append(note)
        styles = {}
        for area in areas:
            # An explicit name is required even for channel playbooks mentioned by other notes.
            path = self.kb / "playbooks" / f"{area}.md"
            try:
                note = Note.read(path, "playbook")
            except FileNotFoundError:
                output.add("Playbooks", f"No playbook exists yet for {area}.")
                continue
            output.document("Playbooks", self.path(path), note.raw)
            declared = note.items("styles") + note.items("style_bibles")
            declared += [note.scalar("styles"), note.scalar("style_bibles"), note.scalar("style")]
            for name in [*STYLE_PATH.findall(note.raw), *filter(None, declared)]:
                name = re.sub(r"\.md$", "", name.replace("\\", "/").rsplit("/", 1)[-1], flags=re.I)
                if re.fullmatch(r"[\w.-]+", name) and name not in {".", ".."}:
                    styles[name.casefold()] = name
        named_styles = set(styles)
        if styles:
            for note in self.notes("style"):
                if note.path.stem.casefold() in styles:
                    output.document("Style bibles", self.path(note.path), note.raw)
                    styles.pop(note.path.stem.casefold())
            for name in styles.values():
                output.add("Style bibles", f"Named style bible not found: kb/styles/{name}.md")
        for note in sorted(open_notes, key=rank):
            if output.add("Open findings", self.finding_text(note, output.remaining())):
                shown.append(note)
        other_styles = [row for row in style_matches if Path(row["path"]).stem.casefold() not in named_styles]
        for row in other_styles[:3]:
            output.add("Technique notes to open",
                       f"- {row['location']} — {one_line(row['title'])}\n  {one_line(row['excerpt'])}")
        source_rank = {}
        for n in shown:
            for sid in n.items("evidence") + n.items("tested_by"):
                source_rank.setdefault(sid, len(source_rank))
        source_notes = [n for n in self.notes("source") if n.id in source_rank or wanted.intersection(n.items("areas"))]
        for note in sorted(source_notes, key=lambda n: (source_rank.get(n.id, len(source_rank)), n.id)):
            line = f"- {self.path(note.path)} — {one_line(note.title)}"
            if hint := archive_hint(note.scalar("archive")):
                line += f"\n  {hint}"
            output.add("Related sources and legacy sections", line)
        seen = set()
        for row in [*legacy, *legacy_default]:
            loc = row["location"]
            if loc not in seen:
                seen.add(loc)
                output.add("Related sources and legacy sections", f"- {loc} — {one_line(row['title'])}")
        return output.text()

    def finding_text(self, note, remaining):
        title = f"- {note.id} {note.title} ({self.path(note.path)})"
        details = one_line(note.body, 420)
        combined = title + (f"\n  {details}" if details else "")
        return combined if len(combined.encode("utf-8")) + 32 <= remaining else title

    @staticmethod
    def next_id(folder, prefix):
        numbers = [int(m[1]) for p in folder.glob(f"{prefix}*.md")
                   if (m := re.match(rf"{prefix}([0-9]{{4,}})-", p.name))]
        return max(numbers, default=0) + 1

    def create(self, kind, fields, body):
        folder = self.kb / FOLDERS[kind]
        folder.mkdir(parents=True, exist_ok=True)
        prefix = "F" if kind == "finding" else "S"
        name = slug(fields.get("claim") or fields["title"])
        # Lock across processes before scanning: two different slugs can otherwise
        # both successfully exclusive-create files with the same numeric ID.
        with self.db():
            number = self.next_id(folder, prefix)
            while True:
                ident = f"{prefix}{number:04d}"
                path = folder / f"{ident}-{name}.md"
                try:
                    self.exclusive_write(path, format_note({"id": ident, **fields}, body))
                except FileExistsError:
                    number += 1
                    continue
                return path

    @staticmethod
    def exclusive_write(path, content):
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            try:
                handle.write(content)
                handle.flush()
            except BaseException:
                handle.close()
                path.unlink(missing_ok=True)
                raise

    def scaffold(self, kind, name, title=None):
        template = (self.kb / "templates" / f"{kind}.md").read_text(encoding="utf-8")
        label = title or name
        if "\n" in label or "\r" in label:
            raise ValueError("title must fit on one line")
        path = self.kb / FOLDERS[kind] / f"{slug(name)}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.exclusive_write(path, template.replace("{{title}}", label))
        return path

    def import_inbox(self, folder):
        inbox = self.kb / "inbox"
        folder = Path(folder).resolve()
        if folder.parent != inbox or not folder.is_dir():
            raise ValueError("choose one folder directly inside kb/inbox")
        files = sorted(folder.iterdir())
        pending = {}
        for path in files:
            if path.suffix != ".md" or not path.is_file() or path.is_symlink():
                raise ValueError(f"unexpected inbox entry: {self.path(path)}")
            note = Note.read(path, "source" if path.name.startswith("S") else "finding")
            if note.errors or not re.fullmatch(TEMP_ID, note.id) or note.id in pending:
                raise ValueError(f"expected valid frontmatter and a unique temporary id in {self.path(path)}")
            note.kind = "source" if note.id.startswith("S") else "finding"
            pending[note.id] = note
        for note in pending.values():
            for ref in REF.findall(note.raw):
                if re.fullmatch(TEMP_ID, ref) and ref not in pending:
                    raise ValueError(f"{self.path(note.path)} references missing {ref}")
        made = []
        with self.db():
            mapping, destinations = {}, {}
            for prefix, kind in (("S", "source"), ("F", "finding")):
                dest = self.kb / FOLDERS[kind]
                dest.mkdir(parents=True, exist_ok=True)
                number = self.next_id(dest, prefix)
                for old in sorted((i for i in pending if i.startswith(prefix)), key=lambda i: int(i.rsplit("-", 1)[1])):
                    ident = f"{prefix}{number:04d}"
                    mapping[old] = ident
                    destinations[old] = dest / f"{ident}-{slug(pending[old].title)}.md"
                    number += 1
            rewritten = {}
            for old, dest in destinations.items():
                raw = REF.sub(lambda m: mapping.get(m[0], m[0]), pending[old].raw)
                note = Note.read(dest, pending[old].kind, raw, len(raw.encode("utf-8")))
                if warnings := field_warnings(note):
                    raise ValueError(f"{self.path(pending[old].path)}: {', '.join(warnings)}")
                rewritten[old] = raw
            try:
                for old, dest in destinations.items():
                    self.exclusive_write(dest, rewritten[old])
                    made.append(dest)
                if sorted(folder.iterdir()) != files or any(
                        n.path.read_bytes().decode("utf-8-sig") != n.raw for n in pending.values()):
                    raise ValueError("inbox changed during import")
            except BaseException:
                for path in made:
                    path.unlink(missing_ok=True)
                raise
            for path in files:
                path.unlink()
            folder.rmdir()
        return made

    def lint(self):
        notes = list(self.notes())
        known = {}
        report = LintReport()
        report.packs = sum(p.is_file() and not p.is_symlink() for p in (self.kb / "packs").glob("*.md"))
        owner_cutoff = (date.today() - timedelta(days=2)).isoformat()
        for path in sorted((self.kb / "inbox").glob("owner-*.md")):
            day = path.stem.removeprefix("owner-")
            if valid_date(day) and day < owner_cutoff and not path.is_symlink() and path.is_file():
                warning = f"{self.path(path)}: unprocessed owner feedback over 2 days old"
                report.stale_owner_inbox.append(warning)
                report.add(warning)
        for note in notes:
            if note.id and note.kind in {"finding", "source"}:
                if note.id in known:
                    report.add(f"{self.path(note.path)}: duplicate id {note.id}")
                known[note.id] = note
        for note in notes:
            loc = self.path(note.path)
            for warning in field_warnings(note):
                report.add(f"{loc}: {warning}")
            if note.size > LIMITS[note.kind] * 1024:
                report.add(f"{loc}: {note.size} bytes exceeds {LIMITS[note.kind]} KB")
            refs = set(REF.findall(note.body))
            for key in ("evidence", "contradicts", "tested_by"):
                refs.update(note.items(key))
            if target := note.scalar("superseded_by"):
                refs.add(target)
            for ref in sorted(refs):
                if ref not in known:
                    report.add(f"{loc}: unknown id {ref}")
            for ref in note.items("tested_by"):
                if ref in known and known[ref].scalar("type") != "experiment":
                    report.add(f"{loc}: tested_by {ref} is not an experiment source")
            for ref in sorted(set(note.items("related"))):
                if re.fullmatch(r"F[0-9]{4,}", ref) and (ref not in known or known[ref].kind != "finding"):
                    report.add(f"{loc}: unknown related finding {ref}")
            if note.id and (note.id == note.scalar("superseded_by") or note.id in note.items("contradicts")):
                report.add(f"{loc}: {note.kind} links to itself")
            when = note.scalar("date")
            if (note.kind == "finding" and note.active and note.scalar("status") == "open"
                    and valid_date(when) and date.fromisoformat(when) < date.today() - timedelta(days=7)):
                report.backlog.update(set(note.items("areas")) or {"(no area)"})
                report.add(f"{loc}: open over 7 days ({when})")
        for a, b in source_duplicate_pairs(n for n in notes if n.kind == "source"):
            report.source_duplicates += 1
            resolved = " (superseded source)" if a.scalar("superseded_by") or b.scalar("superseded_by") else ""
            report.add(f"Duplicate source URL: {a.id} / {b.id}{resolved} "
                       f"({one_line(a.title, 85)} / {one_line(b.title, 85)})")
        for a, b, score in duplicate_pairs([n for n in notes if n.kind == "finding" and n.active]):
            report.finding_duplicates += 1
            report.add(f"Likely duplicate findings [{score:.2f}]: {a.id} / {b.id} "
                       f"({one_line(a.title, 85)} / {one_line(b.title, 85)})")
        pairs = {tuple(sorted((n.id, ref))) for n in notes if n.kind == "finding" and n.active and n.id
                 for ref in n.items("contradicts") if ref != n.id and ref in known and known[ref].active}
        for a, b in sorted(pairs):
            report.contradictions += 1
            report.add(f"Unresolved contradiction: {a} / {b}")
        return report

    def index(self):
        notes = list(self.notes())
        findings = [n for n in notes if n.kind == "finding"]
        playbooks = {n.path.stem: n for n in notes if n.kind == "playbook"}
        sources = Counter(n.scalar("type") for n in notes if n.kind == "source")
        rows = ["# Knowledge base index", "", "Generated by python autarch/kb.py index.", "",
                "## Areas", "", "| Area | Playbook | Open | Adopted |", "| --- | --- | ---: | ---: |"]
        for area in [*AREAS, *sorted(playbooks.keys() - set(AREAS))]:
            counts = Counter(n.scalar("status") for n in findings if n.active and area in n.items("areas"))
            book = f"[{area}](playbooks/{playbooks[area].path.name})" if area in playbooks else "—"
            rows.append(f"| {area} | {book} | {counts['open']} | {counts['adopted']} |")
        rows.extend(["", "## Sources by type", ""])
        rows.extend(f"- {t}: {sources[t]}" for t in SOURCE_TYPES)
        if other := sum(n for t, n in sources.items() if t not in SOURCE_TYPES):
            rows.append(f"- unknown type: {other}")
        rows.extend(["", "## Style bibles", ""])
        styles = [n for n in notes if n.kind == "style"]
        rows.extend(f"- [{link_label(n.title)}](styles/{n.path.name.replace(' ', '%20')})" for n in styles)
        if not styles:
            rows.append("None yet.")
        rows.extend(["", "## Newest findings", ""])
        findings.sort(key=lambda n: (n.scalar("date"), int(n.id[1:]) if n.id[1:].isdigit() else 0), reverse=True)
        for note in findings[:15]:
            rows.append(f"- [{note.id or note.path.stem}](findings/{note.path.name}) "
                        f"{one_line(note.title, 260)} ({note.scalar('status')}, {note.scalar('date')})")
        if not findings:
            rows.append("None yet.")
        by_id = {n.id: n for n in findings if n.id}
        graph = []
        for ident, note in sorted(by_id.items()):
            targets = sorted((set(note.items("related")) & by_id.keys()) - {ident})
            if targets:
                links = ", ".join(f"[{ref}](findings/{by_id[ref].path.name})" for ref in targets)
                graph.append(f"- [{ident}](findings/{note.path.name}) → {links}")
        if graph:
            rows.extend(["", "## Related findings", "", *graph])
        path = self.kb / "INDEX.md"
        self.atomic_write(path, "\n".join(rows) + "\n")
        return path

    def unread(self, mark_read=False):
        path = self.state / "kb-digest.json"
        try:
            marker = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            marker = {"findings": {}}
        if not isinstance(marker, dict) or not isinstance(marker.get("findings"), dict):
            raise ValueError("invalid KB digest checkpoint")
        seen = marker["findings"]
        notes = list(self.notes("finding"))
        signatures = {self.path(n.path): hashlib.sha256(n.raw.encode("utf-8")).hexdigest() for n in notes}
        changed = [n for n in notes if seen.get(self.path(n.path)) != signatures[self.path(n.path)]]
        changed.sort(key=lambda n: (n.critical, n.scalar("date"), n.id), reverse=True)
        if mark_read:
            self.atomic_write(path, json.dumps({"findings": signatures}, indent=2) + "\n")
        return changed

    def atomic_write(self, path, contents):
        tmp = self.state / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=tmp,
                                             prefix="kb-", suffix=".tmp", delete=False)
        scratch = Path(handle.name)
        try:
            with handle:
                handle.write(contents)
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def link_label(value):
    return one_line(value).replace("[", r"\[").replace("]", r"\]")


YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


def normalized_url(value):
    try:
        url = urlsplit(value.strip())
        host, port = url.hostname, url.port
    except ValueError:
        return None
    if not host or url.scheme not in {"http", "https"}:
        return None
    path = url.path.rstrip("/")
    parts = path.split("/")
    video = None
    if host in {"youtu.be", "www.youtu.be"}:
        video = parts[1] if len(parts) == 2 else ""
    elif (host in {"youtube.com", "youtube-nocookie.com"}
          or host.endswith((".youtube.com", ".youtube-nocookie.com"))):
        if path == "/watch":
            video = parse_qs(url.query).get("v", [""])[0]
        elif len(parts) == 3 and parts[1] in {"shorts", "live", "embed", "v"}:
            video = parts[2]
    if video is not None:
        # In particular, never collapse different /watch URLs to one host/path.
        return ("youtube", video) if YOUTUBE_ID.fullmatch(video) else None
    default_port = 443 if url.scheme == "https" else 80
    return ("url", url.scheme, host, None if port == default_port else port, path)


def source_duplicate_pairs(notes):
    groups = defaultdict(list)
    for note in notes:
        if key := normalized_url(note.scalar("url")):
            groups[key].append(note)
    for group in groups.values():
        yield from combinations(group, 2)


def duplicate_tokens(text):
    # Remove note references and bare measurement values. The same experiment
    # can be reported in raw counts, as a ratio, or with a later snapshot.
    return {w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith(("ss", "is", "us")) else w
            for w in words(REF.sub("", text))
            if len(w) > 1 and not w.isdigit() and w not in DUPE_STOPWORDS}


def duplicate_pairs(notes):
    """Return candidate pairs in shared areas, with a lexical score in [0, 1]."""
    by_area = defaultdict(list)
    claims = [words(n.scalar("claim")) for n in notes]
    claim_terms = [duplicate_tokens(n.scalar("claim")) for n in notes]
    full_terms = [terms | duplicate_tokens(n.body) for terms, n in zip(claim_terms, notes)]
    frequency = Counter(term for terms in full_terms for term in terms)
    weights = {term: 1 + math.log((1 + len(notes)) / (1 + count)) for term, count in frequency.items()}

    def weight(terms):
        return math.fsum(weights[term] for term in terms)

    claim_weights = [weight(terms) for terms in claim_terms]
    full_weights = [weight(terms) for terms in full_terms]
    for i, note in enumerate(notes):
        for area in set(note.items("areas")):
            by_area[area].append(i)
    for i, j in sorted({pair for group in by_area.values() for pair in combinations(group, 2)}):
        if claims[i] and claims[i] == claims[j]:
            yield notes[i], notes[j], 1.0
            continue
        shared = claim_terms[i] & claim_terms[j]
        if len(shared) < 3:
            continue
        claim = 2 * weight(shared) / (claim_weights[i] + claim_weights[j])
        full = 2 * weight(full_terms[i] & full_terms[j]) / (full_weights[i] + full_weights[j])
        # The body may restate the other note's claim using different framing.
        # Require overlap in both directions so a throwaway mention is weaker.
        coverage = math.sqrt(
            (weight(claim_terms[i] & full_terms[j]) / claim_weights[i])
            * (weight(claim_terms[j] & full_terms[i]) / claim_weights[j]))
        score = max(0.55 * claim + 0.45 * full, 0.60 * coverage + 0.40 * full)
        if score >= DUPE_THRESHOLD:
            yield notes[i], notes[j], score


class LintReport:
    def __init__(self):
        self.warnings, self.backlog = [], Counter()
        self.stale_owner_inbox = []
        self.source_duplicates = self.finding_duplicates = self.contradictions = self.packs = 0

    def add(self, warning):
        self.warnings.append(warning)

    def summary(self):
        areas = ", ".join(f"{a} {n}" for a, n in sorted(self.backlog.items())) or "none"
        return (f"KB lint: {len(self.warnings)} warnings | open >7d by area: {areas} | "
                f"{self.source_duplicates} duplicate source pairs | "
                f"{self.finding_duplicates} likely duplicate finding pairs | "
                f"{self.contradictions} unresolved contradictions | "
                f"{self.packs} packs | {len(self.stale_owner_inbox)} stale owner inbox files")


class Budget:
    def __init__(self, limit):
        self.limit, self.used, self.parts, self.group = limit, 0, [], None

    def remaining(self):
        return self.limit - self.used

    def add(self, group, text):
        heading = "" if self.group == group else f"## {group}\n\n"
        part = f"{heading}{text.rstrip()}\n\n"
        size = len(part.encode("utf-8"))
        if size > self.remaining():
            return False
        self.parts.append(part)
        self.group, self.used = group, self.used + size
        return True

    def document(self, group, path, text):
        self.add(group, f"### {path}\n\n{text}") or self.add(group, f"- {path} — read in full (context budget).")

    def text(self):
        result = "".join(self.parts).rstrip()
        return result + "\n" if result else ""


def context(areas, task="", budget_kb=40, *, root=ROOT, state=None):
    """Return a UTF-8-size-bounded worker context without printing it."""
    if isinstance(areas, str):
        areas = [areas]
    return KB(root, state=state).context(areas, task, budget_kb)


def csv_items(value):
    return list(dict.fromkeys(piece.strip() for piece in value.split(",") if piece.strip()))


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="search notes and legacy sections by relevance")
    search.add_argument("words")
    search.add_argument("--area")
    search.add_argument("--type", choices=(*FOLDERS, "legacy"))
    search.add_argument("--limit", type=positive, default=10)
    related = commands.add_parser("related", help="list direct neighbours of selected findings")
    related.add_argument("ids", nargs="+")
    related.add_argument("--limit", type=positive, default=12)
    ctx = commands.add_parser("context", help="print what a worker needs before starting")
    ctx.add_argument("--area", action="append", required=True, help="repeat for multiple areas")
    ctx.add_argument("--task", default="", help="words used to rank findings and find technique notes")
    ctx.add_argument("--budget-kb", type=positive, default=40, help="maximum UTF-8 KiB (default 40)")
    critical = commands.add_parser("critical", help="list the librarian's required critical findings")
    critical.add_argument("--area", action="append", default=[], help="repeat for multiple areas")
    new = commands.add_parser("new", help="make a note or scaffold from a template")
    kinds = new.add_subparsers(dest="kind", required=True)
    finding = kinds.add_parser("finding", help="record a claim with its evidence")
    finding.add_argument("--claim", required=True)
    finding.add_argument("--areas", required=True, type=csv_items)
    finding.add_argument("--venture", required=True, choices=VENTURES)
    finding.add_argument("--evidence", required=True, type=csv_items)
    finding.add_argument("--strength", required=True, choices=STRENGTHS)
    finding.add_argument("--critical", action="store_true")
    finding.add_argument("--importance", choices=("1", "2", "3"))
    finding.add_argument("--contradicts", type=csv_items)
    finding.add_argument("--superseded-by")
    finding.add_argument("--tested-by", type=csv_items)
    finding.add_argument("--related", type=csv_items)
    finding.add_argument("--body-file", type=Path)
    source = kinds.add_parser("source", help="record a source or an experiment")
    source.add_argument("--type", required=True, choices=SOURCE_TYPES)
    source.add_argument("--title", required=True)
    source.add_argument("--url", default="", help="source URL, if there is one")
    source.add_argument("--creator", default="")
    source.add_argument("--date-published", default="")
    source.add_argument("--date-studied", default=None, help="defaults to today")
    source.add_argument("--raw", default="", help="path to local raw material")
    source.add_argument("--archive", help="remote path for archived raw material")
    source.add_argument("--superseded-by", help="replacement source ID")
    source.add_argument("--venture", default="all", choices=VENTURES)
    source.add_argument("--body-file", type=Path)
    for kind in ("style", "playbook"):
        p = kinds.add_parser(kind, help=f"make a {kind} from its template")
        p.add_argument("name", nargs="?", help="filename slug")
        p.add_argument("--area" if kind == "playbook" else "--channel", dest="named")
        p.add_argument("--title")
    importer = commands.add_parser("import", help="resolve temporary IDs and file one inbox folder")
    importer.add_argument("folder", type=Path)
    lint = commands.add_parser("lint", help="check note metadata and curation backlog (warnings only)")
    lint.add_argument("--summary", action="store_true", help="print only the counts")
    commands.add_parser("index", help="regenerate kb/INDEX.md")
    digest = commands.add_parser("digest", help="list findings new or changed since the last mark")
    digest.add_argument("--mark-read", action="store_true", help="mark this snapshot read")
    sleep = commands.add_parser("sleep", help="start a detached consolidation for changed notes")
    sleep.add_argument("--pool", choices=("auto", "codex", "zen"), default="auto")
    receipt = commands.add_parser("sleep-record", help="record completion from the active sleep worker")
    receipt.add_argument("run_id")
    receipt.add_argument("--edited", nargs="+", default=[])
    return ap


def main(argv=None):
    ap = parser()
    args = ap.parse_args(argv)
    kb = KB()
    try:
        if args.command == "search":
            for row in kb.search(args.words, args.area, args.type, args.limit):
                ident = f"{row['id']} " if row["id"] else ""
                print(f"{ident}{row['location']} — {one_line(row['title'], 220)}")
                if hint := archive_hint(row["archive"]):
                    print(f"  {hint}")
                if excerpt := one_line(row["excerpt"] or row["body"]):
                    print(f"  {excerpt}")
        elif args.command == "context":
            sys.stdout.write(kb.context(args.area, args.task, args.budget_kb))
        elif args.command == "related":
            neighbours = kb.related(args.ids, args.limit)
            for note, seeds in neighbours:
                print(f"{note.id} {kb.path(note.path)} ({note.scalar('status')}, linked to {', '.join(seeds)})"
                      f" — {one_line(note.title, 220)}")
            if not neighbours:
                print("No related findings.")
        elif args.command in {"sleep", "sleep-record"}:
            import kb_sleep

            if args.command == "sleep":
                import worker

                print(kb_sleep.launch(kb.root, kb.state, worker._config().get("kb_sleep") or {},
                                      force=True, pool=args.pool))
            else:
                kb_sleep.record(kb.root, kb.state, args.run_id, args.edited)
                print("KB sleep receipt recorded. The worker must still finish successfully.")
        elif args.command == "critical":
            areas = set(args.area)
            for note in kb.notes("finding"):
                if kb.pack_critical(note, areas):
                    print(f"{note.id} {kb.path(note.path)} ({note.scalar('status')}) — {one_line(note.title)}")
        elif args.command == "lint":
            report = kb.lint()
            if not args.summary:
                for warning in report.warnings:
                    print(warning)
                if report.finding_duplicates:
                    print(f"Finding duplicate heuristic: same area, weighted claim/body overlap ≥ {DUPE_THRESHOLD} "
                          "with at least 3 shared claim tokens, or identical normalized claims.")
            print(report.summary())
        elif args.command == "index":
            print(kb.path(kb.index()))
        elif args.command == "digest":
            changed = kb.unread(args.mark_read)
            for note in changed:
                flag = "CRITICAL " if note.critical else ""
                print(f"{flag}{note.id} {kb.path(note.path)} — {one_line(note.title)}")
            if not changed:
                print("No unread KB findings.")
        elif args.command == "import":
            for path in kb.import_inbox(args.folder):
                print(kb.path(path))
        elif args.kind in {"style", "playbook"}:
            name = args.named or args.name or args.title
            if not name:
                raise ValueError("provide the note name")
            print(kb.path(kb.scaffold(args.kind, name, args.title)))
        else:
            if args.kind == "finding":
                fields = {k: getattr(args, k) for k in ("claim", "areas", "venture", "evidence", "strength")}
                fields.update(status="superseded" if args.superseded_by else "open", date=date.today().isoformat())
                if args.critical:
                    fields["critical"] = "true"
                fields.update({k: getattr(args, k) for k in
                               ("importance", "contradicts", "superseded_by", "tested_by", "related")
                               if getattr(args, k) is not None})
            else:
                fields = {k: getattr(args, k) for k in ("type", "title", "url", "creator", "date_published",
                                                         "date_studied", "venture", "raw")}
                fields["date_studied"] = fields["date_studied"] or date.today().isoformat()
                if args.archive is not None:
                    fields["archive"] = args.archive
                if args.superseded_by is not None:
                    fields["superseded_by"] = args.superseded_by
            prefix = "F" if args.kind == "finding" else "S"
            if not str(fields.get("claim") or fields.get("title") or "").strip():
                raise ValueError("claim or title must not be blank")
            if any("\n" in v or "\r" in v for v in fields.values() if isinstance(v, str)):
                raise ValueError("frontmatter fields must fit on one line")
            body = args.body_file.read_text(encoding="utf-8-sig") if args.body_file else ""
            raw = format_note({"id": prefix + "0000", **fields}, body)
            sample = Note.read(Path(prefix + "0000-note.md"), args.kind, raw, len(raw.encode("utf-8")))
            if warnings := field_warnings(sample):
                raise ValueError(", ".join(warnings))
            print(kb.path(kb.create(args.kind, fields, body)))
    except (OSError, sqlite3.Error, ValueError) as exc:
        if args.command == "lint":
            print(f"KB lint: could not finish ({exc})")
            return 0
        print(f"kb: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace", newline="\n")
    raise SystemExit(main())
