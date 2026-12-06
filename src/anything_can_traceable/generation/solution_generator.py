"""Independent reference-implementation generation via bounded edit operations in a temporary git worktree."""

from __future__ import annotations

import ast
import difflib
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

    def apply(self, edits: list[dict], *, max_changed_files: int = 5,
              max_implementation_bytes: int = 100_000) -> None:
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

    def diff(self, *, max_changed_files: int = 5, max_implementation_bytes: int = 100_000) -> tuple[str, list[str]]:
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
        if len(changed) > max_changed_files:
            raise EditError(f"patch changes {len(changed)} files; profile limit is {max_changed_files}")
        added_runtime = False
        implementation_bytes = 0
        for rel in changed:
            baseline = run_command(["git", "-C", str(self.path), "show", f"{self.sha}:{rel}"], timeout=30)
            before = baseline.stdout if baseline.ok else ""
            current = (self.path / rel).read_text(encoding="utf-8")
            implementation_bytes += len(current.encode("utf-8"))
            if implementation_bytes > max_implementation_bytes:
                raise EditError(f"implementation {rel} exceeds profile size limit {max_implementation_bytes} bytes")
            base_tree, current_tree = ast.parse(before), ast.parse(current)
            # Ignore only docstrings and location fields when comparing behavior-level syntax.
            if _without_docstrings(base_tree) == _without_docstrings(current_tree):
                continue
            if _has_added_executable_code(before, current):
                added_runtime = True
        if changed and not added_runtime:
            raise EditError("patch changes no runtime behavior; documentation-only or no-op implementation rejected")
        if not patch.stdout.strip():
            raise EditError("edits produced an empty patch")
        if redact(patch.stdout) != patch.stdout:
            raise EditError("patch contains credential-like content")
        self.changed = changed
        return patch.stdout, changed


def _without_docstrings(tree: ast.AST) -> str:
    class Strip(ast.NodeTransformer):
        def _strip(self, node):
            self.generic_visit(node)
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:]
            return node

        visit_Module = _strip
        visit_FunctionDef = _strip
        visit_AsyncFunctionDef = _strip
        visit_ClassDef = _strip

    return ast.dump(Strip().visit(tree), include_attributes=False)


def _has_added_executable_code(before: str, after: str) -> bool:
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(), n=0))
    added_lines = set()
    target_line = 1
    for line in diff:
        if line.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if match:
                target_line = int(match.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            added_lines.add(target_line)
            target_line += 1
        elif line.startswith(" "):
            target_line += 1
    tree = ast.parse(after)
    for node in ast.walk(tree):
        if getattr(node, "lineno", -1) not in added_lines:
            continue
        if isinstance(node, (ast.Pass, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.Return) and (node.value is None or
                isinstance(node.value, ast.Constant) and node.value.value is None):
            continue
        return True
    return False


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
