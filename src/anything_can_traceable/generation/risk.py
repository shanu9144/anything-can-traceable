"""Deterministic, index-backed implementation-risk estimates for candidate prioritization.

The score is a heuristic over static repository intelligence, not a complete dependency
analysis or a prediction of implementation correctness.
"""
from __future__ import annotations

import math

DEFAULT_WEIGHTS = {
    "symbol_size": 18.0,
    "incoming_references": 17.0,
    "associated_tests": 15.0,
    "module_dependencies": 12.0,
    "inheritance": 10.0,
    "public_api_exposure": 12.0,
    "expected_symbols": 8.0,
    "expected_files": 8.0,
}


def _saturate(count: int, cap: int) -> float:
    return min(1.0, math.log1p(max(0, count)) / math.log1p(cap))


def score_candidate(proposal: dict, intel, weights: dict[str, float] | None = None) -> dict:
    """Return a reproducible 0..100 score and transparent contributing evidence."""
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    qualified = set()
    for ref in proposal.get("source_references", []):
        symbol = intel.resolve_symbol(ref.get("symbol", ""))
        if symbol:
            qualified.add(symbol)
    for change in proposal.get("public_api_changes", []):
        target = change.get("name", "").partition(":")[0]
        symbol = intel.resolve_symbol(target)
        if symbol:
            qualified.add(symbol)
        elif "." in target:
            parent = intel.resolve_symbol(target.rsplit(".", 1)[0])
            if parent:
                qualified.add(parent)
    symbols = [intel.symbols[q] for q in sorted(qualified) if q in intel.symbols]
    paths = set(proposal.get("target_files", []))
    modules = {path.removeprefix("src/").removesuffix(".py").replace("/", ".") for path in paths}
    lines = [max(1, s["end_line"] - s["start_line"] + 1) for s in symbols]
    incoming = {r["source"] for r in intel.dependency["references"] if r["target"] in qualified}
    related_tests = {node for q in qualified for node, _ in intel.symbol_tests.get(q, [])}
    module_edges = [e for e in intel.dependency["module_imports"]
                    if e["source"] in modules or e["target"] in modules]
    hierarchy = [e for e in intel.dependency["inheritance"]
                 if e["class"] in qualified or e.get("resolved") in qualified]
    public_count = sum(bool(s.get("is_public")) for s in symbols)
    changes = proposal.get("public_api_changes", [])
    additive_kinds = {"new_function", "new_parameter", "new_method", "new_class", "new_attribute"}
    additive_ratio = (sum(c.get("kind") in additive_kinds for c in changes) / len(changes)) if changes else 0.0
    factors = {
        "symbol_size": min(1.0, (sum(lines) / max(1, len(lines))) / 400),
        "incoming_references": _saturate(len(incoming), 80),
        "associated_tests": _saturate(len(related_tests), 40),
        "module_dependencies": _saturate(len(module_edges), 30),
        "inheritance": min(1.0, len(hierarchy) / 8),
        "public_api_exposure": (public_count / len(symbols)) if symbols else 1.0,
        "expected_symbols": min(1.0, len(changes) / 4),
        "expected_files": min(1.0, len(paths) / 3),
    }
    weight_sum = sum(weights[k] for k in DEFAULT_WEIGHTS)
    raw = 100 * sum(weights[k] * factors[k] for k in DEFAULT_WEIGHTS) / max(weight_sum, 1e-9)
    additive_discount = min(8.0, 8.0 * additive_ratio)
    score = round(max(0.0, min(100.0, raw - additive_discount)), 2)
    return {"score": score, "band": "low" if score < 30 else "moderate" if score < 55 else "high",
            "heuristic": True, "method": "weighted static-index estimate; not a complete dependency analysis",
            "factors": {k: round(v, 4) for k, v in factors.items()},
            "weights": {k: weights[k] for k in DEFAULT_WEIGHTS}, "additive_ratio": round(additive_ratio, 4),
            "additive_discount": round(additive_discount, 2),
            "evidence": {"symbols": sorted(qualified), "symbol_sizes_lines": lines,
                         "incoming_reference_sources": sorted(incoming),
                         "associated_tests": sorted(related_tests), "module_dependency_count": len(module_edges),
                         "inheritance_edges": hierarchy, "public_symbol_count": public_count,
                         "target_files": sorted(paths), "expected_symbol_count": len(changes)}}


def validate_weights(weights: dict) -> dict[str, float]:
    if not isinstance(weights, dict) or set(weights) - set(DEFAULT_WEIGHTS):
        raise ValueError(f"risk weights may use only {sorted(DEFAULT_WEIGHTS)}")
    result = dict(DEFAULT_WEIGHTS)
    for key, value in weights.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 100:
            raise ValueError(f"risk weight {key} must be a number from 0 to 100")
        result[key] = float(value)
    if sum(result.values()) <= 0:
        raise ValueError("at least one risk weight must be positive")
    return result
