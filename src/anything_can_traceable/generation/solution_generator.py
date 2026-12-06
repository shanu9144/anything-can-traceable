"""Independent reference-implementation generation via bounded edit operations in a temporary git worktree."""

from __future__ import annotations

import ast
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..execution import redact, run_command
from ..intelligence.gitsource import validate_repo_path
from ..llm import prompts
from ..llm.schemas import EDITS_SCHEMA
from ..packaging.integrity import PROTECTED_PATCH_PATHS
from .models import sha256_json

ALLOWED_PATH_RE = re.compile(r"src/click/[A-Za-z_][A-Za-z0-9_/]*\.py")


class EditError(ValueError):
    pass


@dataclass
class Workspace:
    """Detached git worktree at the baseline SHA; removed on close. The source clone's files are never touched."""
    repo: Path
    sha: str
    path: Path
    changed: list[str] = field(default_factory=list)

    @classmethod
    def create(cls, repo: Path, sha: str, path: Path) -> "Workspace":
        if path.exists():
            raise EditError(f"workspace {path} already exists")
        rec = run_command(["git", "-C", str(repo), "worktree", "add", "--detach", str(path), sha], timeout=300)
        if not rec.ok:
            raise EditError(f"git worktree add failed: {rec.stderr.strip()}")
        return cls(repo, sha, path)

    def close(self) -> None:
        run_command(["git", "-C", str(self.repo), "worktree", "remove", "--force", str(self.path)], timeout=300)
        if self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)
        run_command(["git", "-C", str(self.repo), "worktree", "prune"], timeout=120)

    def _target(self, rel: str) -> Path:
        validate_repo_path(rel)
        if not ALLOWED_PATH_RE.fullmatch(rel) or PROTECTED_PATCH_PATHS.search(rel):
            raise EditError(f"edit outside permitted scope: {rel}")
        target = (self.path / rel).resolve()
        root = self.path.resolve()
        if root not in target.parents:
            raise EditError(f"path escapes workspace: {rel}")
        for parent in [target, *target.parents]:
            if parent == root:
                break
            if parent.is_symlink():
                raise EditError(f"symlink in path: {rel}")
        return target

    def apply(self, edits: list[dict]) -> None:
        pending: dict[Path, str] = {}
        for i, edit in enumerate(edits):
            target = self._target(edit["path"])
            if edit["operation"] == "create":
                if target.exists() or target in pending:
                    raise EditError(f"edit {i}: {edit['path']} already exists; use replace")
                if "content" not in edit:
                    raise EditError(f"edit {i}: create requires content")
                pending[target] = edit["content"]
                continue
            current = pending.get(target)
            if current is None:
                if not target.is_file():
                    raise EditError(f"edit {i}: {edit['path']} does not exist")
                current = target.read_text(encoding="utf-8")
            search, replace = edit.get("search"), edit.get("replace")
            if not search or replace is None:
                raise EditError(f"edit {i}: replace requires non-empty search and a replace string")
            count = current.count(search)
            if count != 1:
                raise EditError(f"edit {i}: search text occurs {count} times in {edit['path']} (must be exactly 1)")
            pending[target] = current.replace(search, replace, 1)
        for target, text in pending.items():
            try:
                ast.parse(text, filename=str(target))  # parse only; generated code is never executed on the host
            except SyntaxError as exc:
                raise EditError(f"{target.relative_to(self.path).as_posix()}: syntax error {exc.msg} "
                                f"at line {exc.lineno}") from exc
        for target, text in pending.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")

    def diff(self) -> tuple[str, list[str]]:
        add = run_command(["git", "-C", str(self.path), "add", "-A"], timeout=120)
        if not add.ok:
            raise EditError(f"git add failed: {add.stderr.strip()}")
        names = run_command(["git", "-C", str(self.path), "diff", "--cached", "--name-only", self.sha], timeout=120)
        patch = run_command(["git", "-C", str(self.path), "diff", "--cached", "--no-color", "--no-ext-diff",
                             self.sha], timeout=120)
        changed = sorted(names.stdout.split())
        for rel in changed:
            if not ALLOWED_PATH_RE.fullmatch(rel) or PROTECTED_PATCH_PATHS.search(rel):
                raise EditError(f"unauthorized change to {rel}")
        if not patch.stdout.strip():
            raise EditError("edits produced an empty patch")
        if redact(patch.stdout) != patch.stdout:
            raise EditError("patch contains credential-like content")
        self.changed = changed
        return patch.stdout, changed


def numbered(text: str, ranges: list[tuple[int, int]], cap: int) -> str:
    lines = text.splitlines()
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        start, end = max(1, start), min(len(lines), end)
        if merged and start <= merged[-1][1] + 3:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out = []
    for start, end in merged:
        out.append("\n".join(f"{n:5d}| {lines[n - 1]}" for n in range(start, end + 1)))
    joined = "\n  ...\n".join(out)
    return joined if len(joined) <= cap else joined[:cap] + "\n  ...[excerpt truncated for size]"


def source_excerpts(intel, spec: dict, refs: list[dict], target_files: list[str], cap: int = 30000) -> dict[str, str]:
    """Relevant regions of target files with line numbers (the model needs exact text for `search`)."""
    ranges: dict[str, list[tuple[int, int]]] = {p: [(1, 60)] for p in target_files}
    names = [r["symbol"] for r in refs] + [item["name"] for item in spec["public_interface"]]
    for name in names:
        q = intel.resolve_symbol(re.split(r"[:(]", name)[0].strip())
        if q:
            sym = intel.symbols[q]
            if sym["path"] in ranges or len(ranges) < 4:
                ranges.setdefault(sym["path"], [(1, 60)]).append((sym["start_line"], sym["end_line"]))
    if any(re.match(r"^click\.[A-Za-z_]+$", item["name"]) for item in spec["public_interface"]):
        ranges.setdefault("src/click/__init__.py", []).append((1, 200))
    budget = cap // max(1, len(ranges))
    return {p: numbered(intel.snapshot.text(p), r, budget) for p, r in sorted(ranges.items())}


def generate_edits(spec: dict, files: dict[str, str], bundle: dict, client, diagnostics: str | None = None):
    reply, calls = client.complete_json("solution", prompts.solution(spec, files, bundle, diagnostics), EDITS_SCHEMA)
    return reply, calls, sha256_json(reply)
