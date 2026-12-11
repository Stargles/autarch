"""Record and check release decisions from the repository root.

  python autarch/release.py verdict ARTIFACT --critic-report REPORT --result PASS --reference URL
  python autarch/release.py check ARTIFACT
  python autarch/release.py override ARTIFACT --approval ID --reason "..." --finding "..."

Repeat --reference for each comparison and --finding for each open issue. The critic run ID
defaults to AUTARCH_RUN_ID. Set --critic-run-id for a report from outside the current worker.

A direct owner message must start with "Override release <SHA-256>". An approved decision can
instead put that line in the approval request. In both cases the owner reply must be in the
runner's local inbox. The override records the issues from the verdict and any --finding entries.
Use the digest shown by check for the exact file or folder being released.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path

from state_io import atomic_write

STATE = Path(__file__).resolve().parent / "state"
RESULTS = ("PASS", "FAIL", "CANNOT_JUDGE")
APPROVED_REPLY = "[the runner recorded this as approved and closed the post] "


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def artifact_hash(path: Path) -> str:
    mode = path.stat().st_mode
    if stat.S_ISREG(mode):
        return file_hash(path)
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Expected a file or folder: {path}")

    # Include relative names, entry types and empty directories. Never follow directory links.
    def entries(folder: Path):
        for entry in sorted(folder.iterdir(), key=lambda item: item.name):
            info = entry.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT):
                raise ValueError(f"Folder artifacts cannot contain links: {entry}")
            relative = entry.relative_to(path).as_posix()
            if stat.S_ISDIR(info.st_mode):
                yield ["directory", relative]
                yield from entries(entry)
            elif stat.S_ISREG(info.st_mode):
                yield ["file", relative, file_hash(entry)]
            else:
                raise ValueError(f"Expected a regular file: {entry}")

    digest = hashlib.sha256(b"autarch-release-folder-v1\n")
    for entry in entries(path):
        digest.update(json.dumps(entry, ensure_ascii=True).encode("ascii") + b"\n")
    return digest.hexdigest()


class Decision:
    def __init__(self, artifact: Path):
        self.artifact = artifact.resolve(strict=True)
        self.path_key = os.path.normcase(str(self.artifact))
        ledger = (STATE / "release").resolve()
        if ledger.is_relative_to(self.artifact):
            raise ValueError("Choose an artifact that does not contain the release ledger.")
        self.sha256 = artifact_hash(self.artifact)
        key = os.fsencode(self.path_key) + b"\0" + self.sha256.encode("ascii")
        self.receipt_base = ledger / hashlib.sha256(key).hexdigest()

    def receipt(self, kind: str) -> Path:
        return self.receipt_base.with_suffix(f".{kind}.json")

    def read(self, kind: str) -> dict:
        path = self.receipt(kind)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if (not isinstance(record, dict) or not isinstance(record.get("artifact"), str)
                or os.path.normcase(record["artifact"]) != self.path_key
                or record.get("sha256") != self.sha256):
            raise ValueError(f"Invalid release receipt: {path}")
        return record

    def write(self, kind: str, **fields) -> Path:
        record = dict(artifact=str(self.artifact), sha256=self.sha256,
                      date=datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields)
        path = self.receipt(kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n", STATE / "tmp")
        return path


def check(artifact: Path) -> tuple[bool, str]:
    """Return the release status and the message shared by the CLI and worker."""
    try:
        decision = Decision(artifact)
        label = f"{decision.artifact} (SHA-256 {decision.sha256})"
        verdict = decision.read("verdict")
        if verdict:
            required = ("id", "critic_report", "critic_run_id", "references", "date")
            if verdict.get("result") not in RESULTS or not all(verdict.get(key) for key in required):
                raise ValueError("Invalid critic verdict.")
        if verdict.get("result") == "PASS":
            return True, f"PASS release gate for {label}."
        override = decision.read("override")
        if (override.get("approval") and override.get("reason") and override.get("open_findings")
                and override.get("owner_message_id") and "verdict_id" in override
                and override["verdict_id"] == verdict.get("id")):
            return True, f"WARNING: owner override {override['approval']} clears the release gate for {label}."
        if verdict:
            return False, f"{label} has a {verdict['result']} verdict. See {verdict['critic_report']}."
        return False, f"No critic verdict for {label}. Review these exact bytes before release."
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return False, f"Cannot check release for {artifact}: {exc}"


def records(filename: str):
    try:
        with (STATE / filename).open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)
    except FileNotFoundError:
        return


def owner_message(approval: str, sha256: str) -> str:
    command = re.compile(rf"^[ \t]*override release {sha256}[ \t]*\r?$", re.I | re.M)
    approved = any(
        row.get("id") == approval and row.get("state") == "approved"
        and command.search(row.get("text", ""))
        for row in records("approvals.jsonl")
    )
    for row in records("inbox.jsonl"):
        body = row.get("text", "")
        if row.get("id") == approval and command.match(body):
            return row["id"]
        if approved and row.get("channel") == f"approval {approval}" and body.startswith(APPROVED_REPLY):
            return row["id"]
    raise ValueError("Expected a recorded owner override for this SHA-256. See release.py --help.")


def nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("value must not be blank")
    return value.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    verdict = commands.add_parser("verdict", help="record a critic verdict for the current bytes")
    verdict.add_argument("--critic-report", required=True, type=Path)
    verdict.add_argument("--critic-run-id", type=nonblank, default=os.environ.get("AUTARCH_RUN_ID"))
    verdict.add_argument("--result", required=True, choices=RESULTS)
    verdict.add_argument("--reference", action="append", required=True, type=nonblank)
    commands.add_parser("check", help="check whether the current bytes may be released")
    override = commands.add_parser("override", help="record an explicit owner decision")
    override.add_argument("--approval", required=True, type=nonblank)
    override.add_argument("--reason", required=True, type=nonblank)
    for command in (verdict, override):
        command.add_argument("--finding", action="append", default=[], type=nonblank)
    for command in commands.choices.values():
        command.add_argument("artifact", type=Path)
    args = parser.parse_args(argv)

    if args.command == "check":
        ok, message = check(args.artifact)
        print(message)
        return 0 if ok else 1

    try:
        if args.command == "verdict":
            report = args.critic_report.resolve(strict=True)
            if not report.is_file():
                raise ValueError(f"Expected a critic report file: {report}")
            if not args.critic_run_id:
                raise ValueError("Provide --critic-run-id or run verdict from the critic worker.")
            receipt = Decision(args.artifact).write(
                "verdict", id=uuid.uuid4().hex, critic_report=str(report),
                critic_run_id=args.critic_run_id, result=args.result,
                references=args.reference, open_findings=args.finding,
            )
        else:
            decision = Decision(args.artifact)
            current = decision.read("verdict")
            findings = list(dict.fromkeys(current.get("open_findings", []) + args.finding))
            if not current:
                findings.insert(0, "No critic verdict for this SHA-256.")
            if not findings:
                raise ValueError("List the open findings with --finding.")
            message_id = owner_message(args.approval, decision.sha256)
            receipt = decision.write("override", approval=args.approval, owner_message_id=message_id,
                                     reason=args.reason, open_findings=findings, verdict_id=current.get("id"))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Release {args.command} refused: {exc}")
        return 1
    print(f"Recorded release {args.command} at {receipt}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
