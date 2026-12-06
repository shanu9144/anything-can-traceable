"""Read-only access to files of an exact git commit (never the working tree)."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..config import is_full_sha
from ..execution import run_command


class GitSourceError(RuntimeError):
    pass


@dataclass(frozen=True)
class TreeEntry:
    path: str
    blob: str
    size: int


def resolve_commit(repo: Path, ref: str) -> str:
    rec = run_command(["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"], timeout=60)
    sha = rec.stdout.strip()
    if not rec.ok or not is_full_sha(sha):
        raise GitSourceError(f"cannot resolve {ref!r} in {repo}: {rec.error or rec.stderr.strip()}")
    return sha


class CommitSnapshot:
    """All file content comes from `git cat-file` on the commit's blobs."""

    def __init__(self, repo: Path, commit: str):
        if not is_full_sha(commit):
            raise GitSourceError(f"commit must be a full SHA: {commit!r}")
        self.repo = Path(repo)
        self.commit = resolve_commit(self.repo, commit)
        self._entries: dict[str, TreeEntry] | None = None
        self._cache: dict[str, bytes] = {}

    def entries(self) -> dict[str, TreeEntry]:
        if self._entries is None:
            rec = run_command(["git", "-C", str(self.repo), "ls-tree", "-r", "-z", "--long", "--full-tree",
                               self.commit], timeout=120)
            if not rec.ok:
                raise GitSourceError(f"git ls-tree failed: {rec.stderr.strip()}")
            entries = {}
            for item in rec.stdout.split("\0"):
                if not item:
                    continue
                meta, path = item.split("\t", 1)
                mode, kind, blob, size = meta.split()
                # Submodules (commit) and symlinks (120000) are not regular file content.
                if kind == "blob" and mode in ("100644", "100755"):
                    entries[path] = TreeEntry(path, blob, int(size))
            self._entries = dict(sorted(entries.items()))
        return self._entries

    def read_many(self, paths: list[str]) -> dict[str, bytes]:
        """Batch-read blobs; raw bytes are required for exact hashes, so this streams git output directly."""
        missing = [p for p in paths if p not in self._cache]
        entries = self.entries()
        for p in missing:
            if p not in entries:
                raise GitSourceError(f"{p} is not a regular file in {self.commit}")
        if missing:
            request = "".join(f"{entries[p].blob}\n" for p in missing).encode()
            proc = subprocess.run(["git", "-C", str(self.repo), "cat-file", "--batch"], input=request,
                                  capture_output=True, timeout=300, check=False)
            if proc.returncode != 0:
                raise GitSourceError(f"git cat-file failed: {proc.stderr.decode(errors='replace')}")
            out, pos = proc.stdout, 0
            for p in missing:
                header_end = out.index(b"\n", pos)
                oid, kind, size = out[pos:header_end].decode().split()
                if oid != entries[p].blob or kind != "blob":
                    raise GitSourceError(f"unexpected cat-file header for {p}: {oid} {kind}")
                start = header_end + 1
                self._cache[p] = out[start:start + int(size)]
                pos = start + int(size) + 1
        return {p: self._cache[p] for p in paths}

    def read(self, path: str) -> bytes:
        return self.read_many([path])[path]

    def text(self, path: str) -> str:
        return self.read(path).decode("utf-8")

    def lines(self, path: str, start: int, end: int) -> str:
        """1-based inclusive line range, verbatim."""
        lines = self.text(path).splitlines(keepends=True)
        if not (1 <= start <= end <= len(lines)):
            raise GitSourceError(f"line range {start}-{end} outside {path} ({len(lines)} lines)")
        return "".join(lines[start - 1:end])


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def line_count(data: bytes) -> int:
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def validate_repo_path(path: str) -> str:
    """Reject absolute, traversing or malformed repository-relative paths."""
    if not path or "\\" in path or "\0" in path:
        raise ValueError(f"invalid repository path {path!r}")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in ("..", ".", "") for part in path.split("/")):
        raise ValueError(f"invalid repository path {path!r}")
    return path
