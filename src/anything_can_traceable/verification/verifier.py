"""End-to-end mechanical verification: validate, snapshot, NOP, Oracle, reconcile, gate, seal."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..baseline import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK
from ..config import Config
from ..evidence.manifest import verify_manifest
from ..evidence.recorder import RunRecorder
from ..execution import run_command
from ..packaging.builder import BuildError, baseline_from_run, copy_package
from ..packaging.integrity import PROTECTED_PATCH_PATHS, ValidationReport, package_snapshot, validate_package
from ..packaging.models import BaselineInfo
from ..preflight import PASS as PREFLIGHT_PASS
from ..preflight import run_preflight
from .gates import (BLOCKED, FAIL, INCOMPLETE, MECHANICAL_FAIL, MECHANICAL_PASS, PASS, Gate, check, gate,
                    gates_to_json, guarded, not_run, verdict)
from .harbor_runner import HarborExecution, run_harbor
from .pytest_results import ArtifactError, load_json
from .reconciliation import Check, Reconciliation, reconcile

# Crash types that indicate a broken test rather than an absent feature (heuristic, see docs).
BROKEN_TEST_ERRORS = ("SyntaxError", "IndentationError", "NameError", "ModuleNotFoundError",
                      "RecursionError", "MemoryError")
REWARD_CHECKS = {"harbor_reward_matches_recomputed", "verifier_reward_matches_recomputed"}


@dataclass
class VerificationContext:
    task_id: str
    validation: ValidationReport
    baseline: BaselineInfo | None = None
    baseline_error: str | None = None
    patch_check: dict | None = None
    environment_ready: bool = True
    environment_detail: str | None = None
    nop: HarborExecution | None = None
    oracle: HarborExecution | None = None
    nop_recon: Reconciliation | None = None
    oracle_recon: Reconciliation | None = None
    pre_digest: str | None = None
    post_digest: str | None = None
    evidence: dict[str, str] = field(default_factory=dict)


def _issues(report: ValidationReport, *cats: str) -> list[str]:
    return [f"{c}: {m}" for c in cats for m in report.issues.get(c, [])]


def _claimed_doc(execution: HarborExecution, name: str) -> dict:
    return load_json(Path(execution.trial_dir) / "verifier" / name)


def _status_paths(repo_state: dict | None) -> set[str]:
    # Tolerates porcelain lines whose leading space was stripped ("M path" as well as " M path").
    paths = set()
    for line in (repo_state or {}).get("status_porcelain", []):
        m = re.match(r"^[ MADRCUT?!]{1,2} (.+)$", line)
        if m:
            paths.add(m.group(1).strip())
    return paths


def _execution_gate(gate_id: str, ctx: VerificationContext, execution: HarborExecution | None,
                    agent: str) -> Gate:
    if not ctx.environment_ready:
        return gate(gate_id, BLOCKED, explanation=ctx.environment_detail)
    if execution is None:
        return not_run(gate_id, f"{agent} was not executed because earlier mandatory gates failed")
    return check(gate_id, execution.environment_ok, "no environmental error", execution.environment_status,
                 [ctx.evidence.get(f"{agent}_execution", "")], "; ".join(execution.environment_errors),
                 execution.command.duration_seconds)


def evaluate_gates(ctx: VerificationContext) -> list[Gate]:
    v = ctx.validation
    gates: list[Gate] = []
    pkg_ev = [ctx.evidence.get("validation", "")]

    gates.append(guarded("G01", lambda: check(
        "G01", v.ok("structure", "patch", "credentials", "metadata"), "complete, safe package",
        _issues(v, "structure", "patch", "credentials", "metadata") or "ok", pkg_ev,
        "package structure/metadata problems")))
    gates.append(guarded("G02", lambda: check(
        "G02", v.ok("harbor_config") and v.ok("structure"), "task.toml accepted by installed Harbor TaskConfig",
        _issues(v, "harbor_config") or "ok", pkg_ev, "invalid Harbor configuration")))

    def g03() -> Gate:
        if ctx.baseline is None:
            return gate("G03", BLOCKED, explanation=ctx.baseline_error)
        meta = v.metadata
        observed = {"repository_url": meta.get("repository_url"), "base_commit": meta.get("base_commit")}
        expected = {"repository_url": ctx.baseline.repository_url, "base_commit": ctx.baseline.base_commit}
        return check("G03", observed == expected, expected, observed, pkg_ev, "metadata does not match baseline")
    gates.append(guarded("G03", g03))

    gates.append(guarded("G04", lambda: check(
        "G04", ctx.baseline is not None, "verified, untampered Phase 0 baseline run",
        ctx.baseline.run_id if ctx.baseline else ctx.baseline_error, [ctx.evidence.get("baseline_run", "")],
        ctx.baseline_error)))

    def g05() -> Gate:
        if ctx.patch_check is None:
            return not_run("G05", "patch check not executed")
        return check("G05", ctx.patch_check["ok"], "git apply --check succeeds on clean baseline",
                     ctx.patch_check["detail"], [ctx.evidence.get("patch_check", "")], "patch does not apply")
    gates.append(guarded("G05", g05))

    gates.append(guarded("G06", lambda: check(
        "G06", v.ok("inventory") and bool(v.fail_to_pass) and bool(v.pass_to_pass),
        "non-empty, unique, disjoint, baseline-consistent test inventories",
        _issues(v, "inventory") or {"fail_to_pass": len(v.fail_to_pass), "pass_to_pass": len(v.pass_to_pass)},
        pkg_ev, "test inventory problems")))

    gates.append(guarded("G07", lambda: _execution_gate("G07", ctx, ctx.nop, "nop")))
    nop_ok = ctx.nop is not None and ctx.nop.environment_ok and ctx.nop_recon is not None
    nop_ev = [ctx.evidence.get("nop_execution", ""), ctx.evidence.get("reconciliation", "")]

    def g08() -> Gate:
        if not nop_ok:
            return not_run("G08", "NOP did not produce a valid reward")
        observed = {"harbor": ctx.nop.reward, "recomputed": ctx.nop_recon.recomputed_reward}
        return check("G08", ctx.nop.reward == 0.0 and ctx.nop_recon.recomputed_reward == 0.0, 0.0, observed,
                     nop_ev, "baseline already earns reward: the feature may already exist or tests are wrong")
    gates.append(guarded("G08", g08))

    def g09() -> Gate:
        if not nop_ok:
            return not_run("G09", "NOP did not complete")
        bad = {i: o for i, o in ctx.nop_recon.regression.items() if o != "passed"}
        return check("G09", not bad, f"all {len(ctx.nop_recon.regression)} PASS_TO_PASS tests pass at baseline",
                     {"not_passed": len(bad), "sample": dict(list(bad.items())[:5])}, nop_ev,
                     "baseline regression outcomes differ from Phase 0 evidence")
    gates.append(guarded("G09", g09))

    def g10() -> Gate:
        if not nop_ok:
            return not_run("G10", "NOP did not complete")
        claimed = _claimed_doc(ctx.nop, "feature-results.json")["results"]
        problems = {}
        for test_id, raw in ctx.nop_recon.feature.items():
            entry = claimed.get(test_id, {})
            message = entry.get("message") or ""
            if raw != "failed" or entry.get("phase") != "call":
                problems[test_id] = f"outcome={raw} phase={entry.get('phase')}"
            elif re.match(rf"^({'|'.join(BROKEN_TEST_ERRORS)})\b", message):
                problems[test_id] = f"broken-test error: {message[:200]}"
        return check("G10", not problems, "every FAIL_TO_PASS test fails in its call phase at baseline",
                     problems or {i: (claimed.get(i, {}).get("message") or "")[:200] for i in ctx.nop_recon.feature},
                     nop_ev, "feature tests do not fail for behavioural reasons on the baseline")
    gates.append(guarded("G10", g10))

    gates.append(guarded("G11", lambda: _execution_gate("G11", ctx, ctx.oracle, "oracle")))
    oracle_ok = ctx.oracle is not None and ctx.oracle.environment_ok and ctx.oracle_recon is not None
    oracle_ev = [ctx.evidence.get("oracle_execution", ""), ctx.evidence.get("reconciliation", "")]

    def g12() -> Gate:
        if not oracle_ok:
            return not_run("G12", "Oracle did not produce a valid reward")
        observed = {"harbor": ctx.oracle.reward, "recomputed": ctx.oracle_recon.recomputed_reward}
        return check("G12", ctx.oracle.reward == 1.0 and ctx.oracle_recon.recomputed_reward == 1.0, 1.0,
                     observed, oracle_ev, "reference implementation does not earn full reward")
    gates.append(guarded("G12", g12))

    def outcome_gate(gate_id: str, outcomes_attr: str, label: str) -> Gate:
        if not oracle_ok:
            return not_run(gate_id, "Oracle did not complete")
        outcomes = getattr(ctx.oracle_recon, outcomes_attr)
        bad = {i: o for i, o in outcomes.items() if o != "passed"}
        return check(gate_id, not bad and bool(outcomes), f"all {len(outcomes)} {label} tests pass",
                     {"not_passed": len(bad), "sample": dict(list(bad.items())[:5])}, oracle_ev,
                     f"{label} tests not passing under the reference implementation")
    gates.append(guarded("G13", lambda: outcome_gate("G13", "feature", "FAIL_TO_PASS")))
    gates.append(guarded("G14", lambda: outcome_gate("G14", "regression", "PASS_TO_PASS")))

    def g15() -> Gate:
        recons = [r for r in (ctx.nop_recon, ctx.oracle_recon) if r is not None]
        if len(recons) < 2:
            return not_run("G15", "both NOP and Oracle reconciliations are required")
        observed = {r.agent: {c.id: c.ok for c in r.checks if c.id in REWARD_CHECKS} for r in recons}
        ok = all(c.ok for r in recons for c in r.checks if c.id in REWARD_CHECKS) and all(
            any(c.id in REWARD_CHECKS for c in r.checks) for r in recons)
        return check("G15", ok, "Harbor and verifier rewards equal recomputed rewards", observed,
                     [ctx.evidence.get("reconciliation", "")], "reward mismatch")
    gates.append(guarded("G15", g15))

    def g16() -> Gate:
        recons = [r for r in (ctx.nop_recon, ctx.oracle_recon) if r is not None]
        if len(recons) < 2:
            return not_run("G16", "both executions must be reconciled")
        failed = {r.agent: [c.id for c in r.checks if not c.ok and c.id not in REWARD_CHECKS] for r in recons}
        ok = ctx.pre_digest is not None and ctx.pre_digest == ctx.post_digest and not any(failed.values())
        return check("G16", ok, {"package_digest": ctx.pre_digest, "failed_integrity_checks": {}},
                     {"package_digest": ctx.post_digest, "failed_integrity_checks": failed},
                     [ctx.evidence.get("reconciliation", ""), ctx.evidence.get("package_manifest", "")],
                     "evidence or package integrity check failed")
    gates.append(guarded("G16", g16))

    def g17() -> Gate:
        static = _issues(v, "protected_paths")
        if static:
            return gate("G17", FAIL, "patch touches no protected paths", static, pkg_ev, "static check failed")
        if not (nop_ok and oracle_ok):
            return not_run("G17", "runtime repository-state evidence requires NOP and Oracle runs")
        nop_state, oracle_state = ctx.nop_recon.repo_state or {}, ctx.oracle_recon.repo_state or {}
        new_paths = sorted(_status_paths(oracle_state) - _status_paths(nop_state))
        outside = [p for p in new_paths if p not in v.patch_paths]
        protected = [p for p in new_paths if PROTECTED_PATCH_PATHS.search(p)]
        observed = {"nop_changed": nop_state.get("changed_tracked_files"), "oracle_changed_paths": new_paths,
                    "outside_patch": outside, "protected": protected}
        ok = not nop_state.get("changed_tracked_files") and not outside and not protected
        return check("G17", ok, "NOP changes nothing; Oracle changes only patch paths, none protected",
                     observed, nop_ev + oracle_ev, "unexpected repository modifications")
    gates.append(guarded("G17", g17))

    gates.append(guarded("G18", lambda: check(
        "G18", v.ok("isolation"), "no solution/verifier artefacts visible to the agent (static heuristics)",
        _issues(v, "isolation") or "no leakage detected", pkg_ev, "possible leakage")))
    return gates


def _patch_check(baseline_run: Path, patch: Path, base_commit: str) -> dict:
    repo_json = json.loads((baseline_run / "baseline" / "repository.json").read_text(encoding="utf-8"))
    worktree = Path(repo_json["worktree_path"])
    if not worktree.is_dir():
        return {"ok": False, "detail": f"baseline worktree {worktree} not found on this host"}
    head = run_command(["git", "-C", str(worktree), "rev-parse", "HEAD"], timeout=60)
    status = run_command(["git", "-C", str(worktree), "status", "--porcelain"], timeout=60)
    if head.stdout.strip() != base_commit or status.stdout.strip():
        return {"ok": False, "detail": f"worktree not clean at baseline (head={head.stdout.strip()})"}
    rec = run_command(["git", "-C", str(worktree), "apply", "--check", "--verbose", str(patch.resolve())],
                      timeout=120)
    return {"ok": rec.ok, "detail": (rec.stderr or rec.stdout).strip()[-2000:], "record": rec.to_json(True),
            "worktree": str(worktree)}


def _write_execution(rec: RunRecorder, vdir: str, execution: HarborExecution) -> str:
    rel = f"{vdir}/{execution.agent}/execution.json"
    rec.write_json(rel, execution.to_json())
    rec.write_text(f"{vdir}/{execution.agent}/harbor-stdout.log", execution.command.stdout)
    rec.write_text(f"{vdir}/{execution.agent}/harbor-stderr.log", execution.command.stderr)
    return rel


def verify_task(task_dir: Path, cfg: Config, rec: RunRecorder, workdir: Path) -> int:
    started = datetime.now(timezone.utc).isoformat()
    rec.write_json("run_config.json", {**cfg.to_json(), "command": "verify", "task_dir": str(task_dir)})
    rec.event("run_started", run_id=rec.run_id, task_dir=str(task_dir))

    env = run_preflight(workdir, cfg.harbor_version_spec, cfg.container_engine)
    rec.write_json("environment.json", env)
    failing = [c["name"] for c in env["checks"] if c["status"] != PREFLIGHT_PASS and c["name"] != "disk_space"]
    print(f"[preflight] {'ok' if not failing else 'failing: ' + ', '.join(failing)}")

    frozen = copy_package(task_dir, rec.root / "tasks")
    task_id = frozen.name
    vdir = f"verification/{task_id}"
    snapshot = package_snapshot(frozen)
    rec.write_json(f"{vdir}/package-manifest.json", snapshot)
    ctx = VerificationContext(task_id=task_id, validation=ValidationReport(task_dir=str(frozen)),
                              pre_digest=snapshot["digest"], environment_ready=not failing,
                              environment_detail=f"preflight failing: {failing}" if failing else None)
    ctx.evidence.update(package_manifest=f"{vdir}/package-manifest.json", validation=f"{vdir}/validation.json",
                        baseline_run=str(cfg.baseline_run), patch_check=f"{vdir}/patch-check.json",
                        reconciliation=f"{vdir}/reconciliation.json")
    print(f"[snapshot] {task_id} package digest {snapshot['digest']}")

    if cfg.baseline_run is None:
        ctx.baseline_error = "config [verification].baseline_run is not set"
    else:
        try:
            ctx.baseline = baseline_from_run(cfg.baseline_run)
        except (BuildError, OSError, KeyError, ValueError) as exc:
            ctx.baseline_error = str(exc)
    print(f"[baseline] {ctx.baseline.run_id if ctx.baseline else 'UNAVAILABLE: ' + str(ctx.baseline_error)}")

    ctx.validation = validate_package(
        frozen, set(ctx.baseline.collected_test_ids) if ctx.baseline else None,
        set(ctx.baseline.passed_test_ids) if ctx.baseline else None)
    rec.write_json(f"{vdir}/validation.json", ctx.validation.to_json())
    print(f"[validate] {'ok' if ctx.validation.ok() else ctx.validation.issues}")

    if ctx.baseline is not None:
        ctx.patch_check = _patch_check(cfg.baseline_run, frozen / "solution/feature.patch", ctx.baseline.base_commit)
        rec.write_json(f"{vdir}/patch-check.json", ctx.patch_check)
        print(f"[patch] applies cleanly: {ctx.patch_check['ok']}")

    static_ok = (ctx.validation.ok("structure", "harbor_config", "inventory", "metadata")
                 and ctx.baseline is not None and bool(ctx.patch_check and ctx.patch_check["ok"]))
    if ctx.environment_ready and static_ok:
        for agent in ("nop", "oracle"):
            print(f"[harbor] running {agent} ...", flush=True)
            execution = run_harbor(frozen, agent, rec.root / vdir / agent / "harbor-jobs", agent,
                                   cfg.harbor_timeout_seconds, cfg.keep_environments)
            ctx.evidence[f"{agent}_execution"] = _write_execution(rec, vdir, execution)
            setattr(ctx, agent, execution)
            rec.event("harbor_execution", agent=agent, environment_status=execution.environment_status,
                      reward=execution.reward, duration_seconds=execution.command.duration_seconds)
            print(f"[harbor] {agent}: environment={execution.environment_status} reward={execution.reward} "
                  f"({execution.command.duration_seconds}s)")
    elif not static_ok:
        print("[harbor] skipped: static mandatory gates failed")

    ctx.post_digest = package_snapshot(frozen)["digest"]
    meta = ctx.validation.metadata
    recon_doc = {}
    for agent in ("nop", "oracle"):
        execution = getattr(ctx, agent)
        if execution is None:
            continue
        try:
            recon = reconcile(execution, task_id, str(meta.get("base_commit")), ctx.validation.fail_to_pass,
                              ctx.validation.pass_to_pass, ctx.pre_digest, ctx.post_digest)
        except ArtifactError as exc:
            recon = Reconciliation(agent=agent)
            recon.checks.append(Check("reconciliation_completed", False, "ok", str(exc)))
        setattr(ctx, f"{agent}_recon", recon)
        recon_doc[agent] = recon.to_json()
        rec.write_json(f"{vdir}/{agent}/feature-results.json",
                       {"source": "derived from raw JUnit XML", "outcomes": recon.feature})
        rec.write_json(f"{vdir}/{agent}/regression-results.json",
                       {"source": "derived from raw JUnit XML", "outcomes": recon.regression})
        print(f"[reconcile] {agent}: {'ok' if recon.ok else 'FAILED ' + str(recon.failed())} "
              f"recomputed_reward={recon.recomputed_reward}")
    rec.write_json(f"{vdir}/reconciliation.json", recon_doc)

    gates = evaluate_gates(ctx)
    result = verdict(gates)
    result.update(task_id=task_id, package_digest=ctx.pre_digest,
                  invalidation="This verdict is valid only for the package with this digest; "
                               "any package change requires a fresh verification run.")
    rec.write_json(f"{vdir}/gates.json", gates_to_json(gates))
    rec.write_json(f"{vdir}/verdict.json", result)
    for g in gates:
        print(f"  {g.id} {g.status:8} {g.name}" + (f" -- {g.explanation}" if g.status != PASS and g.explanation else ""))
    print(f"[verdict] {result['verdict']}")

    rec.write_json("summary.json", {
        "run_id": rec.run_id, "command": "verify", "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(), "tasks": {task_id: {
            "verdict": result["verdict"], "package_digest": ctx.pre_digest,
            "nop_reward": ctx.nop.reward if ctx.nop else None,
            "oracle_reward": ctx.oracle.reward if ctx.oracle else None,
            "gates": {g.id: g.status for g in gates}}}})
    rec.finalize()
    sealed = verify_manifest(rec.root)
    print(f"[seal] manifest {'verified' if sealed.ok else 'FAILED'}: {rec.root}")
    if not sealed.ok:
        return EXIT_FAILED
    return {MECHANICAL_PASS: EXIT_OK, MECHANICAL_FAIL: EXIT_FAILED, INCOMPLETE: EXIT_BLOCKED}[result["verdict"]]


def is_verdict_current(task_dir: Path, verdict_path: Path) -> bool:
    """A prior verdict applies only while the package digest is unchanged."""
    recorded = json.loads(Path(verdict_path).read_text(encoding="utf-8")).get("package_digest")
    return recorded is not None and recorded == package_snapshot(task_dir)["digest"]
