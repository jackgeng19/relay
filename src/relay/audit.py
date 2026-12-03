"""Tamper-evident audit log.

Every tool call the agent attempts (allowed, denied, approved or rejected) is appended as one
JSON line. Each entry stores the SHA-256 of the previous entry, so editing or deleting any line
breaks the chain from that point on, and `relay audit verify` reports where.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
from pathlib import Path

GENESIS = "0" * 64


def _digest(prev: str, body: dict) -> str:
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev + canon).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self.entries: list[dict] = []
        self._lock = threading.Lock()
        self._last = GENESIS
        if self.path and self.path.exists():
            for line in self.path.read_text().splitlines():
                if line.strip():
                    self.entries.append(json.loads(line))
            if self.entries:
                self._last = self.entries[-1]["hash"]

    def append(self, **event) -> dict:
        with self._lock:
            body = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"), **event}
            entry = {**body, "prev_hash": self._last, "hash": _digest(self._last, body)}
            self._last = entry["hash"]
            self.entries.append(entry)
            if self.path:
                with self.path.open("a") as f:
                    f.write(json.dumps(entry, default=str) + "\n")
            return entry

    def for_session(self, session_id: str) -> list[dict]:
        return [e for e in self.entries if e.get("session_id") == session_id]


def verify_chain(entries: list[dict]) -> tuple[bool, int | None]:
    """(ok, index of the first bad entry)."""
    prev = GENESIS
    for i, e in enumerate(entries):
        body = {k: v for k, v in e.items() if k not in ("prev_hash", "hash")}
        if e.get("prev_hash") != prev or e.get("hash") != _digest(prev, body):
            return False, i
        prev = e["hash"]
    return True, None


def verify_file(path: str | Path) -> tuple[bool, int | None, int]:
    entries = [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]
    ok, bad = verify_chain(entries)
    return ok, bad, len(entries)
