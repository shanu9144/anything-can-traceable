"""Relationship index over AST records: imports, inheritance, references, calls.

Confirmed relationships come from static name resolution (imports, module scope, explicit re-exports).
Heuristic relationships (e.g. `self.method` dispatch) are labelled as such. This is not a runtime call graph.
"""

from __future__ import annotations

from collections import defaultdict

from .ast_index import ModuleRecord, Symbol

CONFIRMED = "confirmed_static"
HEURISTIC = "heuristic"


class Resolver:
    def __init__(self, records: list[ModuleRecord]):
        self.modules = {r.module: r for r in records}
        self.symbols: dict[str, Symbol] = {}
        for r in records:
            for s in r.symbols:
                # Duplicate definitions (overload stubs) resolve to the last, i.e. the runtime one.
                self.symbols[s.qualname] = s
        self.bindings: dict[str, dict[str, str]] = {}
        for r in records:
            table = {imp.alias: imp.target for imp in r.imports if imp.alias != "*"}
            for s in r.symbols:
                if s.parent is None:
                    table[s.name] = s.qualname
            self.bindings[r.module] = table
        self.reexports = {f"{r.module}.{name}": target for r in records for name, target in r.reexports.items()}

    def canonical(self, dotted: str) -> str | None:
        """Follow explicit re-exports until reaching a defined symbol or module."""
        seen = set()
        current = dotted
        while current not in seen:
            seen.add(current)
            if current in self.symbols or current in self.modules:
                return current
            head, _, tail = current.rpartition(".")
            if current in self.reexports:
                current = self.reexports[current]
                continue
            # Attribute of a re-exported/defined container, e.g. click.Context.invoke.
            if head:
                base = self.canonical(head)
                if base and base != head:
                    current = f"{base}.{tail}"
                    continue
            return None
        return None

    def resolve(self, module: str, scope_id: str, expr: str) -> tuple[str | None, str | None]:
        """Return (qualname, relationship_type) for an expression as written in `module`."""
        head, _, rest = expr.partition(".")
        if head in ("self", "cls"):
            cls = self._enclosing_class(scope_id)
            if cls is None or not rest:
                return None, None
            attr = rest.split(".")[0]
            target = self._lookup_member(cls, attr)
            return (target, HEURISTIC) if target else (None, None)
        bound = self.bindings.get(module, {}).get(head)
        if bound is None:
            return None, None
        target = self.canonical(f"{bound}.{rest}" if rest else bound)
        return (target, CONFIRMED) if target else (None, None)

    def _enclosing_class(self, scope_id: str) -> Symbol | None:
        symbol = self.symbols.get(scope_id.split("@")[0])
        while symbol is not None and symbol.kind != "class":
            symbol = self.symbols.get(symbol.parent.split("@")[0]) if symbol.parent else None
        return symbol

    def class_bases(self, cls: Symbol) -> list[str]:
        resolved = []
        for base in cls.bases:
            if "=" in base:  # metaclass=... keyword
                continue
            target, _ = self.resolve(cls.module, cls.parent or cls.module, base.split("[")[0])
            if target and target in self.symbols and self.symbols[target].kind == "class":
                resolved.append(target)
        return resolved

    def _lookup_member(self, cls: Symbol, attr: str, depth: int = 0) -> str | None:
        if depth > 20:
            return None
        candidate = f"{cls.qualname}.{attr}"
        if candidate in self.symbols:
            return candidate
        for base in self.class_bases(cls):
            found = self._lookup_member(self.symbols[base], attr, depth + 1)
            if found:
                return found
        return None


def build_dependency_index(records: list[ModuleRecord], internal_prefixes: tuple[str, ...]) -> dict:
    resolver = Resolver(records)
    module_edges, inheritance, references = [], [], []
    unresolved_refs = 0
    for r in sorted(records, key=lambda x: x.module):
        if r.parse_status != "ok":
            continue
        for imp in r.imports:
            target_module = imp.module if imp.name is not None else imp.target
            if imp.name not in (None, "*") and f"{imp.module}.{imp.name}" in resolver.modules:
                target_module = f"{imp.module}.{imp.name}"
            internal = bool(target_module) and target_module.split(".")[0] in internal_prefixes
            module_edges.append({"source": r.module, "target": target_module, "name": imp.name, "line": imp.line,
                                 "path": r.path, "internal": internal, "type": CONFIRMED})
        for s in r.symbols:
            if s.kind != "class":
                continue
            for base_text in s.bases:
                if "=" in base_text:
                    continue
                target, rel = resolver.resolve(r.module, s.parent or r.module, base_text.split("[")[0])
                inheritance.append({"class": s.id, "base": base_text, "resolved": target,
                                    "type": rel or "unresolved", "path": r.path, "line": s.def_line})
        for ref in r.references:
            target, rel = resolver.resolve(r.module, ref.scope, ref.expr)
            if target is None:
                unresolved_refs += 1
                continue
            if target == ref.scope:
                continue
            references.append({"source": ref.scope, "target": target, "expr": ref.expr, "line": ref.line,
                               "path": r.path, "is_call": ref.is_call, "type": rel})
    dedup = {}
    for ref in references:
        dedup.setdefault((ref["source"], ref["target"], ref["line"], ref["expr"]), ref)
    return {
        "note": "Static relationships only. 'confirmed_static' = resolved through imports, module scope or explicit "
                "re-exports; 'heuristic' = self/cls attribute dispatch through the class hierarchy (runtime "
                "overrides may differ). Dynamic dispatch, getattr, callbacks and fixtures are not resolved; this is "
                "not a runtime call graph.",
        "module_imports": sorted(module_edges, key=lambda e: (e["source"], e["line"], str(e["target"]),
                                                              str(e["name"]))),
        "inheritance": sorted(inheritance, key=lambda e: (e["class"], e["base"])),
        "references": sorted(dedup.values(), key=lambda e: (e["path"], e["line"], e["source"], e["target"],
                                                             e["expr"])),
        "public_api": {name: resolver.canonical(name) for name in sorted(resolver.reexports)},
        "stats": {"unresolved_references": unresolved_refs},
    }


def neighbours(dependency_index: dict) -> dict[str, set[str]]:
    """Undirected adjacency over symbol-level references and inheritance (for retrieval traversal)."""
    adj: dict[str, set[str]] = defaultdict(set)
    for ref in dependency_index["references"]:
        adj[ref["source"]].add(ref["target"])
        adj[ref["target"]].add(ref["source"])
    for inh in dependency_index["inheritance"]:
        if inh["resolved"]:
            adj[inh["class"]].add(inh["resolved"])
            adj[inh["resolved"]].add(inh["class"])
    return adj
