"""SHA-256 artifact inventory and verification.

Hashes detect post-hoc modification or loss of evidence files. They do not, on
their own, prove that the recorded commands were actually executed.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
_CHUNK = 1024 * 1024


class EvidencePathError(ValueError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relpath(root: Path, rel: str | Path) -> Path:
    """Resolve a relative evidence path, rejecting anything escaping ``root``."""
    rel_str = str(rel).replace("\\", "/")
    pure = PurePosixPath(rel_str)
    if not rel_str or rel_str.startswith("/") or pure.is_absolute() or (len(rel_str) > 1 and rel_str[1] == ":"):
        raise EvidencePathError(f"evidence path must be relative: {rel!r}")
    if any(part in ("..", "") for part in rel_str.split("/")) or "\x00" in rel_str:
        raise EvidencePathError(f"invalid evidence path: {rel!r}")
    root_resolved = Path(root).resolve()
    target = (root_resolved / Path(*pure.parts)).resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise EvidencePathError(f"evidence path escapes evidence directory: {rel!r}")
    return target


def _inventory(root: Path) -> dict[str, Path]:
    root = Path(root).resolve()
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == MANIFEST_NAME:
            continue
        if path.is_symlink():
            raise EvidencePathError(f"symlinks are not allowed in evidence: {rel}")
        if path.is_file():
            safe_relpath(root, rel)
            files[rel] = path
    return files


def build_manifest(root: Path) -> dict:
    files = _inventory(root)
    return {
        "manifest_version": MANIFEST_VERSION,
        "algorithm": "sha256",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "note": "Hashes detect modification or loss of evidence; they do not prove execution authenticity.",
        "files": [
            {"path": rel, "size": p.stat().st_size, "sha256": sha256_file(p)}
            for rel, p in files.items()
        ],
    }


def write_manifest(root: Path) -> Path:
    manifest = build_manifest(root)
    out = Path(root) / MANIFEST_NAME
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return out


@dataclass
class ManifestVerification:
    ok: bool
    checked: int = 0
    missing: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return dict(self.__dict__)


def verify_manifest(root: Path) -> ManifestVerification:
    root = Path(root)
    result = ManifestVerification(ok=False)
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = manifest["files"]
        if manifest.get("algorithm") != "sha256" or not isinstance(entries, list):
            raise ValueError("unsupported manifest format")
    except FileNotFoundError:
        result.invalid.append(f"{MANIFEST_NAME}: not found")
        return result
    except (ValueError, KeyError, TypeError) as exc:
        result.invalid.append(f"{MANIFEST_NAME}: {exc}")
        return result

    listed: set[str] = set()
    for entry in entries:
        try:
            rel, size, digest = entry["path"], entry["size"], entry["sha256"]
            if rel == MANIFEST_NAME:
                raise EvidencePathError("manifest must not list itself")
            if rel in listed:
                raise EvidencePathError(f"duplicate entry: {rel}")
            target = safe_relpath(root, rel)
        except (EvidencePathError, KeyError, TypeError) as exc:
            result.invalid.append(str(exc))
            continue
        listed.add(rel)
        result.checked += 1
        if not target.is_file() or target.is_symlink():
            result.missing.append(rel)
        elif target.stat().st_size != size or sha256_file(target) != digest:
            result.modified.append(rel)

    try:
        present = set(_inventory(root))
    except EvidencePathError as exc:
        result.invalid.append(str(exc))
        present = set()
    result.unexpected = sorted(present - listed)
    result.ok = not (result.missing or result.modified or result.unexpected or result.invalid) and result.checked > 0
    return result
