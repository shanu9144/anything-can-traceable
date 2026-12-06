"""Host-side readers for verifier artifacts produced inside the Harbor trial."""

from __future__ import annotations

import json
from pathlib import Path

from ..pytest_report import ReportError, parse_junit_xml

NOT_RUN = "not_run"
# Outcomes the in-container recorder may claim; anything else is malformed.
KNOWN_OUTCOMES = {"passed", "failed", "error", "skipped", "xfailed", "xpassed", "missing", "collection_error"}


class ArtifactError(ValueError):
    pass


def load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ArtifactError(f"missing artifact {path}") from exc
    except (OSError, ValueError) as exc:
        raise ArtifactError(f"malformed artifact {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ArtifactError(f"malformed artifact {path}: expected a JSON object")
    return data


def claimed_outcomes(results_doc: dict, required: list[str]) -> dict[str, str]:
    """Outcomes as claimed by the in-container verifier, validated for shape."""
    results = results_doc.get("results")
    if not isinstance(results, dict):
        raise ArtifactError("results document has no 'results' mapping")
    out = {}
    for test_id in required:
        entry = results.get(test_id)
        if not isinstance(entry, dict) or entry.get("outcome") not in KNOWN_OUTCOMES:
            raise ArtifactError(f"no valid claimed outcome for {test_id}")
        out[test_id] = entry["outcome"]
    extra = set(results) - set(required)
    if extra:
        raise ArtifactError(f"results contain unrequested test IDs: {sorted(extra)[:5]}")
    return out


def junit_outcomes(junit_path: Path, required: list[str]) -> dict[str, str]:
    """Outcomes derived independently from raw JUnit XML; absent tests are 'not_run'."""
    if not Path(junit_path).exists():
        return {test_id: NOT_RUN for test_id in required}
    try:
        report = parse_junit_xml(Path(junit_path))
    except ReportError as exc:
        raise ArtifactError(str(exc)) from exc
    seen: dict[str, str] = {}
    for case in report.cases:
        # A teardown error is reported as an extra <testcase>; the worst outcome wins.
        if case.node_id in seen and seen[case.node_id] != "passed":
            continue
        seen[case.node_id] = case.outcome
    return {test_id: seen.get(test_id, NOT_RUN) for test_id in required}


def normalize(outcome: str) -> str:
    """Map outcomes onto what JUnit XML can distinguish, for claim-vs-raw comparison."""
    return {"missing": NOT_RUN, "collection_error": NOT_RUN, "xpassed": "passed"}.get(outcome, outcome)


def count(outcomes: dict[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for outcome in outcomes.values():
        counts[outcome] = counts.get(outcome, 0) + 1
    return dict(sorted(counts.items()))
