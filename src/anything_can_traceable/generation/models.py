"""Candidate model and the deterministic generation state machine."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

DISCOVERED = "DISCOVERED"
SCREENED = "SCREENED"
SPECIFIED = "SPECIFIED"
TESTS_GENERATED = "TESTS_GENERATED"
SOLUTION_GENERATED = "SOLUTION_GENERATED"
PACKAGED = "PACKAGED"
MECHANICAL_RUNNING = "MECHANICAL_RUNNING"
MECHANICAL_PASS = "MECHANICAL_PASS"
MECHANICAL_FAIL = "MECHANICAL_FAIL"
REPAIR_PENDING = "REPAIR_PENDING"
REJECTED = "REJECTED"
BLOCKED = "BLOCKED"
PENDING_AUDIT = "PENDING_AUDIT"
MUTATION_PENDING = "MUTATION_PENDING"
MUTATION_FAIL = "MUTATION_FAIL"
REJECTED_MECHANICAL = "REJECTED_MECHANICAL"
REJECTED_SEMANTIC = "REJECTED_SEMANTIC"
VERIFIED = "VERIFIED"

TERMINAL = {REJECTED, BLOCKED, MUTATION_FAIL, PENDING_AUDIT, REJECTED_MECHANICAL, REJECTED_SEMANTIC, VERIFIED}
TRANSITIONS = {
    DISCOVERED: {SCREENED, REJECTED, BLOCKED},
    SCREENED: {SPECIFIED, REJECTED, BLOCKED},
    SPECIFIED: {TESTS_GENERATED, REJECTED, BLOCKED},
    TESTS_GENERATED: {SOLUTION_GENERATED, REPAIR_PENDING, REJECTED, BLOCKED},
    SOLUTION_GENERATED: {PACKAGED, REPAIR_PENDING, REJECTED, BLOCKED},
    PACKAGED: {MECHANICAL_RUNNING, REJECTED, BLOCKED},
    MECHANICAL_RUNNING: {MECHANICAL_PASS, MECHANICAL_FAIL, BLOCKED},
    MECHANICAL_FAIL: {REPAIR_PENDING, REJECTED, BLOCKED},
    REPAIR_PENDING: {SOLUTION_GENERATED, TESTS_GENERATED, REJECTED, BLOCKED},
    MECHANICAL_PASS: {MUTATION_PENDING, PENDING_AUDIT},
    MUTATION_PENDING: {MUTATION_FAIL, PENDING_AUDIT, BLOCKED},
    PENDING_AUDIT: {VERIFIED, REJECTED_SEMANTIC, REJECTED_MECHANICAL},
}
# Only the orchestrator's verdict-reading step may pass this token; model output never reaches it.
_ORCHESTRATOR = object()

# Failure categories used for repair routing and rejection reasons.
STRUCTURED_RESPONSE = "structured_response_error"
INVALID_SYNTAX = "invalid_generated_syntax"
INVALID_SOURCE_REF = "invalid_source_reference"
PATCH_FAILURE = "patch_application_failure"
BROKEN_COLLECTION = "broken_test_collection"
FEATURE_EXISTS = "feature_already_exists"
ORACLE_FAILURE = "oracle_implementation_failure"
REGRESSION_FAILURE = "regression_failure"
ENVIRONMENT_FAILURE = "environmental_failure"
EVIDENCE_INCONSISTENCY = "evidence_inconsistency"
NOVELTY_CONCERN = "novelty_concern"
DUPLICATE = "duplicate_candidate"
SCOPE = "out_of_scope_candidate"


class TransitionError(RuntimeError):
    pass


def sha256_json(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
                         ).hexdigest()


@dataclass
class Candidate:
    id: str
    capability: str
    proposal: dict
    state: str = DISCOVERED
    revision: int = 1
    history: list[dict] = field(default_factory=list)
    rejection: dict | None = None
    spec_sha256: str | None = None
    tests_sha256: str | None = None
    patch_sha256: str | None = None
    task_id: str | None = None
    package_digest: str | None = None
    verification_runs: list[str] = field(default_factory=list)
    test_attempts: int = 0
    solution_attempts: int = 0
    repairs: list[dict] = field(default_factory=list)
    notes: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "Candidate":
        return cls(**data)


def transition(candidate: Candidate, new_state: str, reason: str, token: object = None, **details) -> dict:
    allowed = TRANSITIONS.get(candidate.state, set())
    if new_state not in allowed:
        raise TransitionError(f"{candidate.id}: illegal transition {candidate.state} -> {new_state}")
    if new_state == MECHANICAL_PASS and token is not _ORCHESTRATOR:
        raise TransitionError("MECHANICAL_PASS can only be assigned by the verdict reader")
    event = {"ts": datetime.now(timezone.utc).isoformat(), "candidate": candidate.id, "revision": candidate.revision,
             "from": candidate.state, "to": new_state, "reason": reason, **details}
    candidate.state = new_state
    candidate.history.append(event)
    if new_state in (REJECTED, BLOCKED):
        candidate.rejection = {"state": new_state, "reason": reason, **details}
    return event


def route_mechanical_failure(verdict: dict) -> tuple[str, str]:
    """Map failed/unresolved Phase 1 gates to (terminal state, category). Infrastructure never changes the spec."""
    failed = set(verdict.get("failed_gates", [])) | set(verdict.get("unresolved_gates", [])) | set(
        verdict.get("missing_gates", []))
    if not verdict:
        return BLOCKED, EVIDENCE_INCONSISTENCY
    if failed & {"G07", "G11"}:
        return BLOCKED, ENVIRONMENT_FAILURE
    if failed & {"G15", "G16"}:
        return BLOCKED, EVIDENCE_INCONSISTENCY
    if failed & {"G08", "G10"}:
        return REJECTED, FEATURE_EXISTS
    if failed & {"G14"}:
        return REJECTED, REGRESSION_FAILURE
    if failed & {"G12", "G13"}:
        return REJECTED, ORACLE_FAILURE
    return REJECTED, "mechanical_gate_failure"


def mark_mechanical(candidate: Candidate, verdict: dict) -> dict:
    """Read a Phase 1 verdict.json; the only path to MECHANICAL_PASS."""
    if verdict.get("verdict") == "MECHANICAL_PASS" and verdict.get("task_id") == candidate.task_id \
            and verdict.get("package_digest") == candidate.package_digest:
        return transition(candidate, MECHANICAL_PASS, "all mandatory mechanical gates passed", _ORCHESTRATOR,
                          verdict=verdict.get("verdict"))
    return transition(candidate, MECHANICAL_FAIL, "mechanical verdict not PASS or not for this package",
                      verdict=verdict.get("verdict"), failed_gates=verdict.get("failed_gates"),
                      unresolved_gates=verdict.get("unresolved_gates"))


def apply_audit_result(candidate: Candidate, result: dict) -> dict | None:
    """Orchestrator-owned bridge for a future pipeline audit stage; model text never sets state directly."""
    if candidate.state == MECHANICAL_FAIL or candidate.state not in (PENDING_AUDIT,):
        return None
    decision = result.get("decision")
    if decision == "VERIFIED":
        return transition(candidate, VERIFIED, "independent audit passed", audit_run=result.get("audit_run"))
    if decision == "REJECTED_SEMANTIC":
        return transition(candidate, REJECTED_SEMANTIC, "independent audit failed", audit_run=result.get("audit_run"))
    if decision == "REJECTED_MECHANICAL":
        return transition(candidate, REJECTED_MECHANICAL, "mechanical eligibility failed",
                           audit_run=result.get("audit_run"))
    return None
