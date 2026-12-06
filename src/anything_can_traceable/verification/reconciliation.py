"""Independent reconciliation of claimed results against raw execution artifacts (read-only)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .harbor_runner import HarborExecution
from .pytest_results import ArtifactError, claimed_outcomes, count, junit_outcomes, load_json, normalize
from .rewards import REWARD_TOLERANCE, compute_reward, rewards_match


@dataclass
class Check:
    id: str
    ok: bool
    expected: object
    observed: object
    detail: str | None = None


@dataclass
class Reconciliation:
    agent: str
    checks: list[Check] = field(default_factory=list)
    feature: dict[str, str] = field(default_factory=dict)      # raw-derived outcomes
    regression: dict[str, str] = field(default_factory=dict)
    recomputed_reward: float | None = None
    repo_state: dict | None = None
    evidence_paths: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    def failed(self) -> list[str]:
        return [c.id for c in self.checks if not c.ok]

    def to_json(self) -> dict:
        return {**asdict(self), "ok": self.ok, "reward_tolerance": REWARD_TOLERANCE}


def reconcile(execution: HarborExecution, task_id: str, base_commit: str, f2p: list[str], p2p: list[str],
              pre_digest: str, post_digest: str) -> Reconciliation:
    rec = Reconciliation(agent=execution.agent)
    add = rec.checks.append
    add(Check("package_unchanged", pre_digest == post_digest, pre_digest, post_digest))
    if execution.trial_dir is None or execution.trial_result is None:
        add(Check("trial_result_present", False, "one trial result.json", None))
        return rec
    trial = Path(execution.trial_dir)
    verifier_dir = trial / "verifier"
    rec.evidence_paths = [str(trial / "result.json"), str(verifier_dir)]
    add(Check("trial_result_present", True, "one trial result.json", str(trial / "result.json")))
    add(Check("harbor_task_name", execution.trial_result.get("task_name") == task_id,
              task_id, execution.trial_result.get("task_name")))

    try:
        summary = load_json(verifier_dir / "verifier-summary.json")
        repo_state = load_json(verifier_dir / "repo-state.json")
        feature_doc = load_json(verifier_dir / "feature-results.json")
        regression_doc = load_json(verifier_dir / "regression-results.json")
    except ArtifactError as exc:
        add(Check("verifier_artifacts_present", False, "verifier artifacts", None, str(exc)))
        return rec
    add(Check("verifier_artifacts_present", True, "verifier artifacts", "present"))
    rec.repo_state = repo_state
    add(Check("verifier_task_id", summary.get("task_id") == task_id, task_id, summary.get("task_id")))
    add(Check("baseline_commit", summary.get("base_commit") == base_commit and repo_state.get("head") == base_commit,
              base_commit, {"claimed": summary.get("base_commit"), "observed_head": repo_state.get("head")}))
    add(Check("required_inventory", feature_doc.get("required") == f2p and regression_doc.get("required") == p2p,
              {"feature": len(f2p), "regression": len(p2p)},
              {"feature": len(feature_doc.get("required") or []), "regression": len(regression_doc.get("required") or [])}))

    try:
        claimed_f = claimed_outcomes(feature_doc, f2p)
        claimed_r = claimed_outcomes(regression_doc, p2p)
        rec.feature = junit_outcomes(verifier_dir / "feature-junit.xml", f2p)
        rec.regression = junit_outcomes(verifier_dir / "regression-junit.xml", p2p)
    except ArtifactError as exc:
        add(Check("outcomes_parseable", False, "well-formed results and JUnit XML", None, str(exc)))
        return rec
    add(Check("outcomes_parseable", True, "well-formed results and JUnit XML", "ok"))

    for label, claimed, raw in (("feature", claimed_f, rec.feature), ("regression", claimed_r, rec.regression)):
        mismatched = sorted(i for i in claimed if normalize(claimed[i]) != raw[i])
        add(Check(f"{label}_outcomes_match_junit", not mismatched, "claimed == JUnit-derived",
                  f"{len(mismatched)} mismatches", ", ".join(mismatched[:5]) or None))
        claimed_counts = summary.get(f"{label}_counts")
        add(Check(f"{label}_claimed_counts", claimed_counts == count(claimed),
                  count(claimed), claimed_counts))
        add(Check(f"{label}_observed_counts", count({i: normalize(o) for i, o in claimed.items()}) == count(raw),
                  count(raw), count({i: normalize(o) for i, o in claimed.items()})))

    env_error = summary.get("status") != "ok"
    rec.recomputed_reward = compute_reward(rec.feature.values(), rec.regression.values(), env_error)
    add(Check("harbor_reward_matches_recomputed", rewards_match(execution.reward, rec.recomputed_reward),
              rec.recomputed_reward, execution.reward))
    add(Check("verifier_reward_matches_recomputed", rewards_match(summary.get("reward"), rec.recomputed_reward),
              rec.recomputed_reward, summary.get("reward")))
    return rec
