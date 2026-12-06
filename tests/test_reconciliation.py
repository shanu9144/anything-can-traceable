"""Reconciliation and Harbor artifact parsing against SIMULATED trial directories (see _sim.py)."""

import json

import pytest

from _sim import F2P, P2P, SHA, TASK, make_trial, nop_outcomes, oracle_outcomes
from anything_can_traceable.verification.harbor_runner import (ENV_NULL_REWARD, ENV_OK, ENV_TRIAL_EXCEPTION,
                                                               ENV_VERIFIER_INFRA, find_trial, harbor_command)
from anything_can_traceable.verification.pytest_results import ArtifactError, claimed_outcomes, junit_outcomes
from anything_can_traceable.verification.reconciliation import reconcile


def _reconcile(execution, pre="d1", post="d1"):
    return reconcile(execution, TASK, SHA, F2P, P2P, pre, post)


def test_harbor_command_matches_participant_guide(tmp_path):
    cmd = harbor_command(tmp_path / "task", "nop", tmp_path / "out", "nop", True)
    assert cmd[1:] == ["run", "-p", str(tmp_path / "task"), "-a", "nop", "-k", "1", "-o", str(tmp_path / "out"),
                       "--job-name", "nop", "--no-delete", "-y"]


def test_clean_nop_and_oracle_reconcile(tmp_path):
    nop = make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0)
    oracle = make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=1.0)
    assert nop.environment_status == ENV_OK and oracle.environment_status == ENV_OK
    for execution, reward in ((nop, 0.0), (oracle, 1.0)):
        rec = _reconcile(execution)
        assert rec.ok, [c for c in rec.checks if not c.ok]
        assert rec.recomputed_reward == reward


def test_reward_mismatch_detected(tmp_path):
    rec = _reconcile(make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=0.5))
    assert rec.failed() == ["harbor_reward_matches_recomputed"]


def test_claimed_reward_mismatch_detected(tmp_path):
    rec = _reconcile(make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=1.0, claimed_reward=0.0))
    assert "verifier_reward_matches_recomputed" in rec.failed()


def test_tampered_junit_evidence_detected(tmp_path):
    execution = make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=1.0)
    junit = tmp_path / "oracle/harbor-jobs/oracle" / f"{TASK}__abc123" / "verifier" / "feature-junit.xml"
    junit.write_text(junit.read_text().replace("</testcase>", '<failure message="x"/></testcase>', 1))
    rec = _reconcile(execution)
    assert "feature_outcomes_match_junit" in rec.failed()


def test_tampered_claimed_counts_detected(tmp_path):
    execution = make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0)
    path = tmp_path / "nop/harbor-jobs/nop" / f"{TASK}__abc123" / "verifier" / "verifier-summary.json"
    data = json.loads(path.read_text())
    data["feature_counts"] = {"passed": 2}
    path.write_text(json.dumps(data))
    assert "feature_claimed_counts" in _reconcile(execution).failed()


def test_missing_evidence_detected(tmp_path):
    execution = make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0)
    (tmp_path / "nop/harbor-jobs/nop" / f"{TASK}__abc123" / "verifier" / "repo-state.json").unlink()
    assert _reconcile(execution).failed() == ["verifier_artifacts_present"]


def test_package_change_detected(tmp_path):
    rec = _reconcile(make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0), "d1", "d2")
    assert "package_unchanged" in rec.failed()


def test_wrong_baseline_head_detected(tmp_path):
    rec = _reconcile(make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0, head="0" * 40))
    assert "baseline_commit" in rec.failed()


def test_wrong_task_name_detected(tmp_path):
    rec = _reconcile(make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0, task_name="other"))
    assert "harbor_task_name" in rec.failed()


def test_missing_required_test_identifier(tmp_path):
    feature, regression = oracle_outcomes()
    regression[P2P[1]] = "missing"
    execution = make_trial(tmp_path, "oracle", feature, regression, harbor_reward=0.0)
    rec = _reconcile(execution)
    assert rec.ok, rec.failed()
    assert rec.regression[P2P[1]] == "not_run" and rec.recomputed_reward == 0.0


def test_environment_failures_classified(tmp_path):
    crashed = make_trial(tmp_path / "a", "nop", *nop_outcomes(), harbor_reward=None,
                         exception={"exception_type": "RewardFileNotFoundError", "exception_message": "x"})
    assert crashed.environment_status == ENV_TRIAL_EXCEPTION and not crashed.environment_ok
    null = make_trial(tmp_path / "b", "nop", *nop_outcomes(), harbor_reward=None)
    assert null.environment_status == ENV_NULL_REWARD
    infra = make_trial(tmp_path / "c", "nop", *nop_outcomes(), harbor_reward=0.0, verifier_status="environment_error")
    assert infra.environment_status == ENV_VERIFIER_INFRA


def test_find_trial_requires_exactly_one(tmp_path):
    assert find_trial(tmp_path) == (None, None)


def test_malformed_claimed_results_rejected():
    with pytest.raises(ArtifactError):
        claimed_outcomes({"results": {F2P[0]: {"outcome": "great"}}}, [F2P[0]])
    with pytest.raises(ArtifactError):
        claimed_outcomes({"results": []}, F2P)
    with pytest.raises(ArtifactError):
        claimed_outcomes({"results": {F2P[0]: {"outcome": "passed"}, "extra::t": {"outcome": "passed"}}}, [F2P[0]])


def test_malformed_junit_rejected(tmp_path):
    bad = tmp_path / "j.xml"
    bad.write_text("<testsuites><testsuite", encoding="utf-8")
    with pytest.raises(ArtifactError):
        junit_outcomes(bad, F2P)
    assert junit_outcomes(tmp_path / "absent.xml", F2P) == {i: "not_run" for i in F2P}
