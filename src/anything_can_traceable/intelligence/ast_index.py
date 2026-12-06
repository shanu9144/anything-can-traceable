"""Static Python indexing with the stdlib `ast` module. Repository code is parsed, never imported or executed."""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field

PARAM_KINDS = ("positional_only", "positional_or_keyword", "var_positional", "keyword_only", "var_keyword")


@dataclass
class Parameter:
    name: str
    kind: str
    annotation: str | None = None
    default: str | None = None


@dataclass
class Symbol:
    id: str                 # unique: qualname, or qualname@line for duplicates such as typing.overload stubs
    qualname: str           # dotted; nested scopes use "<locals>" like Python's __qualname__
    name: str
    kind: str               # class | function | async_function | method | async_method
    module: str
    path: str
    start_line: int         # first decorator line if decorated
    def_line: int
    body_start_line: int
    end_line: int
    parent: str | None
    signature: str | None = None
    parameters: list[Parameter] = field(default_factory=list)
    returns: str | None = None
    decorators: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    docstring: str | None = None
    is_public: bool = True
    is_overload: bool = False


@dataclass
class ImportRecord:
    line: int
    module: str | None      # absolute module imported from (resolved for relative imports)
    name: str | None        # imported name for `from x import name`; None for `import x`
    alias: str              # local binding name
    level: int = 0
    target: str = ""        # fully qualified binding target


@dataclass
class Reference:
    scope: str              # symbol id of the enclosing function/class, or the module name
    expr: str               # dotted expression as written, e.g. "click.Option" or "self.invoke"
    line: int
    is_call: bool


@dataclass
class ModuleRecord:
    module: str
    path: str
    is_package_init: bool
    parse_status: str = "ok"
    diagnostic: str | None = None
    docstring: str | None = None
    line_count: int = 0
    imports: list[ImportRecord] = field(default_factory=list)
    explicit_all: list[str] | None = None
    reexports: dict[str, str] = field(default_factory=dict)   # public name -> target from `import X as X`
    symbols: list[Symbol] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)


def module_name(path: str) -> str | None:
    """src/click/core.py -> click.core; tests/test_x.py -> tests.test_x; non-identifier parts -> None."""
    parts = path[:-3].split("/") if path.endswith(".py") else None
    if not parts:
        return None
    if parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def _unparse(node: ast.AST | None) -> str | None:
    return ast.unparse(node) if node is not None else None


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _parameters(args: ast.arguments) -> list[Parameter]:
    params: list[Parameter] = []
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for i, arg in enumerate(positional):
        kind = "positional_only" if i < len(args.posonlyargs) else "positional_or_keyword"
        params.append(Parameter(arg.arg, kind, _unparse(arg.annotation), _unparse(defaults[i])))
    if args.vararg:
        params.append(Parameter(args.vararg.arg, "var_positional", _unparse(args.vararg.annotation)))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        params.append(Parameter(arg.arg, "keyword_only", _unparse(arg.annotation), _unparse(default)))
    if args.kwarg:
        params.append(Parameter(args.kwarg.arg, "var_keyword", _unparse(args.kwarg.annotation)))
    return params


def _resolve_relative(module: str, is_package: bool, level: int, target: str | None) -> str | None:
    if level == 0:
        return target
    package = module.split(".") if is_package else module.split(".")[:-1]
    if level - 1 > len(package):
        return None
    base = package[:len(package) - (level - 1)]
    return ".".join(base + ([target] if target else [])) or None


class _Indexer(ast.NodeVisitor):
    def __init__(self, record: ModuleRecord):
        self.r = record
        self.scope: list[tuple[str, str]] = []     # (name, kind)
        self.seen: dict[str, int] = {}

    def _qualname(self, name: str) -> str:
        parts = [self.r.module]
        for scope_name, kind in self.scope:
            parts.append(scope_name)
            if kind != "class":
                parts.append("<locals>")
        parts.append(name)
        return ".".join(parts)

    def _scope_id(self) -> str:
        return self.scope_ids[-1] if getattr(self, "scope_ids", None) else self.r.module

    def visit_Module(self, node: ast.Module) -> None:
        self.scope_ids: list[str] = []
        self.r.docstring = ast.get_docstring(node)
        for stmt in node.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                    try:
                        value = ast.literal_eval(stmt.value)
                        if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
                            self.r.explicit_all = list(value)
                    except (ValueError, TypeError, SyntaxError):
                        self.r.explicit_all = None
        self.generic_visit(node)

    def _import(self, node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                target = alias.name if alias.asname else alias.name.split(".")[0]
                rec = ImportRecord(node.lineno, alias.name, None, bound, 0, target)
                self.r.imports.append(rec)
                if alias.asname and alias.asname == alias.name.split(".")[-1] and not self.scope:
                    self.r.reexports[alias.asname] = alias.name
            return
        base = _resolve_relative(self.r.module, self.r.is_package_init, node.level, node.module)
        for alias in node.names:
            if alias.name == "*":
                self.r.imports.append(ImportRecord(node.lineno, base, "*", "*", node.level, f"{base}.*"))
                continue
            bound = alias.asname or alias.name
            target = f"{base}.{alias.name}" if base else alias.name
            self.r.imports.append(ImportRecord(node.lineno, base, alias.name, bound, node.level, target))
            # PEP 484 explicit re-export convention: `from .core import Context as Context`.
            if alias.asname == alias.name and not self.scope:
                self.r.reexports[alias.asname] = target

    visit_Import = _import
    visit_ImportFrom = _import

    def _define(self, node: ast.AST, kind: str, **extra) -> Symbol:
        qualname = self._qualname(node.name)
        decorators = [ast.unparse(d) for d in getattr(node, "decorator_list", [])]
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        body_start = node.body[0].lineno if node.body else node.lineno
        public = not node.name.startswith("_") or (node.name.startswith("__") and node.name.endswith("__"))
        parent_public = all(not n.startswith("_") for n, _ in self.scope)
        symbol = Symbol(
            id=qualname, qualname=qualname, name=node.name, kind=kind, module=self.r.module, path=self.r.path,
            start_line=start, def_line=node.lineno, body_start_line=body_start, end_line=node.end_lineno,
            parent=self.scope_ids[-1] if self.scope_ids else None, decorators=decorators,
            docstring=ast.get_docstring(node), is_public=public and parent_public,
            is_overload=any(d in ("overload", "t.overload", "typing.overload") for d in decorators), **extra)
        count = self.seen.get(qualname, 0)
        self.seen[qualname] = count + 1
        if count:
            symbol.id = f"{qualname}@{node.lineno}"
        self.r.symbols.append(symbol)
        return symbol

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = [ast.unparse(b) for b in node.bases] + [ast.unparse(k) for k in node.keywords]
        symbol = self._define(node, "class", bases=bases)
        self._enter(node, symbol, "class")

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        in_class = bool(self.scope) and self.scope[-1][1] == "class"
        is_async = isinstance(node, ast.AsyncFunctionDef)
        kind = ("async_method" if is_async else "method") if in_class else (
            "async_function" if is_async else "function")
        prefix = "async def" if is_async else "def"
        signature = f"{prefix} {node.name}({ast.unparse(node.args)})" + (
            f" -> {ast.unparse(node.returns)}" if node.returns else "")
        symbol = self._define(node, kind, signature=signature, parameters=_parameters(node.args),
                              returns=_unparse(node.returns))
        self._enter(node, symbol, "function")

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def _enter(self, node: ast.AST, symbol: Symbol, kind: str) -> None:
        for decorator in getattr(node, "decorator_list", []):
            self.visit(decorator)
        self.scope.append((node.name, kind))
        self.scope_ids.append(symbol.id)
        for stmt in node.body:
            self.visit(stmt)
        self.scope.pop()
        self.scope_ids.pop()

    def visit_Call(self, node: ast.Call) -> None:
        expr = _dotted(node.func)
        if expr:
            self.r.references.append(Reference(self._scope_id(), expr, node.lineno, True))
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        expr = _dotted(node)
        if expr and isinstance(node.ctx, ast.Load):
            self.r.references.append(Reference(self._scope_id(), expr, node.lineno, False))
            return  # the chain is recorded whole; don't re-record its prefixes
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.r.references.append(Reference(self._scope_id(), node.id, node.lineno, False))


def _assign_primary_ids(record: ModuleRecord) -> None:
    """For duplicate qualnames the plain id goes to the runtime definition: the last non-@overload one."""
    groups: dict[str, list[Symbol]] = {}
    for s in record.symbols:
        groups.setdefault(s.qualname, []).append(s)
    remap: dict[str, str] = {}
    for qualname, group in groups.items():
        if len(group) == 1:
            continue
        candidates = [s for s in group if not s.is_overload] or group
        primary = max(candidates, key=lambda s: s.def_line)
        for s in group:
            new_id = qualname if s is primary else f"{qualname}@{s.def_line}"
            if new_id != s.id:
                remap[s.id] = new_id
    if not remap:
        return
    for s in record.symbols:
        s.id = remap.get(s.id, s.id)
        if s.parent:
            s.parent = remap.get(s.parent, s.parent)
    for ref in record.references:
        ref.scope = remap.get(ref.scope, ref.scope)


def index_module(path: str, source: str) -> ModuleRecord | None:
    module = module_name(path)
    if module is None:
        return None
    record = ModuleRecord(module=module, path=path, is_package_init=path.endswith("__init__.py"),
                          line_count=len(source.splitlines()))
    try:
        tree = ast.parse(source, filename=path, type_comments=False)
    except SyntaxError as exc:
        record.parse_status = "syntax_error"
        record.diagnostic = f"{exc.msg} at line {exc.lineno}"
        return record
    except (ValueError, RecursionError) as exc:
        record.parse_status = "parse_failure"
        record.diagnostic = f"{type(exc).__name__}: {exc}"
        return record
    _Indexer(record).visit(tree)
    _assign_primary_ids(record)
    # Call nodes also reach visit_Attribute/visit_Name for their func; keep the call record only.
    calls = {(r.scope, r.expr, r.line) for r in record.references if r.is_call}
    record.references = sorted(
        {(r.scope, r.expr, r.line, r.is_call): r for r in record.references
         if r.is_call or (r.scope, r.expr, r.line) not in calls}.values(),
        key=lambda r: (r.line, r.expr, r.scope, not r.is_call))
    record.symbols.sort(key=lambda s: (s.start_line, s.def_line, s.id))
    return record


def to_json(record: ModuleRecord) -> dict:
    return asdict(record)
