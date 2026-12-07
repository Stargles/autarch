"""Atomic state updates that tolerate brief Windows sharing violations."""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

RETRY_DELAYS = (0.05, 0.10, 0.15, 0.25, 0.35, 0.50, 0.60)


def atomic_write(path: Path, data: str | bytes, scratch: Path) -> None:
    scratch.mkdir(parents=True, exist_ok=True)
    tmp = scratch / f"{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        if isinstance(data, str):
            tmp.write_text(data, encoding="utf-8")
        else:
            tmp.write_bytes(data)
        for delay in RETRY_DELAYS:
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(delay)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
