"""Mechanical quality gates G01-G18 and the deterministic verdict rule."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable

PASS, FAIL, BLOCKED, ERROR, NOT_RUN = "PASS", "FAIL", "BLOCKED", "ERROR", "NOT_RUN"
STATUSES = (PASS, FAIL, BLOCKED, ERROR, NOT_RUN)

GATE_NAMES = {
    "G01": "Package structure integrity",
    "G02": "Valid Harbor configuration",
    "G03": "Correct repository and baseline commit",
    "G04": "Verified Phase 0 baseline evidence",
    "G05": "Reference patch applies cleanly",
    "G06": "Feature and regression test inventory integrity",
    "G07": "NOP executes without environmental errors",
    "G08": "NOP reward equals 0.0",
    "G09": "NOP regression tests retain expected baseline outcomes",
    "G10": "Required feature tests fail on the baseline for behavioural reasons",
    "G11": "Oracle executes without environmental errors",
    "G12": "Oracle reward equals 1.0",
    "G13": "All required Oracle feature tests pass",
    "G14": "All required Oracle regression tests pass",
    "G15": "Harbor rewards match independently recomputed rewards",
    "G16": "Evidence and package integrity are preserved",
    "G17": "Reference implementation does not modify tests, verifier or reward handling",
    "G18": "Static package isolation detects no solution or verifier leakage",
}
MANDATORY = tuple(GATE_NAMES)

MECHANICAL_PASS, MECHANICAL_FAIL, INCOMPLETE = "MECHANICAL_PASS", "MECHANICAL_FAIL", "INCOMPLETE"


@dataclass
class Gate:
    id: str
    name: str
    status: str
    expected: object = None
    observed: object = None
    evidence: list[str] = field(default_factory=list)
    explanation: str | None = None
    duration_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"invalid gate status {self.status!r}")
        if self.id not in GATE_NAMES:
            raise ValueError(f"unknown gate {self.id!r}")


def gate(gate_id: str, status: str, expected=None, observed=None, evidence=None, explanation=None,
         duration=None) -> Gate:
    return Gate(gate_id, GATE_NAMES[gate_id], status, expected, observed, list(evidence or []),
                explanation, duration)


def check(gate_id: str, condition: bool, expected, observed, evidence=None, failure: str | None = None,
          duration=None) -> Gate:
    return gate(gate_id, PASS if condition else FAIL, expected, observed, evidence,
                None if condition else failure, duration)


def not_run(gate_id: str, because: str) -> Gate:
    return gate(gate_id, NOT_RUN, explanation=because)


def guarded(gate_id: str, fn: Callable[[], Gate]) -> Gate:
    """Unexpected exceptions in gate logic become ERROR, never PASS."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - deliberate: any defect must surface as ERROR
        return gate(gate_id, ERROR, explanation=f"{type(exc).__name__}: {exc}")


def verdict(gates: list[Gate]) -> dict:
    """Any FAIL -> MECHANICAL_FAIL; otherwise any non-PASS or missing gate -> INCOMPLETE."""
    by_id = {g.id: g for g in gates}
    missing = [g for g in MANDATORY if g not in by_id]
    failed = sorted(g.id for g in gates if g.status == FAIL)
    unresolved = sorted(g.id for g in gates if g.status in (BLOCKED, ERROR, NOT_RUN))
    if failed:
        outcome = MECHANICAL_FAIL
    elif missing or unresolved:
        outcome = INCOMPLETE
    else:
        outcome = MECHANICAL_PASS
    return {
        "verdict": outcome,
        "failed_gates": failed,
        "unresolved_gates": unresolved,
        "missing_gates": missing,
        "scope": "Mechanical verification only. Not a global acceptance decision; "
                 "novelty, diversity and AI audit belong to later phases.",
    }


def gates_to_json(gates: list[Gate]) -> list[dict]:
    return [asdict(g) for g in gates]
