"""Run directory recorder: unique run dirs, JSON artifacts and an event log."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .manifest import safe_relpath, write_manifest


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)


class RunRecorder:
    def __init__(self, runs_dir: Path, run_id: str | None = None):
        self.run_id = run_id or new_run_id()
        self.root = Path(runs_dir).resolve() / self.run_id
        # exist_ok=False guarantees each verification gets a fresh directory.
        self.root.mkdir(parents=True, exist_ok=False)
        self._finalized = False

    def path(self, rel: str) -> Path:
        target = safe_relpath(self.root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _check_open(self) -> None:
        if self._finalized:
            raise RuntimeError("run is finalized; evidence is frozen")

    def write_text(self, rel: str, text: str) -> Path:
        self._check_open()
        target = self.path(rel)
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    def write_bytes(self, rel: str, data: bytes) -> Path:
        self._check_open()
        target = self.path(rel)
        target.write_bytes(data)
        return target

    def write_json(self, rel: str, data: Any) -> Path:
        return self.write_text(rel, json.dumps(data, indent=2, sort_keys=False, default=str) + "\n")

    def event(self, kind: str, **data: Any) -> None:
        self._check_open()
        record = {"ts": datetime.now(timezone.utc).isoformat(), "event": kind, **data}
        with open(self.path("events.jsonl"), "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, default=str) + "\n")

    def finalize(self) -> Path:
        self._check_open()
        self.event("run_finalized")
        self._finalized = True
        return write_manifest(self.root)
