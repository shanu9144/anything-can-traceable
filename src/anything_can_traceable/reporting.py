"""Read-only evidence aggregation and standalone report generation."""

from __future__ import annotations

import csv
import html
import io
import json
import shlex
from collections import Counter
from pathlib import Path

from .evidence.manifest import sha256_file, verify_manifest
from .evidence.recorder import RunRecorder
from .packaging import package_snapshot
from .verification.gates import GATE_NAMES, MECHANICAL_PASS
from .verification.mutation import mutation_settings


class ReportError(ValueError):
    pass


def _json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _inside_runs(runs_dir: Path, run_id: str) -> Path:
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise ReportError(f"invalid run id {run_id!r}")
    path = (Path(runs_dir) / run_id).resolve()
    if Path(runs_dir).resolve() not in path.parents:
        raise ReportError("source run is outside configured runs directory")
    return path


def _model_usage(run_id: str, root: Path, refs: list[dict]) -> list[dict]:
    entries = []
    gen_config = _json(root / "generation/config.json", {}) or {}
    gen_model = (gen_config.get("llm") or {}).get("model")
    gen_provider = (gen_config.get("llm") or {}).get("provider")
    calls = sorted((root / "generation/llm-calls").glob("*.json"))
    totals = Counter()
    retries = 0
    for path in calls:
        call = _json(path, {}) or {}
        retries += max(0, int(call.get("attempt", 1)) - 1)
        usage = call.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(key), int):
                totals[key] += usage[key]
        totals["latency_ms"] += int(float(call.get("latency_seconds") or 0) * 1000)
    if calls or gen_model:
        state = _json(root / "generation/state.json", {}) or {}
        repair_count = sum(len(candidate.get("repairs", [])) for candidate in state.get("candidates", []))
        entries.append({"run_id": run_id, "stage": "generation", "provider": gen_provider,
                        "model": gen_model, "requests": len(calls), "retries": retries,
                        "repair_attempts": repair_count, **dict(totals)})
    seen_audits = set()
    for ref in refs:
        audit_run = ref.get("audit_run")
        if not audit_run or audit_run in seen_audits:
            continue
        seen_audits.add(audit_run)
        audit_root = root.parent / audit_run
        if not verify_manifest(audit_root).ok:
            entries.append({"run_id": audit_run, "stage": "audit", "integrity_ok": False,
                            "requests": None, "token_usage": "unavailable due invalid evidence"})
            continue
        result = _json(audit_root / "audit/result.json", {}) or {}
        auditor = result.get("auditor") or {}
        call_files = sorted((audit_root / "audit/llm-calls").glob("*.json"))
        usage_totals = Counter()
        audit_retries = 0
        for path in call_files:
            call = _json(path, {}) or {}
            audit_retries += max(0, int(call.get("attempt", 1)) - 1)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = (call.get("usage") or {}).get(key)
                if isinstance(value, int):
                    usage_totals[key] += value
            usage_totals["latency_ms"] += int(float(call.get("latency_seconds") or 0) * 1000)
        entries.append({"run_id": audit_run, "stage": "audit", "provider": auditor.get("provider"),
                        "model": auditor.get("model"), "generation_model": auditor.get("generation_model"),
                        "audit_mode": auditor.get("audit_mode"), "requests": len(call_files),
                        "retries": audit_retries, **dict(usage_totals)})
    return entries


def _intelligence_stats(cfg, expected_baseline: str | None) -> dict:
    try:
        from .intelligence.engine import IntelligenceError, load_intelligence
        artifact_dir, key = load_intelligence(cfg)
        profile = _json(artifact_dir / "repository_profile.json", {}) or {}
        if expected_baseline and profile.get("baseline_commit") != expected_baseline:
            return {"available": False, "reason": "configured intelligence baseline does not match report source"}
        stats = profile.get("stats")
        if stats is not None:
            return {"available": True, "cache_key": key.get("_key"),
                    "baseline_commit": profile.get("baseline_commit"), "stats": stats}
    except (IntelligenceError, OSError, ValueError, KeyError):
        pass
    for profile_path in sorted(Path(cfg.runs_dir).glob("*/repository-intelligence/repository_profile.json"),
                               reverse=True):
        source_run = profile_path.parents[1]
        if not verify_manifest(source_run).ok:
            continue
        profile = _json(profile_path, {}) or {}
        if expected_baseline and profile.get("baseline_commit") != expected_baseline:
            continue
        index_summary = _json(source_run / "summary.json", {}) or {}
        return {"available": True, "source_run": source_run.name,
                "manifest_sha256": sha256_file(source_run / "manifest.json"),
                "baseline_commit": profile.get("baseline_commit"),
                "stats": profile.get("stats") or index_summary.get("stats")}
    return {"available": False, "reason": "verified repository-intelligence statistics unavailable"}


def _generation_data(cfg, run_id: str) -> tuple[dict, list[dict], dict, dict, list[dict]]:
    runs_dir = cfg.runs_dir
    root = _inside_runs(runs_dir, run_id)
    seal = verify_manifest(root)
    if not seal.ok:
        raise ReportError(f"source run {run_id} failed its evidence manifest")
    manifest_hash = sha256_file(root / "manifest.json") if (root / "manifest.json").is_file() else None
    run_summary = _json(root / "summary.json", {}) or {}
    if run_summary.get("command") == "mutate":
        mutation_source = _json(root / "mutation/source.json", {}) or {}
        source_verification_id = mutation_source.get("source_run")
        source_records = [{"run_id": run_id, "manifest_sha256": manifest_hash,
                           "manifest_ok": seal.ok, "kind": "mutation"}]
        source_valid = False
        source_task = {}
        if source_verification_id:
            vroot = _inside_runs(runs_dir, source_verification_id)
            vseal = verify_manifest(vroot)
            vhash = sha256_file(vroot / "manifest.json") if (vroot / "manifest.json").is_file() else None
            source_records.append({"run_id": source_verification_id, "manifest_sha256": vhash,
                                   "manifest_ok": vseal.ok, "kind": "verification"})
            vsummary = _json(vroot / "summary.json", {}) or {}
            task_id = mutation_source.get("task_id")
            task_result = (vsummary.get("tasks") or {}).get(task_id, {})
            package_dir = vroot / "tasks" / str(task_id or "")
            digest_ok = package_dir.is_dir() and package_snapshot(package_dir)["digest"] == \
                mutation_source.get("package_digest")
            source_valid = (vseal.ok and vhash == mutation_source.get("source_manifest_sha256")
                            and task_result.get("verdict") == MECHANICAL_PASS and digest_ok
                            and task_result.get("package_digest") == mutation_source.get("package_digest"))
            if package_dir.is_dir():
                try:
                    import tomllib
                    source_task = tomllib.loads((package_dir / "task.toml").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    source_task = {}
        fixture = bool(mutation_source.get("development_fixture") or
                       (source_task.get("metadata") or {}).get("development_fixture"))
        mutation_counts = run_summary.get("counts") or {}
        generated_mutations = {} if fixture else mutation_counts
        fixture_mutations = mutation_counts if fixture else {}
        matrix = [{"candidate_id": None, "task_id": mutation_source.get("task_id"),
                   "title": (source_task.get("metadata") or {}).get("title"), "capability": None,
                   "state": run_summary.get("status", "unknown"), "mechanical_pass": source_valid,
                   "attempted": False, "nop_reward": None, "oracle_reward": None,
                   "verification_run": source_verification_id, "mutation_run": run_id, "audit_run": None,
                   "reason": run_summary.get("error"), "development_fixture": fixture,
                   "missing_evidence": not source_valid}]
        summary = {"run_id": run_id, "status": run_summary.get("status", "unknown"),
                   "requested_verified_tasks": 0,
                   "counts": {"discovered_candidates": 0, "attempted_candidates": 0,
                              "mechanically_passing_generated_tasks": 0, "fully_verified_generated_tasks": 0,
                              "pending_audits": 0, "rejected_candidates": 0,
                              "environmental_or_blocked_candidates": 0,
                              "development_fixtures": int(fixture), "missing_evidence_candidates": int(not source_valid)},
                   "baseline_identity": {"commit": (source_task.get("metadata") or {}).get("base_commit"),
                                         "phase0_run": (source_task.get("metadata") or {}).get("baseline_run")},
                   "repository_intelligence": {"available": False,
                                               "reason": "not applicable to standalone mutation evidence"},
                   "mutation_outcomes": generated_mutations, "fixture_mutation_outcomes": fixture_mutations,
                   "mutation_scores": [run_summary["score"]] if run_summary.get("score") is not None and not fixture else [],
                   "fixture_mutation_scores": [run_summary["score"]] if run_summary.get("score") is not None and fixture else [],
                   "nop_rewards": [], "oracle_rewards": [], "mechanical_gate_counts": {},
                   "semantic_audit_outcomes": {}, "audit_modes": {},
                   "reconciled_test_outcomes": {agent: {suite: {} for suite in ("feature", "regression")}
                                                   for agent in ("nop", "oracle")},
                   "repair_attempts": 0, "execution_durations_seconds": {"mutation": run_summary.get("execution_seconds")},
                   "evidence_integrity": {"ok": all(item["manifest_ok"] for item in source_records)
                                          and source_valid, "sources": source_records}}
        return summary, matrix, {"failure_reasons": {}, "blocked": int(not source_valid), "non_passing_tests": []}, \
            {"models": []}, []
    if not (root / "generation/state.json").is_file() and run_summary.get("command") == "verify":
        tasks = run_summary.get("tasks", {}) if isinstance(run_summary.get("tasks"), dict) else {}
        matrix, gates = [], Counter()
        outcomes = {agent: {kind: Counter() for kind in ("feature", "regression")} for agent in ("nop", "oracle")}
        test_failures = []
        fixture_pass = fixture_fail = 0
        for task_id, result in sorted(tasks.items()):
            task_toml = root / "tasks" / task_id / "task.toml"
            metadata = {}
            if task_toml.is_file():
                try:
                    import tomllib
                    metadata = tomllib.loads(task_toml.read_text(encoding="utf-8")).get("metadata", {})
                except (OSError, ValueError):
                    metadata = {}
            fixture = bool(metadata.get("development_fixture"))
            if fixture and result.get("verdict") == MECHANICAL_PASS:
                fixture_pass += 1
            elif fixture and result.get("verdict") != MECHANICAL_PASS:
                fixture_fail += 1
            for gate, state in (result.get("gates") or {}).items():
                gates[f"{gate}:{state}"] += 1
            reconciliation = _json(root / "verification" / task_id / "reconciliation.json", {}) or {}
            for agent in ("nop", "oracle"):
                for kind in ("feature", "regression"):
                    observed = (reconciliation.get(agent) or {}).get(kind) or {}
                    outcomes[agent][kind].update(observed.values())
                    nonpass = {test_id: state for test_id, state in observed.items() if state != "passed"}
                    if nonpass:
                        test_failures.append({"task_id": task_id, "agent": agent, "suite": kind,
                                              "outcomes": nonpass})
            matrix.append({"candidate_id": None, "task_id": task_id, "title": metadata.get("title"),
                           "capability": metadata.get("category"), "state": result.get("verdict"),
                           "mechanical_pass": result.get("verdict") == MECHANICAL_PASS,
                           "attempted": True, "nop_reward": result.get("nop_reward"),
                           "oracle_reward": result.get("oracle_reward"), "verification_run": run_id,
                           "mutation_run": None, "audit_run": None, "reason": None,
                           "development_fixture": fixture})
        source = {"run_id": run_id, "manifest_sha256": manifest_hash, "manifest_ok": True, "kind": "verification"}
        summary = {"run_id": run_id, "status": "verification", "requested_verified_tasks": 0,
            "counts": {"discovered_candidates": 0, "attempted_candidates": 0,
                       "mechanically_passing_generated_tasks": 0, "fully_verified_generated_tasks": 0,
                       "pending_audits": 0, "rejected_candidates": 0,
                       "environmental_or_blocked_candidates": 0, "development_fixtures": sum(
                           int(row["development_fixture"]) for row in matrix),
                       "fixture_mechanical_passes": fixture_pass, "fixture_mechanical_failures": fixture_fail},
            "nop_rewards": [r["nop_reward"] for r in tasks.values() if isinstance(r.get("nop_reward"), (int, float))],
            "oracle_rewards": [r["oracle_reward"] for r in tasks.values() if isinstance(r.get("oracle_reward"), (int, float))],
            "mechanical_gate_counts": dict(sorted(gates.items())), "semantic_audit_outcomes": {}, "audit_modes": {},
            "mutation_outcomes": {}, "mutation_scores": [],
            "reconciled_test_outcomes": {agent: {kind: dict(sorted(outcomes[agent][kind].items()))
                for kind in ("feature", "regression")} for agent in ("nop", "oracle")},
            "repair_attempts": 0, "execution_durations_seconds": {"verification": None},
            "evidence_integrity": {"ok": True, "sources": [source]}}
        return summary, matrix, {"failure_reasons": {}, "blocked": 0, "non_passing_tests": test_failures}, \
            {"models": []}, []
    refs = []
    for path in sorted((root / "generation/candidates").glob("**/verification_reference.json")):
        data = _json(path, {}) or {}
        cand_dir = path.parent.parent
        revision = path.parent.name
        audit = _json(path.parent / "audit_reference.json", {}) or {}
        mutation = _json(path.parent / "mutation_reference.json", {}) or {}
        refs.append({"candidate_id": cand_dir.name, "revision": revision,
                     "verification_run": data.get("verification_run"), "audit_run": audit.get("audit_run"),
                     "mutation_run": mutation.get("mutation_run"), "verification_reference": data})
    state = _json(root / "generation/state.json", {}) or {}
    candidates = state.get("candidates", []) if isinstance(state.get("candidates"), list) else []
    matrix, failures, source_records = [], Counter(), [{"run_id": run_id, "manifest_sha256": manifest_hash,
                                                         "manifest_ok": seal.ok, "kind": "generation"}]
    candidate_refs = {(r["candidate_id"], r["revision"]): r for r in refs}
    audit_counter, mutation_counter, audit_modes, mutation_scores = Counter(), Counter(), Counter(), []
    verified_count = mechanical_count = pending_count = rejected_count = blocked_count = 0
    gate_counter = Counter()
    stage_durations = Counter()
    test_outcomes = {agent: {kind: Counter() for kind in ("feature", "regression")} for agent in ("nop", "oracle")}
    test_failures = []
    nop_rewards, oracle_rewards = [], []
    for cand in candidates:
        status = cand.get("state", "UNKNOWN")
        for stage, seconds in (cand.get("notes", {}).get("durations_seconds", {}) or {}).items():
            if isinstance(seconds, (int, float)):
                stage_durations[stage] += seconds
        task_id = cand.get("task_id")
        package_meta = {}
        if task_id:
            task_toml = root / "tasks" / task_id / "task.toml"
            if task_toml.is_file():
                try:
                    import tomllib
                    package_meta = tomllib.loads(task_toml.read_text(encoding="utf-8")).get("metadata", {})
                except (OSError, ValueError):
                    package_meta = {}
        development_fixture = bool(package_meta.get("development_fixture"))
        attempted = bool((cand.get("notes") or {}).get("attempted")) or any(
                        event.get("to") in {"SPECIFIED", "TESTS_GENERATED", "SOLUTION_GENERATED", "PACKAGED",
                                             "MECHANICAL_RUNNING", "MECHANICAL_PASS", "MECHANICAL_FAIL"}
                        for event in cand.get("history", []))
        ref = candidate_refs.get((cand.get("id"), f"rev-{cand.get('revision', 1)}"), {})
        verification_id = ref.get("verification_run") or ((cand.get("verification_runs") or [None])[-1])
        verification_data = {}
        verification_valid = False
        candidate_test_counts = {agent: {kind: Counter() for kind in ("feature", "regression")}
                                 for agent in ("nop", "oracle")}
        if verification_id:
            vroot = _inside_runs(runs_dir, verification_id)
            vseal = verify_manifest(vroot)
            vmhash = sha256_file(vroot / "manifest.json") if (vroot / "manifest.json").is_file() else None
            source_records.append({"run_id": verification_id, "manifest_sha256": vmhash,
                                   "manifest_ok": vseal.ok, "kind": "verification"})
            if vseal.ok:
                vsummary = _json(vroot / "summary.json", {}) or {}
                tasks = vsummary.get("tasks", {})
                verification_data = tasks.get(cand.get("task_id"), {}) if isinstance(tasks, dict) else {}
                verification_valid = verification_data.get("verdict") == MECHANICAL_PASS
                reconciliation = _json(vroot / "verification" / cand.get("task_id", "") / "reconciliation.json", {}) or {}
                for agent in ("nop", "oracle"):
                    for kind in ("feature", "regression"):
                        observed = (reconciliation.get(agent) or {}).get(kind) or {}
                        test_outcomes[agent][kind].update(observed.values())
                        candidate_test_counts[agent][kind].update(observed.values())
                        nonpass = {test_id: outcome for test_id, outcome in observed.items() if outcome != "passed"}
                        if nonpass:
                            test_failures.append({"task_id": cand.get("task_id"), "agent": agent,
                                                  "suite": kind, "outcomes": nonpass})
            for gate, result in (verification_data.get("gates") or {}).items():
                gate_counter[f"{gate}:{result}"] += 1
            if isinstance(verification_data.get("nop_reward"), (int, float)):
                nop_rewards.append(verification_data["nop_reward"])
            if isinstance(verification_data.get("oracle_reward"), (int, float)):
                oracle_rewards.append(verification_data["oracle_reward"])
        mechanically_passed = verification_valid and any(
            event.get("to") == MECHANICAL_PASS for event in cand.get("history", []))
        if mechanically_passed and not development_fixture:
            mechanical_count += 1
        audit_valid = False
        audit_id = ref.get("audit_run")
        if audit_id and verification_valid:
            aroot = _inside_runs(runs_dir, audit_id)
            if verify_manifest(aroot).ok:
                audit_result = _json(aroot / "audit/result.json", {}) or {}
                from .audit import _decision
                audit_valid = (audit_result.get("source_run") == verification_id
                    and audit_result.get("task_id") == cand.get("task_id")
                    and audit_result.get("package_digest") == cand.get("package_digest")
                    and audit_result.get("source_unchanged") is True
                    and _decision(True, audit_result.get("response")) == "VERIFIED"
                    and audit_result.get("decision") == "VERIFIED")
        mutation_valid = True
        if mutation_settings(cfg)["required_for_publication"]:
            mutation_id = ref.get("mutation_run")
            mutation_valid = False
            if mutation_id:
                mroot = _inside_runs(runs_dir, mutation_id)
                if verify_manifest(mroot).ok:
                    msummary = _json(mroot / "summary.json", {}) or {}
                    msource = _json(mroot / "mutation/source.json", {}) or {}
                    mutation_valid = msummary.get("status") == "PASS" \
                        and msource.get("source_run") == verification_id
        fully_verified = status == "VERIFIED" and mechanically_passed and audit_valid and mutation_valid \
            and not development_fixture
        if fully_verified:
            verified_count += 1
        elif status == "PENDING_AUDIT" and not development_fixture:
            pending_count += 1
        elif status in ("REJECTED", "REJECTED_SEMANTIC", "REJECTED_MECHANICAL", "MUTATION_FAIL", "MECHANICAL_FAIL") \
                and not development_fixture:
            rejected_count += 1
        elif status == "BLOCKED" and not development_fixture:
            blocked_count += 1
        rejection = cand.get("rejection") or {}
        reason = rejection.get("reason") or cand.get("notes", {}).get("audit_error") or ""
        if not reason and status in ("REJECTED", "REJECTED_SEMANTIC", "REJECTED_MECHANICAL", "MUTATION_FAIL",
                                     "BLOCKED", "MECHANICAL_FAIL") and cand.get("history"):
            reason = (cand["history"][-1] or {}).get("reason", "")
        if reason:
            failures[str(reason)] += 1
        missing_evidence = bool((status == "VERIFIED" and not fully_verified) or
                                (any(e.get("to") == MECHANICAL_PASS for e in cand.get("history", []))
                                 and not verification_valid)) and not development_fixture
        matrix.append({"candidate_id": cand.get("id"), "task_id": task_id,
                       "title": package_meta.get("title") or (cand.get("proposal") or {}).get("title"),
                       "capability": cand.get("capability"),
                       "state": status, "mechanical_pass": mechanically_passed,
                       "attempted": attempted,
                       "nop_reward": verification_data.get("nop_reward"),
                       "oracle_reward": verification_data.get("oracle_reward"),
                       "reconciled_test_outcomes": {agent: {kind: dict(candidate_test_counts[agent][kind])
                           for kind in ("feature", "regression")} for agent in ("nop", "oracle")},
                       "repair_attempts": len(cand.get("repairs", [])),
                       "verification_run": verification_id, "mutation_run": ref.get("mutation_run"),
                       "audit_run": ref.get("audit_run"), "reason": reason,
                       "missing_evidence": missing_evidence,
                       "development_fixture": development_fixture})
    for ref in refs:
        for run_key, kind in (("audit_run", "audit"), ("mutation_run", "mutation")):
            linked = ref.get(run_key)
            if not linked:
                continue
            lroot = _inside_runs(runs_dir, linked)
            lseal = verify_manifest(lroot)
            lhash = sha256_file(lroot / "manifest.json") if (lroot / "manifest.json").is_file() else None
            source_records.append({"run_id": linked, "manifest_sha256": lhash,
                                   "manifest_ok": lseal.ok, "kind": kind})
            if lseal.ok and kind == "audit":
                result = _json(lroot / "audit/result.json", {}) or {}
                if result.get("decision"):
                    audit_counter[result["decision"]] += 1
                audit_modes[(result.get("auditor") or {}).get("audit_mode", "UNAVAILABLE")] += 1
            elif lseal.ok and kind == "mutation":
                msummary = _json(lroot / "summary.json", {}) or {}
                mutation_counter.update(msummary.get("counts") or {})
                if isinstance(msummary.get("score"), (int, float)):
                    mutation_scores.append(msummary["score"])
    source_records = list({record["run_id"]: record for record in source_records}.values())
    generation_config = _json(root / "generation/config.json", {}) or {}
    baseline_commit = generation_config.get("baseline_commit")
    summary = {"run_id": run_id, "status": (_json(root / "summary.json", {}) or {}).get("status", "unknown"),
        "requested_verified_tasks": (_json(root / "summary.json", {}) or {}).get("requested"),
        "baseline_identity": {"commit": baseline_commit,
                              "phase0_run": generation_config.get("phase0_run")},
        "repository_intelligence": _intelligence_stats(cfg, baseline_commit),
        "counts": {"discovered_candidates": sum(not row["development_fixture"] for row in matrix),
                   "attempted_candidates": sum(1 for row in matrix if row["attempted"] and not row["development_fixture"]),
                   "mechanically_passing_generated_tasks": mechanical_count, "fully_verified_generated_tasks": verified_count,
                   "pending_audits": pending_count, "rejected_candidates": rejected_count,
                   "environmental_or_blocked_candidates": blocked_count,
                   "development_fixtures": sum(bool(c["development_fixture"]) for c in matrix),
                   "missing_evidence_candidates": sum(bool(c["missing_evidence"]) for c in matrix)},
        "nop_rewards": nop_rewards, "oracle_rewards": oracle_rewards,
        "mechanical_gate_counts": dict(sorted(gate_counter.items())),
        "semantic_audit_outcomes": dict(sorted(audit_counter.items())),
        "audit_modes": dict(sorted(audit_modes.items())),
        "mutation_outcomes": dict(sorted(mutation_counter.items())),
        "mutation_scores": mutation_scores,
        "reconciled_test_outcomes": {agent: {kind: dict(sorted(test_outcomes[agent][kind].items()))
            for kind in ("feature", "regression")} for agent in ("nop", "oracle")},
        "repair_attempts": sum(len(c.get("repairs", [])) for c in candidates),
        "execution_durations_seconds": dict(sorted(stage_durations.items())),
        "evidence_integrity": {"ok": all(s["manifest_ok"] for s in source_records), "sources": source_records}}
    usage = _model_usage(run_id, root, refs)
    return summary, matrix, {"failure_reasons": dict(failures), "blocked": blocked_count,
                             "non_passing_tests": test_failures}, \
        {"models": usage}, refs


def _html_report(summary: dict, matrix: list[dict]) -> str:
    counts = "".join(f"<tr><th>{html.escape(k.replace('_', ' ').title())}</th><td>{html.escape(str(v))}</td></tr>"
                     for k, v in summary["counts"].items())
    def simple_table(title: str, data: dict) -> str:
        rows = "".join(f"<tr><th>{html.escape(str(key))}</th><td><code>{html.escape(json.dumps(value, sort_keys=True))}</code></td></tr>"
                       for key, value in data.items())
        return f"<h2>{html.escape(title)}</h2><table>{rows}</table>"

    baselines = "".join("<tr><td>" + html.escape(json.dumps(item, sort_keys=True)) + "</td></tr>"
                         for item in summary.get("baseline_identities", []))
    repo = summary.get("repository_intelligence") or {"available": False}
    repo_html = ("<pre>" + html.escape(json.dumps(repo, indent=2, sort_keys=True)) + "</pre>")
    test_results = simple_table("Reconciled test outcomes", summary.get("reconciled_test_outcomes", {}))
    audits = simple_table("Semantic audit outcomes", summary.get("semantic_audit_outcomes", {})) + \
        simple_table("Audit modes", summary.get("audit_modes", {}))
    mutations = simple_table("Mutation outcomes", summary.get("mutation_outcomes", {})) + \
        simple_table("Mutation scores", {"scores": summary.get("mutation_scores", []),
                                          "aggregate": summary.get("mutation_score")}) + \
        simple_table("Development fixture mutation outcomes", summary.get("fixture_mutation_outcomes", {})) + \
        simple_table("Development fixture mutation scores", {"scores": summary.get("fixture_mutation_scores", [])})
    model_rows = "".join("<tr>" + "".join("<td>" + html.escape(str(entry.get(key, ""))) + "</td>"
                       for key in ("stage", "provider", "model", "requests", "retries", "total_tokens", "latency_ms")) + "</tr>"
                       for entry in (summary.get("model_usage") or {}).get("models", []))
    model_html = ("<h2>Model usage</h2><table><thead><tr>" +
                  "".join(f"<th>{header}</th>" for header in ("Stage", "Provider", "Model", "Requests", "Retries", "Tokens", "Latency ms")) +
                  "</tr></thead><tbody>" + model_rows + "</tbody></table>")
    failure_html = simple_table("Failure analysis", summary.get("failure_analysis", {}))
    rows = "".join("<tr>" + "".join(f"<td>{html.escape(str(row.get(k) if row.get(k) is not None else ''))}</td>"
                                  for k in ("task_id", "title", "capability", "state", "mechanical_pass",
                                            "nop_reward", "oracle_reward", "verification_run", "audit_run", "mutation_run",
                                            "development_fixture", "missing_evidence")) +
                   "</tr>" for row in matrix)
    return ("<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><title>Anything Can Traceable evidence report</title>"
        "<style>body{font:15px system-ui;margin:2rem;color:#18212b}table{border-collapse:collapse;margin:1rem 0;width:100%}"
        "th,td{border:1px solid #ccd3da;padding:.45rem;text-align:left;vertical-align:top}th{background:#edf2f6}"
        "code,pre{overflow-wrap:anywhere;white-space:pre-wrap}</style>"
        "<h1>Task factory evidence report</h1><h2>Counts</h2><table>" + counts + "</table>"
        "<h2>Baseline identity</h2><table>" + baselines + "</table>"
        "<h2>Repository intelligence</h2>" + repo_html + model_html + test_results + audits + mutations + failure_html +
        "<h2>Generated candidate matrix</h2><table><thead><tr>" +
        "".join(f"<th>{h}</th>" for h in ("Task", "Title", "Area", "State", "Mechanical pass", "NOP", "Oracle",
                                           "Verification run", "Audit run", "Mutation run", "Development fixture",
                                           "Missing evidence")) +
        "</tr></thead><tbody>" + rows + "</tbody></table><p>Evidence integrity: " +
        ("verified" if summary["evidence_integrity"]["ok"] else "failed or incomplete") + "</p></html>")


def create_report(cfg, run_ids: list[str]) -> tuple[int, Path, dict]:
    if not run_ids:
        raise ReportError("at least one --run is required")
    run_ids = list(dict.fromkeys(run_ids))
    summaries, matrices, failures, usages, all_refs = [], [], [], [], []
    for run_id in run_ids:
        summary, matrix, failure, usage, refs = _generation_data(cfg, run_id)
        summaries.append(summary)
        matrices.extend(matrix)
        failures.append(failure)
        usages.extend(usage["models"])
        all_refs.append({"run_id": run_id, "candidates": refs})
    counts = Counter()
    for summary in summaries:
        counts.update(summary["counts"])
    counts["development_fixtures"] = len({str(row.get("task_id")) for row in matrices
                                          if row.get("development_fixture") and row.get("task_id")})
    def aggregate_counter(key: str) -> dict:
        combined_counter = Counter()
        for item in summaries:
            combined_counter.update(item.get(key, {}))
        return dict(sorted(combined_counter.items()))
    test_outcomes = {agent: {suite: Counter() for suite in ("feature", "regression")}
                     for agent in ("nop", "oracle")}
    for item in summaries:
        for agent in ("nop", "oracle"):
            for suite in ("feature", "regression"):
                test_outcomes[agent][suite].update(
                    (item.get("reconciled_test_outcomes", {}).get(agent, {}).get(suite) or {}))
    durations = Counter()
    for item in summaries:
        for stage, seconds in (item.get("execution_durations_seconds") or {}).items():
            if isinstance(seconds, (int, float)):
                durations[stage] += seconds
    evidence_sources = [source for summary in summaries for source in summary["evidence_integrity"]["sources"]]
    integrity_ok = all(source["manifest_ok"] for source in evidence_sources)
    combined = {"source_generation_runs": run_ids, "source_run_statuses": [
                    {"run_id": s.get("run_id"), "status": s.get("status"),
                     "requested_verified_tasks": s.get("requested_verified_tasks")} for s in summaries],
        "counts": dict(counts),
        "baseline_identities": list({json.dumps(s.get("baseline_identity", {}), sort_keys=True):
                                      s.get("baseline_identity", {}) for s in summaries}.values()),
        "repository_intelligence": next((s["repository_intelligence"] for s in summaries
                                           if (s.get("repository_intelligence") or {}).get("available")),
                                          {"available": False,
                                           "reason": "verified repository-intelligence statistics unavailable"}),
        "requested_verified_tasks": sum(s.get("requested_verified_tasks") or 0 for s in summaries),
        "nop_rewards": [value for s in summaries for value in s["nop_rewards"]],
        "oracle_rewards": [value for s in summaries for value in s["oracle_rewards"]],
        "mechanical_gate_counts": aggregate_counter("mechanical_gate_counts"),
        "semantic_audit_outcomes": aggregate_counter("semantic_audit_outcomes"),
        "audit_modes": aggregate_counter("audit_modes"),
        "mutation_outcomes": aggregate_counter("mutation_outcomes"),
        "fixture_mutation_outcomes": aggregate_counter("fixture_mutation_outcomes"),
        "mutation_scores": [value for s in summaries for value in s["mutation_scores"]],
        "fixture_mutation_scores": [value for s in summaries for value in s.get("fixture_mutation_scores", [])],
        "reconciled_test_outcomes": {agent: {suite: dict(sorted(test_outcomes[agent][suite].items()))
            for suite in ("feature", "regression")} for agent in ("nop", "oracle")},
        "execution_durations_seconds": dict(sorted(durations.items())),
        "repair_attempts": sum(s.get("repair_attempts", 0) for s in summaries),
        "mutation_score": (sum(s["mutation_outcomes"].get("KILLED", 0) for s in summaries) /
                           max(1, sum(s["mutation_outcomes"].get(k, 0) for s in summaries
                                      for k in ("KILLED", "SURVIVED")))
                           if sum(s["mutation_outcomes"].get(k, 0) for s in summaries
                                  for k in ("KILLED", "SURVIVED")) else None),
        "evidence_integrity": {"ok": integrity_ok, "sources": evidence_sources},
        "denominators": {"mechanical_pass_rate": "mechanically passing generated tasks / attempted candidates",
                         "verified_rate": "fully verified generated tasks / attempted candidates",
                         "fixtures_excluded": True, "missing_evidence_is_not_zero": True,
                         "mocked_execution_count": None},
        "mocked_execution_assessment": "unavailable; source runs do not consistently record a mock marker",
        "rates": {"mechanical_pass_rate": (counts.get("mechanically_passing_generated_tasks", 0) /
                         counts.get("attempted_candidates", 1) if counts.get("attempted_candidates", 0) else None),
                  "verified_rate": (counts.get("fully_verified_generated_tasks", 0) /
                         counts.get("attempted_candidates", 1) if counts.get("attempted_candidates", 0) else None)}}
    failure_counts = Counter()
    for failure in failures:
        failure_counts.update(failure.get("failure_reasons", {}))
    failure_doc = {"failure_reasons": dict(failure_counts), "blocked_candidates": sum(f.get("blocked", 0) for f in failures),
                   "missing_or_invalid_sources": [s for s in evidence_sources if not s["manifest_ok"]],
                   "non_passing_tests": [test for f in failures for test in f.get("non_passing_tests", [])]}
    def usage_total(key):
        return sum(m.get(key) for m in usages if isinstance(m.get(key), (int, float)))
    model_doc = {"models": usages, "totals": {"requests": usage_total("requests"),
        "prompt_tokens": usage_total("prompt_tokens"), "completion_tokens": usage_total("completion_tokens"),
        "total_tokens": usage_total("total_tokens"), "latency_ms": usage_total("latency_ms")},
        "missing_usage_records": sum(m.get("requests") is None for m in usages)}
    combined["model_usage"] = model_doc
    combined["failure_analysis"] = failure_doc
    recorder = RunRecorder(cfg.runs_dir)
    recorder.write_json("summary.json", {"report_run_id": recorder.run_id, **combined})
    recorder.write_json("failure_analysis.json", failure_doc)
    recorder.write_json("model_usage.json", model_doc)
    recorder.write_json("sources.json", {"generation_runs": all_refs, "evidence_sources": evidence_sources})
    fields = ["candidate_id", "task_id", "title", "capability", "state", "mechanical_pass", "nop_reward",
              "oracle_reward", "verification_run", "mutation_run", "audit_run", "reason", "development_fixture",
              "missing_evidence", "attempted", "repair_attempts", "reconciled_test_outcomes"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows({**row, "reconciled_test_outcomes": json.dumps(
        row.get("reconciled_test_outcomes", {}), sort_keys=True)} for row in matrices)
    recorder.write_text("task_matrix.csv", stream.getvalue())
    recorder.write_text("report.html", _html_report(combined, matrices))
    report_command = "python -m anything_can_traceable report --config configs/click-8.5.1.toml " + \
        " ".join(f"--run {shlex.quote(rid)}" for rid in run_ids)
    reproduction_lines = ["# Reproduction", "", "Rebuild this evidence report from the same sealed source runs:",
                         "", "```bash", report_command, "```", "", "Original generation commands:"]
    for rid in run_ids:
        source = _inside_runs(cfg.runs_dir, rid)
        run_config = _json(source / "run_config.json", {}) or {}
        command = run_config.get("reproduction_command")
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            reproduction_lines += ["", f"Run `{rid}`:", "", "```bash", shlex.join(command), "```"]
        elif run_config.get("command") == "generate":
            reproduction_lines += ["", f"Run `{rid}` has no original argv recorded; its sealed run config is retained. "
                                  "A resume attempt is a continuation, not a deterministic replay."]
    reproduction_lines += ["", "The report aggregates only the listed sealed generation and verification runs and their "
                           "referenced mutation and audit runs. Development fixtures are excluded from generated-task "
                           "counts. Model-generated executions are not deterministic replays."]
    recorder.write_text("reproduction.md", "\n".join(reproduction_lines) + "\n")
    recorder.finalize()
    report_seal = verify_manifest(recorder.root)
    return (0 if report_seal.ok and integrity_ok else 1), recorder.root, {
        "report_run_id": recorder.run_id, "source_generation_runs": run_ids,
        "counts": combined["counts"], "evidence_integrity_ok": integrity_ok,
        "report_manifest_ok": report_seal.ok}
