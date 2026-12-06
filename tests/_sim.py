"""SIMULATED Harbor trial artifacts for unit tests only.

Nothing produced here is execution evidence; real NOP/Oracle evidence comes only from
`python -m anything_can_traceable verify` runs against Docker.
"""

from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import quoteattr

from anything_can_traceable.execution import ExecutionRecord
from anything_can_traceable.verification.harbor_runner import HarborExecution, classify, extract_reward, find_trial
from anything_can_traceable.verification.pytest_results import count

SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
TASK = "sim-task-001"
F2P = ["test_feature.py::test_a", "test_feature.py::test_b"]
P2P = ["tests/test_basic.py::test_x", "tests/test_basic.py::test_y[1]"]


def _classname(node_id: str) -> tuple[str, str]:
    path, name = node_id.split("::", 1)
    return path[:-3].replace("/", "."), name


def junit(outcomes: dict[str, str]) -> str:
    cases = []
    for node_id, outcome in outcomes.items():
        if outcome in ("missing", "collection_error", "not_run"):
            continue
        cls, name = _classname(node_id)
        inner = {"passed": "", "xpassed": "", "failed": '<failure message="assert False"/>',
                 "error": '<error message="boom"/>', "skipped": '<skipped type="pytest.skip" message="s"/>',
                 "xfailed": '<skipped type="pytest.xfail" message=""/>'}[outcome]
        cases.append(f"<testcase classname={quoteattr(cls)} name={quoteattr(name)}>{inner}</testcase>")
    return f'<testsuites><testsuite name="pytest" tests="{len(cases)}">{"".join(cases)}</testsuite></testsuites>'


def results_doc(ids: list[str], outcomes: dict[str, str], message: str = "AttributeError: no attribute") -> dict:
    return {"required": ids, "results": {
        i: {"outcome": outcomes[i], "phase": "call" if outcomes[i] in ("passed", "failed") else "setup",
            "message": message if outcomes[i] == "failed" else None} for i in ids}}


def make_trial(root: Path, agent: str, feature: dict[str, str], regression: dict[str, str],
               harbor_reward: float | None, claimed_reward: float | None = "auto", head: str = SHA,
               status_porcelain: list[str] | None = None, exception: dict | None = None,
               verifier_status: str = "ok", task_name: str = TASK) -> HarborExecution:
    from anything_can_traceable.verification.rewards import compute_reward

    job = root / agent / "harbor-jobs" / agent
    trial = job / f"{TASK}__abc123"
    (trial / "verifier").mkdir(parents=True)
    result = {"trial_name": trial.name, "task_name": task_name, "task_checksum": "x",
              "verifier_result": None if harbor_reward is None else {"rewards": {"reward": harbor_reward}},
              "exception_info": exception}
    (trial / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (job / "result.json").write_text(json.dumps({"id": "job"}), encoding="utf-8")
    v = trial / "verifier"
    if claimed_reward == "auto":
        claimed_reward = compute_reward(feature.values(), regression.values())
    (v / "verifier-summary.json").write_text(json.dumps({
        "task_id": TASK, "base_commit": SHA, "observed_head": head, "status": verifier_status, "errors": [],
        "reward": claimed_reward, "feature_counts": count(feature), "regression_counts": count(regression)}),
        encoding="utf-8")
    (v / "repo-state.json").write_text(json.dumps({
        "head": head, "changed_tracked_files": [p[3:] for p in (status_porcelain or []) if p.startswith(" M")],
        "status_porcelain": status_porcelain or []}), encoding="utf-8")
    (v / "feature-results.json").write_text(json.dumps(results_doc(list(feature), feature)), encoding="utf-8")
    (v / "regression-results.json").write_text(json.dumps(results_doc(list(regression), regression)),
                                               encoding="utf-8")
    (v / "feature-junit.xml").write_text(junit(feature), encoding="utf-8")
    (v / "regression-junit.xml").write_text(junit(regression), encoding="utf-8")

    record = ExecutionRecord(args=["harbor", "run"], cwd=None, started_at="t0", finished_at="t1",
                             duration_seconds=1.0, timeout_seconds=60, status="succeeded", exit_code=0,
                             stdout="", stderr="")
    execution = HarborExecution(agent=agent, task_dir="task", jobs_dir=str(job.parent), job_name=agent,
                                command=record)
    trial_dir, data = find_trial(job)
    execution.trial_dir, execution.trial_result = str(trial_dir), data
    execution.reward = extract_reward(data)
    classify(execution)
    return execution


def nop_outcomes():
    return {i: "failed" for i in F2P}, {i: "passed" for i in P2P}


def oracle_outcomes():
    return {i: "passed" for i in F2P}, {i: "passed" for i in P2P}
