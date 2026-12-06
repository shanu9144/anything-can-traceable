"""Gate evaluation and verdict rules over SIMULATED executions (see _sim.py)."""

from dataclasses import replace

import pytest

from _sim import F2P, P2P, SHA, TASK, make_trial, nop_outcomes, oracle_outcomes
from anything_can_traceable.packaging.integrity import ValidationReport
from anything_can_traceable.packaging.models import BaselineInfo
from anything_can_traceable.verification import gates as G
from anything_can_traceable.verification.reconciliation import reconcile
from anything_can_traceable.verification.verifier import VerificationContext, evaluate_gates

PATCH_PATH = "src/click/utils.py"


def _baseline():
    return BaselineInfo(repository_url="https://github.com/pallets/click", base_commit=SHA, release_tag="8.5.1",
                        license="BSD-3-Clause", base_image="python@sha256:" + "a" * 64, test_requirements="x",
                        run_id="run-1", passed_test_ids=tuple(P2P), collected_test_ids=tuple(P2P))


def _validation():
    return ValidationReport(task_dir=TASK, metadata={"repository_url": "https://github.com/pallets/click",
                                                     "base_commit": SHA},
                            fail_to_pass=list(F2P), pass_to_pass=list(P2P), patch_paths=[PATCH_PATH])


def _ctx(tmp_path, nop=None, oracle=None, **kw):
    nop = nop or make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0)
    oracle = oracle or make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=1.0,
                                  status_porcelain=[" M " + PATCH_PATH])
    ctx = VerificationContext(task_id=TASK, validation=_validation(), baseline=_baseline(),
                              patch_check={"ok": True, "detail": "ok"}, nop=nop, oracle=oracle,
                              pre_digest="d", post_digest="d")
    for agent, execution in (("nop", nop), ("oracle", oracle)):
        if execution is not None:
            setattr(ctx, f"{agent}_recon", reconcile(execution, TASK, SHA, F2P, P2P, "d", "d"))
    return replace(ctx, **kw)


def _status(gates):
    return {g.id: g.status for g in gates}


def test_all_gates_pass_gives_mechanical_pass(tmp_path):
    gates = evaluate_gates(_ctx(tmp_path))
    assert set(_status(gates).values()) == {G.PASS}, [(g.id, g.explanation) for g in gates if g.status != G.PASS]
    assert G.verdict(gates)["verdict"] == G.MECHANICAL_PASS
    assert [g.id for g in gates] == list(G.GATE_NAMES)


def test_verdict_is_deterministic(tmp_path):
    ctx = _ctx(tmp_path)
    assert G.verdict(evaluate_gates(ctx)) == G.verdict(evaluate_gates(ctx))


def test_baseline_already_satisfies_feature(tmp_path):
    feature, regression = oracle_outcomes()
    nop = make_trial(tmp_path, "nop", feature, regression, harbor_reward=1.0)
    status = _status(evaluate_gates(_ctx(tmp_path, nop=nop)))
    assert status["G08"] == G.FAIL and status["G10"] == G.FAIL


def test_incorrect_reference_implementation(tmp_path):
    feature = {F2P[0]: "passed", F2P[1]: "failed"}
    oracle = make_trial(tmp_path, "oracle", feature, oracle_outcomes()[1], harbor_reward=0.5,
                        status_porcelain=[" M " + PATCH_PATH])
    gates = evaluate_gates(_ctx(tmp_path, oracle=oracle))
    status = _status(gates)
    assert status["G12"] == G.FAIL and status["G13"] == G.FAIL and status["G14"] == G.PASS
    assert G.verdict(gates)["verdict"] == G.MECHANICAL_FAIL


def test_regression_failure_under_oracle(tmp_path):
    regression = {P2P[0]: "passed", P2P[1]: "failed"}
    oracle = make_trial(tmp_path, "oracle", oracle_outcomes()[0], regression, harbor_reward=0.0,
                        status_porcelain=[" M " + PATCH_PATH])
    status = _status(evaluate_gates(_ctx(tmp_path, oracle=oracle)))
    assert status["G12"] == G.FAIL and status["G14"] == G.FAIL


def test_regression_not_matching_baseline_under_nop(tmp_path):
    nop = make_trial(tmp_path, "nop", nop_outcomes()[0], {P2P[0]: "passed", P2P[1]: "skipped"}, harbor_reward=0.0)
    assert _status(evaluate_gates(_ctx(tmp_path, nop=nop)))["G09"] == G.FAIL


def test_collection_error_is_not_a_valid_nop_failure(tmp_path):
    feature = {i: "collection_error" for i in F2P}
    nop = make_trial(tmp_path, "nop", feature, nop_outcomes()[1], harbor_reward=0.0)
    assert _status(evaluate_gates(_ctx(tmp_path, nop=nop)))["G10"] == G.FAIL


def test_broken_test_error_is_not_a_valid_nop_failure(tmp_path):
    nop = make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=0.0)
    path = tmp_path / "nop/harbor-jobs/nop" / f"{TASK}__abc123" / "verifier" / "feature-results.json"
    path.write_text(path.read_text().replace("AttributeError: no attribute", "NameError: name 'x' is not defined"))
    assert _status(evaluate_gates(_ctx(tmp_path, nop=nop)))["G10"] == G.FAIL


def test_environment_failure_is_not_a_nop_failure(tmp_path):
    nop = make_trial(tmp_path, "nop", *nop_outcomes(), harbor_reward=None,
                     exception={"exception_type": "RewardFileNotFoundError", "exception_message": "x"})
    ctx = _ctx(tmp_path, nop=nop)
    ctx.nop_recon = None
    status = _status(evaluate_gates(ctx))
    assert status["G07"] == G.FAIL
    assert status["G08"] == G.NOT_RUN and status["G09"] == G.NOT_RUN and status["G10"] == G.NOT_RUN


def test_reward_mismatch_fails_g15(tmp_path):
    oracle = make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=0.75,
                        status_porcelain=[" M " + PATCH_PATH])
    status = _status(evaluate_gates(_ctx(tmp_path, oracle=oracle)))
    assert status["G15"] == G.FAIL


def test_tampered_evidence_fails_g16(tmp_path):
    ctx = _ctx(tmp_path)
    junit = tmp_path / "oracle/harbor-jobs/oracle" / f"{TASK}__abc123" / "verifier" / "regression-junit.xml"
    junit.write_text(junit.read_text().replace("</testcase>", '<error message="x"/></testcase>', 1))
    ctx.oracle_recon = reconcile(ctx.oracle, TASK, SHA, F2P, P2P, "d", "d")
    assert _status(evaluate_gates(ctx))["G16"] == G.FAIL


def test_package_modified_during_run_fails_g16(tmp_path):
    ctx = _ctx(tmp_path, post_digest="changed")
    assert _status(evaluate_gates(ctx))["G16"] == G.FAIL


def test_oracle_modifying_tests_fails_g17(tmp_path):
    oracle = make_trial(tmp_path, "oracle", *oracle_outcomes(), harbor_reward=1.0,
                        status_porcelain=[" M " + PATCH_PATH, " M tests/test_basic.py"])
    assert _status(evaluate_gates(_ctx(tmp_path, oracle=oracle)))["G17"] == G.FAIL


def test_blocked_environment_gives_incomplete(tmp_path):
    ctx = _ctx(tmp_path, environment_ready=False, environment_detail="docker missing")
    ctx.nop = ctx.oracle = ctx.nop_recon = ctx.oracle_recon = None
    gates = evaluate_gates(ctx)
    assert _status(gates)["G07"] == G.BLOCKED
    assert G.verdict(gates)["verdict"] == G.INCOMPLETE


def test_failed_static_gate_propagates(tmp_path):
    validation = _validation()
    validation.add("inventory", "duplicate IDs")
    gates = evaluate_gates(_ctx(tmp_path, validation=validation))
    result = G.verdict(gates)
    assert result["verdict"] == G.MECHANICAL_FAIL and "G06" in result["failed_gates"]


def test_gate_logic_exception_becomes_error_not_pass(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.patch_check = {"unexpected": "shape"}
    gates = evaluate_gates(ctx)
    assert _status(gates)["G05"] == G.ERROR
    assert G.verdict(gates)["verdict"] == G.INCOMPLETE


def test_missing_gate_is_incomplete():
    gates = [G.gate(g, G.PASS) for g in list(G.GATE_NAMES)[:-1]]
    assert G.verdict(gates)["verdict"] == G.INCOMPLETE


def test_invalid_gate_status_rejected():
    with pytest.raises(ValueError):
        G.gate("G01", "MAYBE")


def test_status_paths_tolerate_stripped_porcelain():
    from anything_can_traceable.verification.verifier import _status_paths
    state = {"status_porcelain": ["M src/click/utils.py", " M src/click/core.py", "?? src/click/new.py"]}
    assert _status_paths(state) == {"src/click/utils.py", "src/click/core.py", "src/click/new.py"}
