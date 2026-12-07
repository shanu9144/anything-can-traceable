"""Novelty screening: deterministic baseline/upstream/duplicate checks plus a labelled model-based review."""

from __future__ import annotations

import re

from ..intelligence.retrieval import Intelligence, tokens
from ..llm import prompts
from ..llm.schemas import NOVELTY_REVIEW_SCHEMA
from .discovery import similarity
from .models import DUPLICATE, FEATURE_EXISTS, NOVELTY_CONCERN

DUPLICATE_THRESHOLD = 0.6


def _split_api_name(name: str) -> tuple[str, str | None]:
    """'click.core.Option.__init__:show_x' -> ('click.core.Option.__init__', 'show_x')."""
    target, _, param = name.partition(":")
    return target.strip().removesuffix("()"), (param.strip() or None)


def deterministic_checks(proposal: dict, intel: Intelligence, others: list[dict], known: list[dict]) -> dict:
    """Exact-match/structural evidence. 'blocking' findings reject; 'concerns' are recorded."""
    blocking, concerns, evidence = [], [], []
    current = " ".join(proposal.get("current_behaviour", "").lower().split())
    proposed = " ".join(proposal.get("proposed_behaviour", "").lower().split())
    if not current or not proposed or current == proposed:
        blocking.append(f"{FEATURE_EXISTS}: current and requested behaviour are not clearly distinguished")
    upstream = intel.upstream
    up_by_id = {s["id"]: s for s in upstream.get("symbols", [])}
    for change in proposal["public_api_changes"]:
        target, param = _split_api_name(change["name"])
        if change["kind"] == "behaviour_change":
            continue
        if param is None:
            existing = intel.resolve_symbol(target)
            if existing:
                blocking.append(f"{FEATURE_EXISTS}: {target} already exists in baseline as {existing}")
            leaf = target.rsplit(".", 1)[-1]
            up_hits = [s for s in up_by_id.values() if s["id"].rsplit(".", 1)[-1] == leaf]
            for s in up_hits:
                evidence.append({"upstream_symbol": s["id"], "state": s["state"], "path": s["path"],
                                 "lines": s["lines"]})
                if s["state"] != "same_as_baseline" and s["id"].split(".")[-2:] == target.split(".")[-2:]:
                    blocking.append(f"{FEATURE_EXISTS}: {s['id']} exists upstream ({s['state']})")
        else:
            owner = intel.resolve_symbol(target)
            if owner and any(p["name"] == param for p in intel.symbols[owner].get("parameters", [])):
                blocking.append(f"{FEATURE_EXISTS}: parameter {param!r} already exists on {owner}")
            up = up_by_id.get(owner or target)
            if up and re.search(rf"\b{re.escape(param)}\b", up.get("signature") or ""):
                blocking.append(f"{FEATURE_EXISTS}: parameter {param!r} exists upstream on {up['id']}")
    terms = sorted(set(tokens(proposal["title"])) | {
        _split_api_name(c["name"])[1] or _split_api_name(c["name"])[0].rsplit(".", 1)[-1]
        for c in proposal["public_api_changes"]})
    screen = intel.screen(terms, limit=8)
    for entry in screen.get("changelog_entries", []):
        if entry["match_score"] >= 2:
            concerns.append(f"{NOVELTY_CONCERN}: upstream changelog {entry['id']} mentions {entry['text'][:120]!r}")
    for other in others:
        score = similarity(proposal, other)
        if score >= DUPLICATE_THRESHOLD:
            blocking.append(f"{DUPLICATE}: similar ({score:.2f}) to candidate {other['title']!r}")
    for prior in known:
        score = similarity(proposal, prior)
        if score >= DUPLICATE_THRESHOLD:
            blocking.append(f"{DUPLICATE}: similar ({score:.2f}) to previously verified/known task {prior['title']!r}")
    return {"blocking": blocking, "concerns": concerns, "evidence": evidence,
            "screen": {k: screen.get(k) for k in ("access", "upstream_sha", "status")},
            "screen_hits": {"symbols": [s["id"] for s in screen.get("symbols", [])],
                            "changelog_entries": [e["id"] for e in screen.get("changelog_entries", [])],
                            "documentation_sections": [d["id"] for d in screen.get("documentation_sections", [])]},
            "limitation": screen.get("limitation")}


def model_review(proposal: dict, intel: Intelligence, client) -> dict:
    """Compare the proposal against retrieved baseline implementation, docs, tests, and upstream evidence."""
    terms = set(tokens(proposal["title"] + " " + proposal["proposed_behaviour"]))
    baseline_hits = []
    for q, sym in sorted(intel.symbols.items()):
        if sym["is_public"] and "<locals>" not in q and set(tokens(sym["name"])) & terms:
            baseline_hits.append({"symbol": q, "signature": sym["signature"],
                                  "doc": (sym["docstring"] or "")[:160]})
    screen = intel.screen(sorted(terms), limit=10)
    upstream_hits = {"symbols": [{"id": s["id"], "state": s["state"], "signature": s.get("signature")}
                                 for s in screen.get("symbols", [])],
                     "changelog": [e["text"][:300] for e in screen.get("changelog_entries", [])]}
    context = intel.context(query=proposal["title"] + " " + proposal["current_behaviour"] + " " +
                            proposal["proposed_behaviour"], max_chars=4000)
    baseline_context = {
        "symbols": [{"id": s["id"], "signature": s.get("signature"), "text": s.get("text", "")[:1200]}
                    for s in context.get("symbols", [])[:5]],
        "existing_tests": [{"id": t["node_id"], "text": t.get("text", "")[:1000]}
                            for t in context.get("tests", [])[:5]],
        "documentation": [{"id": d["id"], "title": d["title"], "text": d.get("text", "")[:1200]}
                          for d in context.get("documentation", [])[:5]],
    }
    reply, calls = client.complete_json("novelty_review", prompts.novelty_review(
        proposal, upstream_hits, baseline_hits[:25], baseline_context), NOVELTY_REVIEW_SCHEMA)
    return {"method": "model_semantic_review (not proof)", "verdict": reply["verdict"],
            "reasoning": reply["reasoning"], "concerns": reply["concerns"],
            "request_ids": [c.request_id for c in calls], "evidence_shown": {
                "baseline_symbols": [h["symbol"] for h in baseline_hits[:25]], "baseline_context": baseline_context,
                "upstream": upstream_hits}}
