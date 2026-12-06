"""Map the verified Phase 0 pytest inventory onto test functions and source symbols."""

from __future__ import annotations

from .ast_index import ModuleRecord, module_name
from .relations import CONFIRMED, Resolver


def split_node_id(node_id: str) -> tuple[str, list[str], str | None]:
    """(path, name parts, param) -- parameter values may themselves contain '::' or '['."""
    base, bracket, rest = node_id.partition("[")
    path, *parts = base.split("::")
    return path, parts, (bracket + rest) if bracket else None


def _test_symbol(node_id: str, test_modules: dict[str, ModuleRecord]):
    path, parts, _ = split_node_id(node_id)
    module = module_name(path)
    record = test_modules.get(path)
    if module is None or record is None or not parts:
        return path, parts, None
    qual = ".".join([module, *parts])
    symbol = next((s for s in record.symbols if s.qualname == qual), None)
    return path, parts, symbol


def build_test_index(node_ids: list[str], outcomes: dict[str, str], test_records: list[ModuleRecord],
                     resolver: Resolver, internal_prefix: str = "click") -> dict:
    test_modules = {r.path: r for r in test_records}
    top_level_public = {s.name: s.qualname for s in resolver.symbols.values()
                        if s.module.startswith(internal_prefix) and s.parent is None and s.is_public
                        and len(s.name) >= 4}
    source_modules = {m for m in resolver.modules if m.startswith(internal_prefix + ".")}

    refs_by_scope: dict[str, dict[str, list]] = {}
    for record in test_records:
        bucket: dict[str, list] = {}
        for ref in record.references:
            bucket.setdefault(ref.scope.split("@")[0], []).append(ref)
        refs_by_scope[record.path] = bucket

    tests, unmapped = [], []
    for node_id in node_ids:
        path, parts, symbol = _test_symbol(node_id, test_modules)
        function = parts[-1] if parts else None
        entry = {"node_id": node_id, "path": path, "function": function,
                 "class": parts[0] if len(parts) > 1 else None,
                 "parametrized": split_node_id(node_id)[2] is not None,
                 "baseline_outcome": outcomes.get(node_id, "unknown"), "location": None, "associations": []}
        assoc: dict[str, str] = {}
        if symbol is None:
            unmapped.append(node_id)
        else:
            entry["location"] = {"start_line": symbol.start_line, "end_line": symbol.end_line}
            record = test_modules[path]
            scopes = refs_by_scope[path]
            for scope, refs in scopes.items():
                if scope != symbol.qualname and not scope.startswith(symbol.qualname + "."):
                    continue
                for ref in refs:
                    target, rel = resolver.resolve(record.module, ref.scope, ref.expr)
                    if target and target.startswith(internal_prefix) and target not in assoc:
                        assoc[target] = "static_reference" if rel == CONFIRMED else "heuristic_self_dispatch"
        name = f"_{function}_" if function else ""
        for sym_name, qual in sorted(top_level_public.items()):
            if f"_{sym_name}_" in name and qual not in assoc:
                assoc[qual] = "heuristic_test_name"
        stem = path.rsplit("/", 1)[-1].removesuffix(".py").removeprefix("test_")
        candidate = f"{internal_prefix}.{stem}"
        if candidate in source_modules and candidate not in assoc:
            assoc[candidate] = "heuristic_file_name"
        entry["associations"] = [{"symbol": k, "type": v} for k, v in sorted(assoc.items())]
        tests.append(entry)

    outcome_counts: dict[str, int] = {}
    for t in tests:
        outcome_counts[t["baseline_outcome"]] = outcome_counts.get(t["baseline_outcome"], 0) + 1
    return {
        "note": "static_reference = resolved name references inside the test body (including nested commands); "
                "heuristic_* associations come from test/file names or self-dispatch. Parametrized node IDs map "
                "to their shared test function; per-parameter targets are not distinguished.",
        "tests": tests,
        "pass_to_pass": sorted(t["node_id"] for t in tests if t["baseline_outcome"] == "passed"),
        "unmapped_node_ids": unmapped,
        "counts": {"node_ids": len(tests), "parametrized": sum(t["parametrized"] for t in tests),
                   "mapped": len(tests) - len(unmapped), "unmapped": len(unmapped),
                   "baseline_outcomes": dict(sorted(outcome_counts.items()))},
    }
