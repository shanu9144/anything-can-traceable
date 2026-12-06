"""Feature discovery from repository intelligence, with deterministic candidate validation and diversity."""

from __future__ import annotations

import re

from ..intelligence.retrieval import Intelligence, tokens
from ..llm import prompts
from ..llm.client import LLMError
from ..llm.schemas import CANDIDATES_SCHEMA
from .models import INVALID_SOURCE_REF, SCOPE, sha256_json

BUGFIX_RE = re.compile(r"\b(fix(es|ed|ing)?|bug|regression|crash(es)?|incorrect(ly)?|broken|typo)\b", re.I)
NETWORK_RE = re.compile(r"\b(https?://|network|internet|http request|socket|credential|api[ -]?key|oauth|"
                        r"download|upload)\b", re.I)
UNSAFE_RE = re.compile(r"\b(exploit|malware|keylog|exfiltrat|bypass security|shell injection)\b", re.I)


def choose_areas(intel: Intelligence, pool_size: int, per_area: int) -> list[str]:
    """Rotate deterministically across evidence-backed areas so one broad area cannot monopolize a pool."""
    caps = [c for c in intel.capabilities.values() if c["evidence_status"] == "supported_by_source"]
    caps.sort(key=lambda c: c["id"])
    needed = min(len(caps), max(1, -(-pool_size // per_area)))
    # Prefer complementary areas; stable sort by id keeps identical inputs reproducible.
    preferred = ["commands", "options", "parameter-types", "context", "shell-completion", "help-formatting",
                 "terminal-interaction", "utilities", "testing", "configuration-defaults", "error-handling"]
    ordered = [x for x in preferred if x in {c["id"] for c in caps}]
    ordered += [c["id"] for c in caps if c["id"] not in ordered]
    return ordered[:needed]


def validate_candidate(proposal: dict, intel: Intelligence, inventory_paths: set[str],
                       max_complexity: str = "medium") -> tuple[list[str], list[dict]]:
    """Return (problems, validated_references). Any problem rejects the candidate."""
    problems: list[str] = []
    text = " ".join(str(proposal.get(k, "")) for k in ("title", "motivation", "proposed_behaviour"))
    if BUGFIX_RE.search(proposal.get("title", "")) or (
            BUGFIX_RE.search(text) and all(c["kind"] == "behaviour_change" for c in proposal["public_api_changes"])):
        problems.append(f"{SCOPE}: reads as a bug fix, not a new feature")
    if proposal.get("requires_network_or_credentials") or NETWORK_RE.search(text):
        problems.append(f"{SCOPE}: requires network access or credentials")
    if UNSAFE_RE.search(text):
        problems.append(f"{SCOPE}: unsafe behaviour")
    if proposal.get("depends_on_other_tasks"):
        problems.append(f"{SCOPE}: depends on another task")
    complexity_order = {"low": 0, "medium": 1, "high": 2}
    if complexity_order.get(proposal.get("complexity"), 99) > complexity_order.get(max_complexity, 1):
        problems.append(f"{SCOPE}: complexity {proposal.get('complexity')} is too broad for profile maximum {max_complexity}")
    for path in proposal["target_files"]:
        if not re.fullmatch(r"src/click/[a-z_][a-z0-9_/]*\.py", path) or ".." in path:
            problems.append(f"{SCOPE}: target file {path!r} outside src/click/")
    existing_targets = [p for p in proposal["target_files"] if p in inventory_paths]
    if not existing_targets:
        problems.append(f"{SCOPE}: no target file exists in the baseline")

    valid_refs = []
    for ref in proposal["source_references"]:
        resolved = intel.resolve_symbol(ref["symbol"])
        if resolved is None:
            problems.append(f"{INVALID_SOURCE_REF}: symbol {ref['symbol']!r} not in baseline index")
            continue
        sym = intel.symbols[resolved]
        if ref["path"] != sym["path"]:
            problems.append(f"{INVALID_SOURCE_REF}: {ref['symbol']} is in {sym['path']}, not {ref['path']}")
            continue
        start, end = ref.get("start_line"), ref.get("end_line")
        if start is not None and end is not None and (end < sym["start_line"] or start > sym["end_line"]):
            problems.append(f"{INVALID_SOURCE_REF}: lines {start}-{end} outside {resolved} "
                            f"({sym['start_line']}-{sym['end_line']})")
            continue
        valid_refs.append({"symbol": resolved, "path": sym["path"], "lines": [sym["start_line"], sym["end_line"]],
                           "claim": ref.get("claim")})
    return problems, valid_refs


def similarity(a: dict, b: dict) -> float:
    ta = set(tokens(a["title"] + " " + a["proposed_behaviour"]))
    tb = set(tokens(b["title"] + " " + b["proposed_behaviour"]))
    names_a = {c["name"].split(":")[-1].rsplit(".", 1)[-1] for c in a["public_api_changes"]}
    names_b = {c["name"].split(":")[-1].rsplit(".", 1)[-1] for c in b["public_api_changes"]}
    if names_a & names_b:
        return 1.0
    return len(ta & tb) / max(1, len(ta | tb))


def discover(intel: Intelligence, client, pool_size: int, per_area: int, avoid_titles: list[str],
             context_chars: int, record) -> list[dict]:
    """Ask the model for candidates per area; return raw validated-by-schema proposals with provenance."""
    proposals = []
    for area in choose_areas(intel, pool_size, per_area):
        bundle = intel.context(category=area, max_chars=context_chars)
        messages = prompts.discovery(intel.capabilities[area], bundle, per_area,
                                     avoid_titles + [p["title"] for p in proposals])
        try:
            reply, calls = client.complete_json(f"discovery:{area}", messages, CANDIDATES_SCHEMA)
        except LLMError as exc:
            if exc.category == "budget":
                raise
            record("discovery", area, {"bundle_request": bundle["request"], "error": str(exc)})
            continue
        record("discovery", area, {"bundle_request": bundle["request"], "bundle_items": {
            "symbols": [s["id"] for s in bundle["symbols"]], "tests": [t["node_id"] for t in bundle["tests"]],
            "documentation": [d["id"] for d in bundle["documentation"]]}, "reply": reply})
        for proposal in reply["candidates"][:per_area]:
            proposal["capability"] = area
            proposal["_provenance"] = {"stage": f"discovery:{area}", "request_ids": [c.request_id for c in calls],
                                       "context_intelligence_key": bundle["intelligence_key"]}
            proposals.append(proposal)
        if len(proposals) >= pool_size:
            break
    return proposals[:pool_size]


def candidate_id(proposal: dict) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", proposal["title"].lower()).strip("-")[:32].strip("-")
    return f"gen-{slug}-{sha256_json({k: proposal[k] for k in ('title', 'proposed_behaviour')})[:6]}"
