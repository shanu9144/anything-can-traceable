from pathlib import Path

import pytest

from anything_can_traceable.config import Config
from anything_can_traceable.generation.models import (Candidate, MECHANICAL_PASS, MUTATION_PENDING,
    PENDING_AUDIT, VERIFIED, TransitionError, apply_audit_result, transition)
from anything_can_traceable.generation.pipeline import PROFILE_DEFAULTS, generation_settings
from anything_can_traceable.evidence.manifest import sha256_file, write_manifest
from anything_can_traceable.packaging import package_snapshot
from anything_can_traceable.reporting import ReportError, _generation_data, _html_report, _inside_runs, create_report
from anything_can_traceable import audit as audit_module
from anything_can_traceable.llm.client import LLMError
from anything_can_traceable.publishing import PublishError, publish_verified_run
from anything_can_traceable.verification.mutation import (classify_mutation, generate_mutations,
    mutation_score)


def test_generation_profiles_are_bounded_and_distinct():
    cfg = Config()
    constrained = generation_settings(cfg, "constrained")
    advanced = generation_settings(cfg, "advanced")
    assert constrained.max_complexity == "low"
    assert constrained.max_candidates < advanced.max_candidates
    assert advanced.max_implementation_bytes > constrained.max_implementation_bytes
    assert set(PROFILE_DEFAULTS) == {"constrained", "standard", "advanced"}


def test_candidate_acceptance_requires_mechanical_pass_then_audit():
    candidate = Candidate("gen-a", "utilities", {})
    with pytest.raises(TransitionError):
        transition(candidate, MUTATION_PENDING, "skip mechanical verification")
    candidate.state = MECHANICAL_PASS  # state is already set only by the orchestrator in production.
    transition(candidate, MUTATION_PENDING, "mutation starts")
    transition(candidate, PENDING_AUDIT, "mutation complete")
    transition(candidate, VERIFIED, "audit pass")
    assert candidate.state == "VERIFIED"


@pytest.mark.parametrize(("feature_status", "outcomes", "regression_status", "expected"), [
    ("succeeded", {"test_a": "failed"}, "succeeded", "KILLED"),
    ("failed", {"test_a": "passed"}, "succeeded", "SURVIVED"),
    ("failed", {"test_a": "error"}, "succeeded", "UNRESOLVED"),
    ("succeeded", {}, "succeeded", "UNRESOLVED"),
    ("timeout", {"test_a": "failed"}, "succeeded", "TIMEOUT"),
    ("failed", {"test_a": "failed"}, "environment_error", "ENVIRONMENT_ERROR"),
])
def test_mutation_classification_requires_complete_behavioral_evidence(
        feature_status, outcomes, regression_status, expected):
    assert classify_mutation(feature_status, outcomes, ["test_a"], regression_status) == expected


def test_mutation_score_excludes_unresolved_and_invalid_mutants():
    result = mutation_score([{"outcome": "KILLED"}, {"outcome": "SURVIVED"},
                             {"outcome": "UNRESOLVED"}, {"outcome": "INVALID"}])
    assert result["counts"]["UNRESOLVED"] == 1
    assert result["denominator"] == 2
    assert result["score"] == 0.5


def test_ast_mutations_are_limited_to_changed_runtime_lines(tmp_path):
    source_root = tmp_path / "src" / "click"
    source_root.mkdir(parents=True)
    (source_root / "feature.py").write_text("def enabled(value):\n    if value > 3:\n        return True\n    return False\n", encoding="utf-8")
    patch = ("diff --git a/src/click/feature.py b/src/click/feature.py\n"
             "--- a/src/click/feature.py\n+++ b/src/click/feature.py\n"
             "@@ -1,4 +1,4 @@\n def enabled(value):\n-    if value > 2:\n"
             "+    if value > 3:\n         return True\n     return False\n")
    mutants = generate_mutations(source_root, patch, 10)
    try:
        assert mutants
        assert all(row[0].source_file == "src/click/feature.py" for row in mutants)
        assert any(row[0].operator == "comparison_operator" for row in mutants)
        assert all(row[1] is not None for row in mutants)
    finally:
        import shutil
        for _, root, _ in mutants:
            if root:
                shutil.rmtree(root.parent, ignore_errors=True)


def test_report_html_escapes_untrusted_titles_and_run_ids():
    html = _html_report({"counts": {"verified": 1}, "evidence_integrity": {"ok": True}},
                        [{"task_id": "<script>", "title": "<img src=x onerror=alert(1)>"}])
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;img" in html


def test_report_source_run_must_remain_inside_runs(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    with pytest.raises(ReportError):
        _inside_runs(runs, "../outside")
    assert _inside_runs(runs, "run-001") == runs / "run-001"


def _fixture_generation_run(runs: Path) -> Path:
    root = runs / "generation-001"
    candidate = {"id": "fixture-candidate", "revision": 1, "task_id": "dev-fixture-001",
                 "package_digest": "fixture-digest", "capability": "utilities",
                 "proposal": {"title": "Development fixture"}, "state": "MECHANICAL_PASS",
                 "history": [{"to": "MECHANICAL_PASS"}], "notes": {}, "verification_runs": []}
    (root / "generation").mkdir(parents=True)
    (root / "generation/state.json").write_text(__import__("json").dumps({"candidates": [candidate]}), encoding="utf-8")
    (root / "summary.json").write_text(__import__("json").dumps({"command": "generate", "status": "incomplete",
        "requested": 1}), encoding="utf-8")
    task = root / "tasks/dev-fixture-001"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[metadata]\ndevelopment_fixture = true\ntitle = "Fixture"\n', encoding="utf-8")
    write_manifest(root)
    return root


def test_report_excludes_fixtures_from_generated_metrics_and_seals_output(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    source = _fixture_generation_run(runs)
    cfg = Config(runs_dir=runs, extensions={})
    code, report_dir, result = create_report(cfg, [source.name])
    assert code == 0
    assert result["counts"]["development_fixtures"] == 1
    assert result["counts"]["attempted_candidates"] == 0
    assert result["counts"]["mechanically_passing_generated_tasks"] == 0
    assert result["counts"]["fully_verified_generated_tasks"] == 0
    assert (report_dir / "summary.json").is_file()
    assert (report_dir / "report.html").is_file()
    assert (report_dir / "task_matrix.csv").is_file()


def test_report_refuses_tampered_source_manifest(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    source = _fixture_generation_run(runs)
    (source / "summary.json").write_text("{}", encoding="utf-8")
    cfg = Config(runs_dir=runs, extensions={})
    with pytest.raises(ReportError, match="manifest"):
        _generation_data(cfg, source.name)


def test_publication_rejects_run_path_traversal_before_reading_source(tmp_path):
    cfg = Config(runs_dir=tmp_path / "runs", extensions={})
    with pytest.raises(PublishError, match="run ID inside runs_dir"):
        publish_verified_run(cfg, "../outside", tmp_path / "export")


def test_per_dimension_audit_does_not_fill_missing_model_dimensions():
    class Client:
        def complete_json(self, stage, messages, schema):
            if stage == "semantic_audit:A01":
                return {"status": "PASS", "explanation": "Evidence supports this dimension.", "findings": []}, []
            raise LLMError("provider unavailable", "provider")

    response, calls = audit_module._per_dimension_audit(Client(), {"task": {}}, set())
    assert calls == []
    assert response["verdict"] == "INCONCLUSIVE"
    assert [item["id"] for item in response["dimensions"]] == ["A01"]
    assert "A02" in response["unresolved_questions"][0]


def test_publication_blocks_unverified_fixture_and_leaves_no_export(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    source = _fixture_generation_run(runs)
    cfg = Config(runs_dir=runs, baseline_run=tmp_path / "baseline", extensions={})
    monkeypatch.setattr("anything_can_traceable.publishing.baseline_from_run",
        lambda _: type("Baseline", (), {"base_commit": "a" * 40, "collected_test_ids": (), "passed_test_ids": ()})())
    destination = tmp_path / "export"
    with pytest.raises(PublishError, match="no VERIFIED"):
        publish_verified_run(cfg, source.name, destination)
    assert not destination.exists()


def test_report_keeps_fixture_mutations_out_of_generated_scores(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    verify = runs / "verify-001"
    task = verify / "tasks/dev-fixture-001"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[metadata]\ntask_id = "dev-fixture-001"\n'
                                     'development_fixture = true\nbase_commit = "' + "a" * 40 + '"\n',
                                     encoding="utf-8")
    digest = package_snapshot(task)["digest"]
    (verify / "summary.json").write_text(__import__("json").dumps({"command": "verify", "tasks": {
        "dev-fixture-001": {"verdict": "MECHANICAL_PASS", "package_digest": digest}}}), encoding="utf-8")
    write_manifest(verify)
    mutation = runs / "mutation-001"
    (mutation / "mutation").mkdir(parents=True)
    (mutation / "mutation/source.json").write_text(__import__("json").dumps({
        "source_run": verify.name, "source_manifest_sha256": sha256_file(verify / "manifest.json"),
        "task_id": "dev-fixture-001", "package_digest": digest, "development_fixture": True}), encoding="utf-8")
    (mutation / "summary.json").write_text(__import__("json").dumps({"command": "mutate", "status": "PASS",
        "score": 1.0, "execution_seconds": 10,
        "counts": {"KILLED": 2, "SURVIVED": 0, "INVALID": 0, "TIMEOUT": 0,
                   "ENVIRONMENT_ERROR": 0, "EQUIVALENT_CONFIRMED": 0, "UNRESOLVED": 0}}), encoding="utf-8")
    write_manifest(mutation)
    cfg = Config(runs_dir=runs, extensions={})
    summary, matrix, _, _, _ = _generation_data(cfg, mutation.name)
    assert summary["evidence_integrity"]["ok"]
    assert summary["counts"]["development_fixtures"] == 1
    assert summary["mutation_outcomes"] == {}
    assert summary["fixture_mutation_outcomes"]["KILLED"] == 2
    assert summary["fixture_mutation_scores"] == [1.0]
    assert matrix[0]["development_fixture"]
