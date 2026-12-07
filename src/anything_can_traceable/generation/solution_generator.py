"""Independent reference-implementation generation via bounded edit operations in a temporary git worktree."""

from __future__ import annotations

import ast
import io
import hashlib
import difflib
import textwrap
import re
import shutil
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from ..execution import redact, run_command
from ..intelligence.gitsource import validate_repo_path
from ..llm import prompts
from ..llm.schemas import EDITS_SCHEMA, SchemaError
from ..packaging.integrity import PROTECTED_PATCH_PATHS
from .models import sha256_json
from .identifiers import evidence_id

ALLOWED_PATH_RE = re.compile(r"src/click/[A-Za-z_][A-Za-z0-9_/]*\.py")


class EditError(ValueError):
    pass


def symbol_edit_contract(symbol: dict) -> dict:
    """Derive the edit surface from the symbol's exact source AST, never from model text."""
    source = textwrap.dedent(symbol.get("text", ""))
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"ast_kind": "unknown", "permitted_operations": []}
    leaf = symbol.get("id", "").rsplit(".", 1)[-1]
    nodes = [node for node in ast.walk(tree) if isinstance(node, (ast.ClassDef, ast.FunctionDef,
             ast.AsyncFunctionDef)) and node.name == leaf]
    node = nodes[0] if nodes else None
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        header_fn = type(node)(name=node.name, args=node.args, body=[ast.Pass()], decorator_list=[],
                               returns=node.returns, type_comment=None)
        if hasattr(node, "type_params"):
            header_fn.type_params = node.type_params
        signature = ast.unparse(ast.fix_missing_locations(header_fn)).split("\n    pass", 1)[0]
        return {"ast_kind": "function" if isinstance(node, ast.FunctionDef) else "async_function",
                "ast_signature": signature,
                "permitted_operations": ["replace_function_body", "insert_after_symbol", "add_parameter"]}
    if isinstance(node, ast.ClassDef):
        return {"ast_kind": "class", "ast_signature": ast.unparse(node).splitlines()[0],
                "permitted_operations": ["insert_after_symbol", "insert_class_member"]}
    return {"ast_kind": "unknown", "ast_signature": None, "permitted_operations": []}


def _function_header_with_added_parameter(node: ast.FunctionDef | ast.AsyncFunctionDef,
                                         source: str, parameter: str, default,
                                         annotation: str | None) -> tuple[int, str]:
    if not parameter.isidentifier() or parameter in {arg.arg for arg in
            [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
             *([node.args.vararg] if node.args.vararg else []), *([node.args.kwarg] if node.args.kwarg else [])]}:
        raise EditError("parameter must be a new valid identifier")
    if not (default is None or isinstance(default, (str, int, float, bool))):
        raise EditError("new parameter default must be a JSON scalar")
    annotation_node = None
    if annotation:
        try:
            annotation_node = ast.parse(annotation, mode="eval").body
        except SyntaxError as exc:
            raise EditError("new parameter annotation is invalid syntax") from exc
        if any(isinstance(n, (ast.Call, ast.NamedExpr, ast.Lambda, ast.Await, ast.Yield))
               for n in ast.walk(annotation_node)):
            raise EditError("new parameter annotation must be a non-executable type expression")

    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    function_def = next((i for i, token in enumerate(tokens)
                         if token.type == tokenize.NAME and token.string == "def" and
                         token.start[0] == node.lineno), None)
    if function_def is None:
        raise EditError("could not locate function signature tokens")
    open_index = next((i for i in range(function_def + 1, len(tokens))
                       if tokens[i].type == tokenize.OP and tokens[i].string == "("), None)
    if open_index is None:
        raise EditError("could not locate function parameter list")
    depth, close_index = 0, None
    for i in range(open_index, len(tokens)):
        token = tokens[i]
        if token.type != tokenize.OP:
            continue
        if token.string == "(":
            depth += 1
        elif token.string == ")":
            depth -= 1
            if depth == 0:
                close_index = i
                break
    if close_index is None:
        raise EditError("could not find end of function parameter list")
    params = tokens[open_index + 1:close_index]
    kwarg_index = next((open_index + 1 + i for i, token in enumerate(params)
                        if token.type == tokenize.OP and token.string == "**"), None)
    rendered = f"{parameter}: {annotation} = {default!r}" if annotation else f"{parameter} = {default!r}"
    # Python None/True/False reprs are valid literals; reject other reprs below via ast.parse.
    try:
        ast.parse(f"def _({rendered}):\n    pass\n")
    except SyntaxError as exc:
        raise EditError("new parameter default could not be rendered safely") from exc
    if kwarg_index is not None:
        anchor = tokens[kwarg_index]
        before = source.splitlines()[anchor.start[0] - 1][:anchor.start[1]]
        relative_kwarg = kwarg_index - (open_index + 1)
        before_params = [t for t in params[:relative_kwarg]
                         if t.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)]
        separator = "" if not before_params or before.rstrip().endswith(",") else ", "
        insertion = separator + rendered + ", "
        line, column = anchor.start
    else:
        close = tokens[close_index]
        prior = source.splitlines()[close.start[0] - 1][:close.start[1]]
        has_params = bool([t for t in params if t.type not in (tokenize.NL, tokenize.NEWLINE,
                                                                tokenize.INDENT, tokenize.DEDENT)])
        comma = "" if not has_params or prior.rstrip().endswith(",") else ", "
        insertion = comma + rendered
        line, column = close.start
    source_lines = source.splitlines(keepends=True)
    offset = sum(len(x) for x in source_lines[:line - 1]) + column
    return offset, insertion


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
              max_implementation_bytes: int = 100_000, symbols: dict[str, dict] | None = None,
              allowed_files: set[str] | None = None) -> None:
        pending: dict[Path, str] = {}
        used_symbols: set[str] = set()
        symbol_operations: dict[Path, list[tuple[int, int, str]]] = {}
        symbol_baselines: dict[Path, str] = {}
        symbols = symbols or {}
        allowed_files = allowed_files or set()
        for i, edit in enumerate(edits):
            if edit["operation"] in {"replace_function_body", "insert_after_symbol",
                                      "insert_class_member", "add_parameter"}:
                symbol_id = edit.get("symbol_id")
                sym = symbols.get(symbol_id)
                if sym is None:
                    raise EditError(f"edit {i}: unknown host symbol id")
                edit["path"] = sym["path"]  # path is always resolved by the host from the symbol ID.
                if edit["path"] not in allowed_files:
                    raise EditError(f"edit {i}: target file is outside the host-allowed source files")
                target = self._target(edit["path"])
                if symbol_id in used_symbols:
                    raise EditError(f"edit {i}: each verified symbol may be edited once; combine edits in one block")
                used_symbols.add(symbol_id)
                if target in pending:
                    raise EditError(f"edit {i}: cannot mix symbol edits with legacy text edits in one file")
                current = symbol_baselines.get(target)
                if current is None:
                    if not target.is_file():
                        raise EditError(f"edit {i}: {edit['path']} does not exist")
                    current = target.read_text(encoding="utf-8")
                    symbol_baselines[target] = current
                lines = current.splitlines(keepends=True)
                start, end = sym["lines"]
                original = "".join(lines[start - 1:end])
                if hashlib.sha256(original.encode("utf-8")).hexdigest() != sym["sha256"]:
                    raise EditError(f"edit {i}: symbol source identity changed from the indexed baseline")
                tree = ast.parse(current, filename=edit["path"])
                node = next((n for n in ast.walk(tree)
                             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                             and n.name == sym["name"] and (n.lineno == start or
                             (getattr(n, "decorator_list", None) and
                              min(d.lineno for d in n.decorator_list) == start))), None)
                if node is None or getattr(node, "end_lineno", None) != end:
                    raise EditError(f"edit {i}: symbol does not match its indexed AST boundary")
                is_function = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                is_class = isinstance(node, ast.ClassDef)
                allowed_ops = ({"replace_function_body", "insert_after_symbol", "add_parameter"}
                               if is_function else {"insert_after_symbol", "insert_class_member"} if is_class else set())
                if edit["operation"] not in allowed_ops:
                    raise EditError(f"edit {i}: operation {edit['operation']} is not allowed for AST "
                                    f"symbol kind {type(node).__name__}; allowed: {sorted(allowed_ops)}")
                if edit["operation"] == "replace_function_body" and node.body[0].lineno <= node.lineno:
                    raise EditError(f"edit {i}: inline function bodies are outside the bounded replacement form")
                if edit["operation"] == "add_parameter":
                    offset, inserted = _function_header_with_added_parameter(
                        node, current, edit.get("parameter", ""), edit.get("default"), edit.get("annotation"))
                    symbol_operations.setdefault(target, []).append((offset, offset, inserted))
                    continue
                payload_key = "body" if edit["operation"] == "replace_function_body" else "block"
                payload = edit.get(payload_key)
                if not isinstance(payload, str) or not payload.strip():
                    raise EditError(f"edit {i}: {edit['operation']} requires non-empty {payload_key}")
                try:
                    payload_ast = ast.parse(textwrap.dedent(payload), filename="<generated-edit>")
                except SyntaxError as exc:
                    raise EditError(f"edit {i}: generated {payload_key} syntax error {exc.msg} at line {exc.lineno}") from exc
                node_indent = len(lines[node.lineno - 1]) - len(lines[node.lineno - 1].lstrip())
                indent = " " * (node_indent + (4 if edit["operation"] in
                                                  {"replace_function_body", "insert_class_member"} else 0))
                rendered = "\n".join(indent + line if line else "" for line in
                                      ast.unparse(payload_ast).splitlines()) + "\n"
                if edit["operation"] == "replace_function_body":
                    body_start = node.body[0].lineno
                    body_end = getattr(node, "end_lineno", node.body[-1].end_lineno)
                    start_offset = sum(len(line) for line in lines[:body_start - 1])
                    end_offset = sum(len(line) for line in lines[:body_end])
                    symbol_operations.setdefault(target, []).append((start_offset, end_offset, rendered))
                elif edit["operation"] == "insert_class_member":
                    if not all(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in payload_ast.body):
                        raise EditError(f"edit {i}: insert_class_member accepts function definitions only")
                    offset = sum(len(line) for line in lines[:end])
                    symbol_operations.setdefault(target, []).append((offset, offset, rendered))
                else:
                    offset = sum(len(line) for line in lines[:end])
                    symbol_operations.setdefault(target, []).append((offset, offset, rendered))
                continue
            if not isinstance(edit.get("path"), str):
                raise EditError(f"edit {i}: legacy edit requires a repository-relative path")
            target = self._target(edit["path"])
            if target in symbol_baselines:
                raise EditError(f"edit {i}: cannot mix symbol edits with legacy text edits in one file")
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
        for target, operations in symbol_operations.items():
            content = symbol_baselines[target]
            ordered = sorted(operations, key=lambda operation: (operation[0], operation[1]), reverse=True)
            previous_start = len(content) + 1
            for start, end, replacement in ordered:
                if end > previous_start:
                    raise EditError("symbol edit ranges overlap; target one verified symbol per edit")
                content = content[:start] + replacement + content[end:]
                previous_start = start
            pending[target] = content
        for target, text in pending.items():
            try:
                ast.parse(text, filename=str(target))  # parse only; generated code is never executed on the host
            except SyntaxError as exc:
                raise EditError(f"{target.relative_to(self.path).as_posix()}: syntax error {exc.msg} "
                                f"at line {exc.lineno}") from exc
        for target, text in pending.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")

    def diff(self, *, max_changed_files: int = 5, max_implementation_bytes: int = 100_000,
             allowed_symbols: set[str] | None = None, max_changed_symbols: int = 5) -> tuple[str, list[str]]:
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
        changed_symbols: set[str] = set()
        for rel in changed:
            baseline = run_command(["git", "-C", str(self.path), "show", f"{self.sha}:{rel}"], timeout=30)
            before = baseline.stdout if baseline.ok else ""
            current = (self.path / rel).read_text(encoding="utf-8")
            base_tree, current_tree = ast.parse(before), ast.parse(current)
            changed_symbols.update(_changed_symbols(rel, base_tree, current_tree))
            delta = list(difflib.unified_diff(before.splitlines(), current.splitlines(), n=0))
            implementation_bytes += sum(len(line[1:].encode("utf-8")) for line in delta
                                         if line.startswith("+") and not line.startswith("+++"))
            if implementation_bytes > max_implementation_bytes:
                raise EditError(f"implementation change exceeds profile size limit {max_implementation_bytes} bytes")
            # Ignore only docstrings and location fields when comparing behavior-level syntax.
            if _without_docstrings(base_tree) == _without_docstrings(current_tree):
                continue
            if _has_added_executable_code(before, current):
                added_runtime = True
        if changed and not added_runtime:
            raise EditError("patch changes no runtime behavior; documentation-only or no-op implementation rejected")
        if len(changed_symbols) > max_changed_symbols:
            raise EditError(f"patch changes {len(changed_symbols)} implementation symbols; profile limit is "
                            f"{max_changed_symbols}: {sorted(changed_symbols)[:8]}")
        if allowed_symbols:
            unrelated = sorted(q for q in changed_symbols if not any(q == allowed or q.startswith(allowed + ".")
                                                                     for allowed in allowed_symbols))
            if unrelated:
                raise EditError(f"patch changes unrelated symbols outside the selected evidence: {unrelated[:8]}")
        if not patch.stdout.strip():
            raise EditError("edits produced an empty patch")
        if redact(patch.stdout) != patch.stdout:
            raise EditError("patch contains credential-like content")
        self.changed = changed
        return patch.stdout, changed


def _changed_symbols(path: str, before: ast.Module, after: ast.Module) -> set[str]:
    def collect(tree):
        found = {}
        def visit(node, parent):
            for child in getattr(node, "body", []):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    name = f"{parent}.{child.name}" if parent else child.name
                    found[name] = ast.dump(child, include_attributes=False)
                    visit(child, name)
        visit(tree, "")
        return found
    old, new = collect(before), collect(after)
    changed = {name for name in set(old) | set(new) if old.get(name) != new.get(name)}
    # Class ASTs also change when a child method changes; report the narrowest changed symbols.
    changed = {name for name in changed if not any(other.startswith(name + ".") for other in changed)}
    if not changed and ast.dump(before, include_attributes=False) != ast.dump(after, include_attributes=False):
        changed.add(path.removeprefix("src/").removesuffix(".py").replace("/", "."))
    module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return {f"{module}.{name}" if name != module else name for name in changed}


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
    host_symbols = {evidence_id("symbol", s["id"]): s for s in bundle.get("symbols", [])
                    if s["path"] in files and (not bundle.get("_allowed_symbol_ids") or
                       evidence_id("symbol", s["id"]) in bundle["_allowed_symbol_ids"])}
    def validate_reply(reply):
        for i, edit in enumerate(reply["edits"]):
            if edit.get("operation") in {"replace_function_body", "insert_after_symbol", "insert_class_member",
                                          "add_parameter"}:
                sid = edit.get("symbol_id")
                symbol = host_symbols.get(sid)
                if symbol is None:
                    raise SchemaError(f"edits[{i}]: unknown or out-of-scope host symbol id {sid!r}")
                contract = symbol_edit_contract(symbol)
                if edit["operation"] not in contract["permitted_operations"]:
                    raise SchemaError(f"edits[{i}]: {edit['operation']} is invalid for AST {contract['ast_kind']} "
                                      f"symbol {symbol['id']}; allowed: {contract['permitted_operations']}")
                edit["path"] = symbol["path"]
            elif edit.get("operation") in {"replace", "create"}:
                path = edit.get("path")
                same_module_dir = isinstance(path, str) and path.rsplit("/", 1)[0] in {
                    allowed.rsplit("/", 1)[0] for allowed in files}
                if (path not in files if edit.get("operation") == "replace" else not same_module_dir):
                    raise SchemaError(f"edits[{i}]: legacy path must be a host-allowed existing source file")
            else:
                raise SchemaError(f"edits[{i}]: unsupported edit operation")
    reply, calls = client.complete_json("solution", prompts.solution(spec, files, bundle, diagnostics),
                                       EDITS_SCHEMA, validate_reply)
    return reply, calls, sha256_json(reply)
