"""Configurable capability areas associated with evidence actually found in the baseline."""

from __future__ import annotations

import fnmatch
import tomllib
from pathlib import Path

DEFAULT_CAPABILITIES = Path(__file__).resolve().parents[3] / "templates" / "intelligence" / "capabilities.toml"


class CapabilityConfigError(ValueError):
    pass


def load_capabilities(path: Path | None) -> tuple[list[dict], bytes]:
    path = Path(path) if path else DEFAULT_CAPABILITIES
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CapabilityConfigError(f"invalid capabilities file {path}: {exc}") from exc
    caps = data.get("capability")
    if not isinstance(caps, list) or not caps:
        raise CapabilityConfigError("capabilities file must define [[capability]] entries")
    seen = set()
    for cap in caps:
        for key in ("id", "title"):
            if not isinstance(cap.get(key), str) or not cap[key]:
                raise CapabilityConfigError(f"capability missing {key}: {cap}")
        for key in ("modules", "symbols", "keywords"):
            if not isinstance(cap.get(key, []), list) or not all(isinstance(v, str) for v in cap.get(key, [])):
                raise CapabilityConfigError(f"capability {cap['id']}.{key} must be a list of strings")
        if cap["id"] in seen:
            raise CapabilityConfigError(f"duplicate capability id {cap['id']}")
        seen.add(cap["id"])
    return caps, raw


def build_capability_index(caps: list[dict], symbols: dict[str, dict], modules: set[str],
                           symbol_tests: dict[str, list[str]], doc_sections: list[dict], test_names: list[str],
                           max_tests: int = 100) -> dict:
    out = []
    qualnames = sorted(q for q in symbols if "@" not in q)
    for cap in caps:
        matched_symbols: dict[str, str] = {}
        unmatched = []
        for pattern in cap.get("symbols", []):
            hits = [q for q in qualnames if fnmatch.fnmatchcase(q, pattern)]
            if not hits:
                unmatched.append(pattern)
            for q in hits:
                matched_symbols.setdefault(q, f"symbol_pattern:{pattern}")
        present_modules = [m for m in cap.get("modules", []) if m in modules]
        unmatched += [f"module:{m}" for m in cap.get("modules", []) if m not in modules]
        for q in qualnames:
            if symbols[q]["module"] in present_modules and q not in matched_symbols:
                matched_symbols[q] = f"module:{symbols[q]['module']}"

        score: dict[str, int] = {}
        for q in matched_symbols:
            for node_id in symbol_tests.get(q, []):
                score[node_id] = score.get(node_id, 0) + 1
        ranked = sorted(score, key=lambda n: (-score[n], n))

        keywords = [k.lower() for k in cap.get("keywords", [])]
        docs = []
        for section in doc_sections:
            refs = set(section.get("resolved_refs", []))
            hits = sorted(refs & set(matched_symbols))
            if hits:
                docs.append({"id": section["id"], "path": section["path"], "title": section["title"],
                             "lines": [section["start_line"], section["own_end_line"]], "association": "api_reference",
                             "symbols": hits[:10]})
            elif any(k in section["title"].lower() for k in keywords):
                docs.append({"id": section["id"], "path": section["path"], "title": section["title"],
                             "lines": [section["start_line"], section["own_end_line"]],
                             "association": "heuristic_title_keyword"})
        name_tests = sorted(n for n in test_names if any(k.replace(" ", "_") in n.lower() for k in keywords))
        out.append({
            "id": cap["id"], "title": cap["title"], "definition": {k: cap.get(k, []) for k in
                                                                   ("modules", "symbols", "keywords")},
            "modules": present_modules,
            "symbols": [{"qualname": q, "matched_by": matched_symbols[q], "path": symbols[q]["path"],
                         "lines": [symbols[q]["start_line"], symbols[q]["end_line"]]} for q in sorted(matched_symbols)],
            "tests": {"by_static_reference": ranked[:max_tests], "total_by_static_reference": len(ranked),
                      "by_name_keyword_count": len(name_tests), "by_name_keyword_sample": name_tests[:20]},
            "documentation": docs,
            "unmatched_patterns": unmatched,
            "evidence_status": "supported_by_source" if matched_symbols else "no_source_evidence",
        })
    return {"note": "Capability areas are organizational categories, not feature tasks. Only symbols, tests and "
                    "documents actually found in the baseline are listed; unmatched patterns are reported.",
            "capabilities": out}
