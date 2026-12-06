from __future__ import annotations

import json
from pathlib import Path

import pytest

from anything_can_traceable.audit import (AUDIT_SCHEMA, _check_response, _decision, audit_mode,
                                          counts_as_submission, eligibility, execute_audit)
from anything_can_traceable.config import ConfigError, load_config
from anything_can_traceable.evidence.manifest import verify_manifest, write_manifest
from anything_can_traceable.llm.schemas import SchemaError
from anything_can_traceable.packaging import package_snapshot
from anything_can_traceable.verification.gates import GATE_NAMES

BASE = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def _json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _source_run(root: Path, verdict_name="MECHANICAL_PASS") -> Path:
    runs = root / "runs"
    baseline = runs / "baseline-001"
    _json(baseline / "baseline/repository.json", {"commit_sha": BASE})
    write_manifest(baseline)
    run = runs / "verify-001"
    task = run / "tasks" / "sample-task"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[metadata]\ntask_id = "sample-task"\nbase_commit = "' + BASE
                                   + '"\nbaseline_run = "baseline-001"\ndevelopment_fixture = false\n',
                                   encoding="utf-8")
    (task / "instruction.md").write_text("# Sample\n\n## Acceptance criteria\n\n1. Add the feature.\n", encoding="utf-8")
    (task / "solution/feature.patch").parent.mkdir(parents=True, exist_ok=True)
    (task / "solution/feature.patch").write_text("diff --git a/src/click/x.py b/src/click/x.py\n", encoding="utf-8")
    (task / "tests/test_feature.py").parent.mkdir(parents=True, exist_ok=True)
    (task / "tests/test_feature.py").write_text("def test_feature():\n    assert True\n", encoding="utf-8")
    (task / "tests/fail_to_pass.json").write_text(json.dumps(["test_feature.py::test_feature"]), encoding="utf-8")
    (task / "tests/pass_to_pass.json").write_text(json.dumps(["tests/test_core.py::test_core"]), encoding="utf-8")
    digest = package_snapshot(task)["digest"]
    vdir = run / "verification/sample-task"
    _json(vdir / "verdict.json", {"verdict": verdict_name, "task_id": "sample-task", "package_digest": digest,
                                  "failed_gates": [] if verdict_name == "MECHANICAL_PASS" else ["G12"],
                                  "unresolved_gates": []})
    statuses = ["PASS"] * len(GATE_NAMES)
    if verdict_name != "MECHANICAL_PASS":
        statuses[11] = "FAIL"
    _json(vdir / "gates.json", [{"id": gid, "status": status} for gid, status in zip(GATE_NAMES, statuses)])
    _json(vdir / "package-manifest.json", {"digest": digest})
    _json(vdir / "reconciliation.json", {"nop": {"ok": True, "feature": {}, "regression": {}},
                                         "oracle": {"ok": True, "feature": {}, "regression": {}}})
    _json(run / "run_config.json", {"baseline_run": str(baseline)})
    write_manifest(run)
    return run


def _config(root: Path, auditor: str = ""):
    path = root / "config.toml"
    path.write_text(f'''[repository]\npath = "repo"\n[output]\nruns_dir = "runs"\n'''
                    + auditor, encoding="utf-8")
    return load_config(path)


def _response():
    return {"verdict": "PASS", "dimensions": [{"id": f"A{i:02d}", "status": "PASS",
                 "explanation": "Supported by supplied evidence."} for i in range(1, 11)],
            "findings": [], "explanation": "The evidence supports all dimensions.",
            "recommended_corrective_action": [], "unresolved_questions": []}


def test_auditor_config_loads_environment_variable_reference(tmp_path):
    cfg = _config(tmp_path, '''[auditor]\nenabled = true\nprovider = "ollama"\nmodel = "reviewer"\n''')
    from anything_can_traceable.llm import auditor_from_config
    auditor = auditor_from_config(cfg)
    assert auditor.enabled and auditor.api_key_env == "AUDITOR_API_KEY"
    assert auditor.settings().model == "reviewer"


def test_auditor_config_rejects_invalid_values(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text('[auditor]\ntimeout = 0\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="auditor.timeout"):
        from anything_can_traceable.llm import auditor_from_config
        auditor_from_config(load_config(path))


def test_mechanical_eligibility_requires_all_gates_and_seal(tmp_path):
    run = _source_run(tmp_path)
    assert eligibility(run)["eligible"]
    (run / "verification/sample-task/gates.json").write_text("{}", encoding="utf-8")
    assert not eligibility(run)["eligible"]


def test_rejected_candidate_is_blocked_before_model_request(tmp_path):
    run = _source_run(tmp_path, "MECHANICAL_FAIL")
    cfg = _config(tmp_path, '''[llm]\nprovider="ollama"\nbase_url="http://127.0.0.1:11434/v1"\nmodel="gen"\n'''
                            + '''[auditor]\nenabled=true\nprovider="ollama"\nendpoint="http://127.0.0.1:11434/v1"\nmodel="review"\n''')
    def fail_if_called(*args, **kwargs):
        pytest.fail("client constructed for a mechanically rejected task")
    code, out, result = execute_audit(cfg, run.name, client_factory=fail_if_called)
    assert code == 0 and result["decision"] == "REJECTED_MECHANICAL" and result["llm_requests"] == 0
    assert verify_manifest(out).ok


def test_incomplete_verification_stays_pending_without_model_request(tmp_path):
    run = _source_run(tmp_path)
    (run / "verification/sample-task/verdict.json").unlink()
    write_manifest(run)
    cfg = _config(tmp_path, '''[llm]\nprovider="ollama"\nbase_url="http://127.0.0.1:11434/v1"\nmodel="gen"\n'''
                            + '''[auditor]\nenabled=true\nprovider="ollama"\nendpoint="http://127.0.0.1:11434/v1"\nmodel="review"\n''')
    def fail_if_called(*args, **kwargs):
        pytest.fail("client constructed for incomplete verification evidence")
    code, out, result = execute_audit(cfg, run.name, client_factory=fail_if_called)
    assert code == 0 and result["decision"] == "PENDING_AUDIT" and result["llm_requests"] == 0
    assert verify_manifest(out).ok


def test_source_manifest_integrity_failure_blocks_audit(tmp_path):
    run = _source_run(tmp_path)
    (run / "tasks/sample-task/instruction.md").write_text("tampered", encoding="utf-8")
    assert not eligibility(run)["eligible"]


def test_audit_response_requires_all_dimensions_and_valid_refs():
    response = _response()
    refs = {"artifact:instruction.md", "requirement:AC1", "test:test_feature.py::test_feature"}
    _check_response(response, refs)
    response["dimensions"].pop()
    with pytest.raises(SchemaError):
        _check_response(response, refs)
    response = _response()
    response["findings"] = [{"dimension": "A01", "severity": "LOW", "finding": "unclear",
                              "evidence_refs": ["artifact:missing.md"]}]
    with pytest.raises(SchemaError, match="unavailable evidence"):
        _check_response(response, refs)


def test_audit_schema_and_dimension_coverage():
    from anything_can_traceable.llm.schemas import validate
    with pytest.raises(SchemaError):
        validate({"verdict": "PASS"}, AUDIT_SCHEMA)
    assert _decision(True, _response()) == "VERIFIED"
    response = _response()
    response["dimensions"][9]["status"] = "INSUFFICIENT"
    assert _decision(True, response) == "PENDING_AUDIT"
    assert _decision(False, _response()) == "REJECTED_MECHANICAL"
    assert _decision(True, {"verdict": "FAIL"}) == "REJECTED_SEMANTIC"
    assert _decision(True, {"verdict": "INCONCLUSIVE"}) == "PENDING_AUDIT"


def test_audit_modes_are_explicit():
    assert audit_mode("review-v2", "generator-v1") == "CROSS_MODEL"
    assert audit_mode("same", "same") == "SAME_MODEL"
    assert audit_mode("same", None) == "UNAVAILABLE"


def test_unavailable_model_keeps_task_pending(tmp_path, monkeypatch):
    run = _source_run(tmp_path)
    cfg = _config(tmp_path, '''[llm]\nprovider="ollama"\nbase_url="http://127.0.0.1:11434/v1"\nmodel="gen"\n'''
                            + '''[auditor]\nenabled=true\nprovider="ollama"\nendpoint="http://127.0.0.1:11434/v1"\nmodel="review"\n''')
    monkeypatch.setattr("anything_can_traceable.audit.build_audit_context", lambda *a: ({"task": {"revision": 1}}, set()))
    class Offline:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("offline")
    # Provider configuration errors are represented as pending audit; an unexpected implementation error is not hidden.
    from anything_can_traceable.llm import LLMConfigError
    class NoModel:
        def __init__(self, *args, **kwargs):
            raise LLMConfigError("no configured key")
    _, _, result = execute_audit(cfg, run.name, client_factory=NoModel)
    assert result["decision"] == "PENDING_AUDIT" and result["verdict"] == "INCONCLUSIVE"


def test_valid_audit_records_sealed_evidence_and_preserves_source(tmp_path, monkeypatch):
    run = _source_run(tmp_path)
    cfg = _config(tmp_path, '''[llm]\nprovider="ollama"\nbase_url="http://127.0.0.1:11434/v1"\nmodel="gen"\n'''
                            + '''[auditor]\nenabled=true\nprovider="ollama"\nendpoint="http://127.0.0.1:11434/v1"\nmodel="review"\n''')
    monkeypatch.setattr("anything_can_traceable.audit.build_audit_context", lambda *a: ({"task": {"revision": 1}},
                         {"artifact:instruction.md"}))
    class Client:
        requests_made = 1
        def __init__(self, *args, **kwargs):
            pass
        def complete_json(self, *args, **kwargs):
            value = _response()
            kwargs["check"](value)
            return value, []
    original = (run / "manifest.json").read_bytes()
    code, out, result = execute_audit(cfg, run.name, client_factory=Client)
    assert code == 0 and result["decision"] == "VERIFIED"
    assert result["auditor"]["audit_mode"] == "CROSS_MODEL"
    assert verify_manifest(out).ok and (run / "manifest.json").read_bytes() == original


def test_development_fixtures_never_count_as_submission_tasks():
    assert not counts_as_submission({"development_fixture": True})
    assert counts_as_submission({"development_fixture": False})
