"""Deterministic context retrieval over repository-intelligence artifacts.

Snippets are read verbatim from the baseline commit's git blobs. When an item does not fit the budget it is
either represented by an explicitly labelled outline or listed as omitted; code is never cut silently.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .gitsource import CommitSnapshot, GitSourceError
from .relations import neighbours
from .upstream import SCREENING_LIMITATION

STOPWORDS = {"the", "and", "for", "with", "that", "this", "from", "into", "are", "was", "not", "but", "use", "how",
             "can", "when", "what", "which", "its", "has", "have", "add", "new", "support"}
RETRIEVAL_METHOD = ("deterministic: exact/qualified symbol resolution, module membership, configured capability "
                    "patterns, keyword matching on names/docstrings/headings, one-hop static relationship traversal; "
                    "ordering by (score desc, id asc); per-section budget shares, unused budget redistributed to "
                    "symbols")
SECTION_SHARES = {"symbols": 0.5, "related": 0.05, "tests": 0.25, "documentation": 0.2}


def tokens(text: str | None) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9]+", (text or "").lower().replace("_", " "))
    return sorted({w for w in words if len(w) >= 3 and w not in STOPWORDS})


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Intelligence:
    def __init__(self, artifact_dir: Path, repo: Path):
        load = lambda n: json.loads((Path(artifact_dir) / n).read_text(encoding="utf-8"))  # noqa: E731
        self.profile = load("repository_profile.json")
        self.symbol_index = load("symbol_index.json")
        self.dependency = load("dependency_index.json")
        self.tests = load("test_index.json")
        self.docs = load("documentation_index.json")
        self.capabilities = {c["id"]: c for c in load("capability_index.json")["capabilities"]}
        self.upstream = load("upstream_snapshot.json")
        self.commit = self.profile["baseline_commit"]
        self.snapshot = CommitSnapshot(repo, self.commit)
        self.symbols = {s["id"]: s for m in self.symbol_index["modules"] if m["path"].startswith("src/")
                        for s in m["symbols"]}
        self.modules = {m["module"]: m for m in self.symbol_index["modules"] if m["path"].startswith("src/")}
        self.public_api = self.dependency["public_api"]
        self.adjacency = neighbours(self.dependency)
        self.test_by_id = {t["node_id"]: t for t in self.tests["tests"]}
        self.symbol_tests: dict[str, list[tuple[str, str]]] = {}
        for t in self.tests["tests"]:
            for a in t["associations"]:
                self.symbol_tests.setdefault(a["symbol"], []).append((t["node_id"], a["type"]))
        self.symbol_docs: dict[str, list[tuple[str, str]]] = {}
        self.sections = {s["id"]: s for s in self.docs["sections"]}
        for s in self.docs["sections"]:
            for q in s["resolved_refs"]:
                self.symbol_docs.setdefault(q, []).append((s["id"], "api_reference"))
            for q in s.get("heuristic_mentions", []):
                self.symbol_docs.setdefault(q, []).append((s["id"], "heuristic_mention"))

    # ------------------------------------------------------------------ lookup
    def resolve_symbol(self, name: str) -> str | None:
        name = name.strip().removesuffix("()")
        if name in self.symbols:
            return name
        if name in self.public_api and self.public_api[name] in self.symbols:
            return self.public_api[name]
        for candidate in (f"click.{name}",):
            if candidate in self.public_api and self.public_api[candidate] in self.symbols:
                return self.public_api[candidate]
            if candidate in self.symbols:
                return candidate
        head, _, tail = name.rpartition(".")
        if head:
            base = self.resolve_symbol(head)
            if base and f"{base}.{tail}" in self.symbols:
                return f"{base}.{tail}"
        suffix = [q for q in self.symbols if q.endswith("." + name) and "<locals>" not in q and "@" not in q]
        return suffix[0] if len(suffix) == 1 else None

    def members(self, symbol_id: str) -> list[dict]:
        return sorted((s for s in self.symbols.values() if s["parent"] == symbol_id and "@" not in s["id"]),
                      key=lambda s: (s["start_line"], s["id"]))

    def inspect(self, name: str, include_source: bool = False) -> dict:
        qual = self.resolve_symbol(name)
        if qual is None:
            raise KeyError(name)
        sym = self.symbols[qual]
        refs_out = sorted({r["target"] for r in self.dependency["references"] if r["source"] == qual})
        refs_in = sorted({r["source"] for r in self.dependency["references"] if r["target"] == qual})
        data = {"query": name, "resolved": qual, "baseline_commit": self.commit,
                "public_names": sorted(k for k, v in self.public_api.items() if v == qual),
                "symbol": sym, "members": [{"id": m["id"], "kind": m["kind"], "lines": [m["start_line"],
                                                                                        m["end_line"]],
                                            "signature": m["signature"]} for m in self.members(qual)],
                "references_out": refs_out, "referenced_by": refs_in,
                "tests": [{"node_id": n, "association": a} for n, a in sorted(self.symbol_tests.get(qual, []))],
                "documentation": [{"id": d, "association": a, "title": self.sections[d]["title"]}
                                  for d, a in sorted(set(self.symbol_docs.get(qual, [])))]}
        if include_source:
            text = self.snapshot.lines(sym["path"], sym["start_line"], sym["end_line"])
            data["source"] = {"path": sym["path"], "lines": [sym["start_line"], sym["end_line"]], "text": text,
                              "sha256": _sha(text)}
        return data

    # ---------------------------------------------------------------- retrieval
    def _score_symbols(self, category, module, symbol, query_tokens) -> dict[str, tuple[float, list[str]]]:
        scores: dict[str, tuple[float, list[str]]] = {}

        def bump(q: str, amount: float, reason: str) -> None:
            # '@line' ids are non-runtime duplicates (e.g. @overload stubs); only an explicit request selects them.
            if q not in self.symbols or "<locals>" in q or ("@" in q and reason != "requested_symbol"):
                return
            score, reasons = scores.get(q, (0.0, []))
            scores[q] = (score + amount, reasons + [reason])

        if symbol:
            q = self.resolve_symbol(symbol)
            if q is None:
                raise KeyError(f"symbol {symbol!r} not found in baseline index")
            bump(q, 100, "requested_symbol")
        if module:
            if module not in self.modules:
                raise KeyError(f"module {module!r} not found in baseline index")
            for s in self.modules[module]["symbols"]:
                if s["parent"] is None and s["is_public"]:
                    bump(s["id"], 50, f"module:{module}")
        if category:
            if category not in self.capabilities:
                raise KeyError(f"capability {category!r} not configured; known: {sorted(self.capabilities)}")
            for s in self.capabilities[category]["symbols"]:
                sym = self.symbols.get(s["qualname"])
                if sym and sym["is_public"]:
                    bump(s["qualname"], 30 + (5 if sym["parent"] is None else 0), f"capability:{category}")
        if query_tokens:
            for q, sym in self.symbols.items():
                if not sym["is_public"] or "<locals>" in q:
                    continue
                name_t, doc_t = set(tokens(sym["name"])), set(tokens((sym["docstring"] or "")[:600]))
                hits = 3 * len(name_t & set(query_tokens)) + len(doc_t & set(query_tokens))
                if hits:
                    bump(q, 4 * hits + (2 if sym["parent"] is None else 0), "keyword")
        seeds = sorted(scores, key=lambda q: (-scores[q][0], q))[:5]
        for seed in seeds:
            # A class seed also inherits the static relations of its own members.
            sources = [seed] + [k for k in self.adjacency if k.startswith(seed + ".") and "<locals>" not in k]
            related = sorted({o for s in sources for o in self.adjacency.get(s, ())})
            for other in related:
                if other in self.symbols and other not in seeds and not other.startswith(seed + "."):
                    bump(other, min(10.0, scores[seed][0] * 0.1), f"related_to:{seed}")
        return scores

    def context(self, category: str | None = None, module: str | None = None, symbol: str | None = None,
                query: str | None = None, max_chars: int = 12000) -> dict:
        if not any((category, module, symbol, query)):
            raise ValueError("provide at least one of category, module, symbol or query")
        query_tokens = tokens(query) if query else []
        if category:
            query_tokens = sorted(set(query_tokens) | set(tokens(" ".join(
                self.capabilities.get(category, {}).get("definition", {}).get("keywords", [])))))
        scores = self._score_symbols(category, module, symbol, query_tokens)
        ranked = sorted(scores, key=lambda q: (-scores[q][0], q))

        bundle = {"baseline_commit": self.commit, "repository_url": self.profile["repository_url"],
                  "request": {"category": category, "module": module, "symbol": symbol, "query": query,
                              "max_chars": max_chars, "query_tokens": query_tokens},
                  "retrieval_method": RETRIEVAL_METHOD, "intelligence_key": self.profile["cache_key"],
                  "symbols": [], "related": [], "tests": [], "documentation": [], "upstream": None, "omitted": [],
                  "budget": {"max_chars": max_chars, "unit": "characters of JSON-serialized content items"}}
        used = 0
        section_used = {"symbols": 0, "related": 0, "tests": 0, "documentation": 0}
        caps = {s: int(max_chars * share) for s, share in SECTION_SHARES.items()}
        bundle["budget"]["section_shares"] = SECTION_SHARES

        def add(section: str, item: dict, capped: bool = True) -> bool:
            nonlocal used
            size = len(json.dumps(item, ensure_ascii=False))
            if used + size > max_chars or (capped and section_used[section] + size > caps[section]):
                return False
            bundle[section].append(item)
            used += size
            section_used[section] += size
            return True

        def add_symbol(q: str, capped: bool) -> bool:
            sym = self.symbols[q]
            score, reasons = scores[q]
            base = {"id": q, "kind": sym["kind"], "path": sym["path"], "lines": [sym["start_line"], sym["end_line"]],
                    "signature": sym["signature"], "score": round(score, 3), "reasons": sorted(set(reasons))}
            full = self.snapshot.lines(sym["path"], sym["start_line"], sym["end_line"])
            if add("symbols", {**base, "representation": "full_source", "text": full, "text_sha256": _sha(full)},
                   capped):
                return True
            header_end = max(sym["start_line"], sym["body_start_line"] - 1)
            header = self.snapshot.lines(sym["path"], sym["start_line"], header_end)
            outline = {**base, "representation": "outline", "text": header, "text_lines": [sym["start_line"],
                                                                                          header_end],
                       "text_sha256": _sha(header), "docstring": sym["docstring"],
                       "members": [m["id"].rsplit(".", 1)[-1] for m in self.members(q)][:60],
                       "note": f"Full source ({sym['end_line'] - sym['start_line'] + 1} lines) omitted to respect "
                               f"the budget; only the verbatim declaration lines are included. "
                               f"Use `repo inspect --symbol {q} --source` for the full text."}
            return add("symbols", outline, capped)

        deferred_symbols = [q for q in ranked[:25]
                            if not add_symbol(q, capped="requested_symbol" not in scores[q][1])]

        selected = [s["id"] for s in bundle["symbols"]]
        for q in selected:
            for m in self.members(q)[:40]:
                if m["is_public"] and m["id"] not in selected:
                    if not add("related", {"id": m["id"], "relation": "member_of", "of": q,
                                           "lines": [m["start_line"], m["end_line"]], "signature": m["signature"]}):
                        bundle["omitted"].append({"id": m["id"], "section": "related", "reason": "budget"})
                        break

        test_scores: dict[str, float] = {}
        test_basis: dict[str, set[str]] = {}
        for rank, q in enumerate(selected):
            name_tokens = set(tokens(self.symbols[q]["name"]))
            for node_id, kind in self.symbol_tests.get(q, []):
                t = self.test_by_id[node_id]
                weight = 2.0 if kind == "static_reference" else 1.0
                # Focused tests (few associated symbols) and name matches rank above broad integration tests.
                focus = 1.0 / max(1, len(t["associations"])) ** 0.5
                named = 1.0 if name_tokens & set(tokens(t["function"])) else 0.0
                test_scores[node_id] = test_scores.get(node_id, 0) + (weight * focus + named) / (1 + rank)
                test_basis.setdefault(node_id, set()).add(kind)
        if query_tokens:
            for t in self.tests["tests"]:
                hits = len(set(query_tokens) & set(tokens(t["function"])))
                if hits:
                    test_scores[t["node_id"]] = test_scores.get(t["node_id"], 0) + 0.5 * hits
                    test_basis.setdefault(t["node_id"], set()).add("heuristic_query_test_name")
        seen_functions = set()
        for node_id in sorted(test_scores, key=lambda n: (-test_scores[n], n))[:30]:
            t = self.test_by_id[node_id]
            key = (t["path"], t["class"], t["function"])
            item = {"node_id": node_id, "path": t["path"], "lines": [t["location"]["start_line"],
                                                                      t["location"]["end_line"]]
                    if t["location"] else None, "baseline_outcome": t["baseline_outcome"],
                    "selected_by": sorted(test_basis.get(node_id, ())),
                    "associated_symbols": sorted(a["symbol"] for a in t["associations"] if a["symbol"] in selected)}
            if t["location"] and key not in seen_functions and len(seen_functions) < 4:
                text = self.snapshot.lines(t["path"], t["location"]["start_line"], t["location"]["end_line"])
                with_text = {**item, "text": text, "text_sha256": _sha(text)}
                if add("tests", with_text):
                    seen_functions.add(key)
                    continue
            if not add("tests", item):
                bundle["omitted"].append({"id": node_id, "section": "tests", "reason": "budget"})

        doc_scores: dict[str, float] = {}
        for rank, q in enumerate(selected):
            for sec_id, kind in self.symbol_docs.get(q, []):
                doc_scores[sec_id] = doc_scores.get(sec_id, 0) + (3.0 if kind == "api_reference" else 1.0) / (1 + rank)
        if category:
            for d in self.capabilities[category]["documentation"]:
                doc_scores[d["id"]] = doc_scores.get(d["id"], 0) + (2.0 if d["association"] == "api_reference" else 1.0)
        for sec in self.docs["sections"]:
            hits = len(set(tokens(sec["title"])) & set(query_tokens))
            if hits:
                doc_scores[sec["id"]] = doc_scores.get(sec["id"], 0) + 2.0 * hits
        for sec_id in sorted(doc_scores, key=lambda d: (-doc_scores[d], d))[:12]:
            sec = self.sections[sec_id]
            base = {"id": sec_id, "path": sec["path"], "title": sec["title"], "heading_path": sec["heading_path"],
                    "lines": [sec["start_line"], sec["own_end_line"]], "score": round(doc_scores[sec_id], 3)}
            text = self.snapshot.lines(sec["path"], sec["start_line"], sec["own_end_line"])
            if add("documentation", {**base, "representation": "full_section", "text": text,
                                     "text_sha256": _sha(text)}):
                continue
            if not add("documentation", {**base, "representation": "summary", "summary": sec["summary"],
                                         "note": "Section text omitted for budget; summary is the first paragraph."}):
                bundle["omitted"].append({"id": sec_id, "section": "documentation", "reason": "budget"})

        terms = sorted(set(query_tokens) | {self.symbols[q]["name"].lower() for q in selected[:5]})
        bundle["upstream"] = self.screen(terms, limit=10)
        # Second pass: hand budget left unused by other sections to deferred symbols (still never over max).
        for q in deferred_symbols:
            if not add_symbol(q, capped=False):
                bundle["omitted"].append({"id": q, "section": "symbols", "reason": "budget"})
        bundle["budget"]["used_chars"] = used
        bundle["budget"]["section_used"] = section_used
        return bundle

    def screen(self, terms: list[str], limit: int = 20) -> dict:
        up = self.upstream
        result = {"access": up.get("access"), "upstream_sha": up.get("sha"), "ref": up.get("ref"),
                  "limitation": SCREENING_LIMITATION, "symbols": [], "changelog_entries": [],
                  "documentation_sections": []}
        if not up.get("sha"):
            result["status"] = "upstream unavailable; novelty NOT screened"
            return result
        terms = [t.lower() for t in terms if t]

        def hit(text: str | None) -> int:
            low = (text or "").lower()
            return sum(t in low for t in terms)

        syms = [(hit(s["id"].rsplit(".", 1)[-1]) * 2 + hit(s.get("docstring")), s) for s in up["symbols"]
                if s["state"] != "same_as_baseline"]
        result["symbols"] = [{**s, "match_score": score} for score, s in
                             sorted(syms, key=lambda x: (-x[0], x[1]["id"])) if score][:limit]
        logs = [(hit(e["text"]), e) for e in up["changelog_entries"] if e["state"] == "added_upstream"]
        result["changelog_entries"] = [{"id": e["id"], "version": e["version"], "lines": [e["start_line"],
                                                                                           e["end_line"]],
                                        "text": e["text"], "match_score": score}
                                       for score, e in sorted(logs, key=lambda x: (-x[0], x[1]["id"])) if score][:limit]
        docs = [(hit(d["title"]) * 2 + hit(d["summary"]), d) for d in up["documentation_sections"]
                if d["file_changed_since_baseline"]]
        result["documentation_sections"] = [{"id": d["id"], "path": d["path"], "title": d["title"],
                                             "lines": d["lines"], "match_score": score}
                                            for score, d in sorted(docs, key=lambda x: (-x[0], x[1]["id"])) if score][
                                           :limit]
        result["status"] = "screened (structural/keyword only)"
        return result


def verify_bundle(bundle: dict, intel: Intelligence, phase0_test_ids: set[str]) -> dict:
    """Independently re-check a context bundle against the git commit and indexes."""
    fresh = CommitSnapshot(intel.snapshot.repo, bundle["baseline_commit"])
    checks = []

    def check(name: str, ok: bool, detail=None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    check("baseline_commit", bundle["baseline_commit"] == intel.commit, bundle["baseline_commit"])
    for item in bundle["symbols"]:
        sym = intel.symbols.get(item["id"])
        check(f"symbol_exists:{item['id']}", sym is not None)
        if sym is None:
            continue
        check(f"symbol_lines:{item['id']}", item["lines"] == [sym["start_line"], sym["end_line"]], item["lines"])
        start, end = item.get("text_lines", item["lines"])
        try:
            text = fresh.lines(item["path"], start, end)
        except GitSourceError as exc:
            check(f"snippet_matches_commit:{item['id']}", False, str(exc))
            continue
        check(f"snippet_matches_commit:{item['id']}", text == item["text"] and _sha(text) == item["text_sha256"])
    for item in bundle["tests"]:
        check(f"test_exists:{item['node_id']}", item["node_id"] in phase0_test_ids)
        if "text" in item:
            text = fresh.lines(item["path"], *item["lines"])
            check(f"test_snippet_matches_commit:{item['node_id']}", text == item["text"])
    for item in bundle["documentation"]:
        if "text" in item:
            text = fresh.lines(item["path"], *item["lines"])
            check(f"doc_snippet_matches_commit:{item['id']}", text == item["text"])
    used = sum(len(json.dumps(i, ensure_ascii=False)) for sec in ("symbols", "related", "tests", "documentation")
               for i in bundle[sec])
    check("budget_respected", used <= bundle["budget"]["max_chars"] and used == bundle["budget"]["used_chars"],
          {"recomputed": used, "reported": bundle["budget"]["used_chars"], "max": bundle["budget"]["max_chars"]})
    return {"ok": all(c["ok"] for c in checks), "checks": checks,
            "summary": {"checks": len(checks), "failed": [c["check"] for c in checks if not c["ok"]]}}
