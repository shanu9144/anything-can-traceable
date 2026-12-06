"""Publish only generated task packages whose configured evidence gates are complete."""

from __future__ import annotations

import json
import shutil
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from .audit import _decision
from .evidence.manifest import sha256_file, verify_manifest
from .packaging import baseline_from_run, package_snapshot, validate_package
from .verification.gates import GATE_NAMES, MECHANICAL_PASS
from .verification.mutation import mutation_settings


class PublishError(ValueError):
    pass


def publish_verified_run(cfg, run_id: str, out_dir: str | Path) -> tuple[Path, dict]:
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise PublishError("generation run must be a run ID inside runs_dir")
    runs_root = Path(cfg.runs_dir).resolve()
    generation_run = (runs_root / run_id).resolve()
    if runs_root not in generation_run.parents:
        raise PublishError("generation run must be inside runs_dir")
    if not generation_run.is_dir() or not verify_manifest(generation_run).ok:
        raise PublishError("generation run is missing or its evidence manifest is invalid")
    try:
        state = json.loads((generation_run / "generation/state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishError(f"generation state is unavailable: {exc}") from exc
    required_mutation = mutation_settings(cfg)["required_for_publication"]
    raw_auditor = cfg.extensions.get("auditor", {})
    publication = cfg.extensions.get("publication", {})
    if not isinstance(publication, dict) or set(publication) - {"require_semantic_audit"}:
        raise PublishError("[publication] has invalid fields")
    require_audit = bool(publication.get("require_semantic_audit", True))
    require_distinct = bool(raw_auditor.get("require_distinct_model", False)) if isinstance(raw_auditor, dict) else False
    baseline = baseline_from_run(cfg.baseline_run)
    destination = Path(out_dir).resolve()
    if destination == runs_root or runs_root in destination.parents or destination in runs_root.parents:
        raise PublishError("export directory must not overlap runs_dir")
    if generation_run in destination.parents or destination == generation_run:
        raise PublishError("export directory must be outside the source generation run")
    if destination.exists() and any(destination.iterdir()):
        raise PublishError("export directory already exists and is not empty")
    candidates = state.get("candidates", [])
    eligible = [cand for cand in candidates if cand.get("state") == "VERIFIED"]
    if not eligible:
        raise PublishError("generation run contains no VERIFIED generated tasks")
    staging = destination.with_name(destination.name + ".staging")
    if staging.exists():
        raise PublishError(f"staging directory already exists: {staging}")
    staging.mkdir(parents=True)
    exported = []
    try:
        for cand in eligible:
            task_id = cand.get("task_id")
            if not task_id:
                raise PublishError(f"verified candidate {cand.get('id')} has no task id")
            task_dir = generation_run / "tasks" / task_id
            try:
                metadata = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8")).get("metadata", {})
            except (OSError, ValueError) as exc:
                raise PublishError(f"task {task_id} metadata is unavailable: {exc}") from exc
            if metadata.get("development_fixture"):
                raise PublishError(f"development fixture {task_id} cannot be published as generated output")
            if metadata.get("base_commit") != baseline.base_commit:
                raise PublishError(f"task {task_id} does not use the configured verified baseline")
            snapshot = package_snapshot(task_dir)
            if snapshot["digest"] != cand.get("package_digest"):
                raise PublishError(f"task {task_id} package digest differs from generation state")
            if not validate_package(task_dir, set(baseline.collected_test_ids),
                                    set(baseline.passed_test_ids)).ok():
                raise PublishError(f"task {task_id} failed package validation")
            verification_ids = cand.get("verification_runs", [])
            if not verification_ids:
                raise PublishError(f"task {task_id} has no mechanical verification run")
            verification_id = verification_ids[-1]
            vroot = Path(cfg.runs_dir) / verification_id
            vseal = verify_manifest(vroot)
            if not vseal.ok:
                raise PublishError(f"task {task_id} verification evidence manifest is invalid")
            verdict_files = list((vroot / "verification").glob("*/verdict.json"))
            if len(verdict_files) != 1:
                raise PublishError(f"task {task_id} verification evidence must contain one verdict")
            verdict = json.loads(verdict_files[0].read_text(encoding="utf-8"))
            gates = json.loads((verdict_files[0].parent / "gates.json").read_text(encoding="utf-8"))
            gate_map = {g.get("id"): g.get("status") for g in gates if isinstance(g, dict)}
            if verdict.get("verdict") != MECHANICAL_PASS or verdict.get("task_id") != task_id \
                    or verdict.get("package_digest") != snapshot["digest"] \
                    or set(gate_map) != set(GATE_NAMES) or any(gate_map.get(g) != "PASS" for g in GATE_NAMES):
                raise PublishError(f"task {task_id} lacks a complete matching G01-G18 MECHANICAL_PASS")
            evidence_refs = [{"run_id": verification_id,
                              "manifest_sha256": sha256_file(vroot / "manifest.json")}]
            revision_dir = generation_run / "generation/candidates" / cand["id"] / f"rev-{cand.get('revision', 1)}"
            audit_ref = json.loads((revision_dir / "audit_reference.json").read_text(encoding="utf-8"))
            audit_id = audit_ref.get("audit_run")
            if require_audit:
                if not audit_id:
                    raise PublishError(f"task {task_id} has no semantic audit evidence")
                aroot = Path(cfg.runs_dir) / audit_id
                if not verify_manifest(aroot).ok:
                    raise PublishError(f"task {task_id} audit evidence manifest is invalid")
                audit_result = json.loads((aroot / "audit/result.json").read_text(encoding="utf-8"))
                audit_response = audit_result.get("response")
                if audit_result.get("source_run") != verification_id or audit_result.get("task_id") != task_id \
                        or audit_result.get("package_digest") != snapshot["digest"] \
                        or audit_result.get("source_unchanged") is not True \
                        or audit_result.get("decision") != "VERIFIED" \
                        or _decision(True, audit_response) != "VERIFIED":
                    raise PublishError(f"task {task_id} audit result is not a valid VERIFIED response")
                mode = (audit_result.get("auditor") or {}).get("audit_mode")
                if require_distinct and mode != "CROSS_MODEL":
                    raise PublishError(f"task {task_id} requires cross-model audit; observed {mode}")
                evidence_refs.append({"run_id": audit_id,
                                      "manifest_sha256": sha256_file(aroot / "manifest.json")})
            mutation_ref_path = revision_dir / "mutation_reference.json"
            mutation_id = None
            mutation_info = {"required": required_mutation, "status": "NOT_CONFIGURED"}
            mutation_cfg = cfg.extensions.get("mutation", {})
            if isinstance(mutation_cfg, dict) and mutation_cfg.get("enabled", False):
                if not mutation_ref_path.is_file():
                    if required_mutation:
                        raise PublishError(f"task {task_id} has no required mutation evidence")
                else:
                    mutation_ref = json.loads(mutation_ref_path.read_text(encoding="utf-8"))
                    mutation_id = mutation_ref.get("mutation_run")
                    mroot = Path(cfg.runs_dir) / str(mutation_id or "")
                    if not mutation_id or not verify_manifest(mroot).ok:
                        raise PublishError(f"task {task_id} mutation evidence manifest is invalid")
                    msummary = json.loads((mroot / "summary.json").read_text(encoding="utf-8"))
                    msource = json.loads((mroot / "mutation/source.json").read_text(encoding="utf-8"))
                    if msource.get("source_run") != verification_id or msource.get("package_digest") != snapshot["digest"]:
                        raise PublishError(f"task {task_id} mutation evidence refers to different artifacts")
                    mutation_info = {"required": required_mutation, "status": msummary.get("status"),
                                     "score": msummary.get("score"), "counts": msummary.get("counts")}
                    if required_mutation and msummary.get("status") != "PASS":
                        raise PublishError(f"task {task_id} failed the configured mutation policy")
                    evidence_refs.append({"run_id": mutation_id,
                                          "manifest_sha256": sha256_file(mroot / "manifest.json")})
            target = staging / "tasks" / task_id
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(task_dir, target)
            if package_snapshot(target)["digest"] != snapshot["digest"]:
                raise PublishError(f"task {task_id} changed while copying to export")
            exported.append({"task_id": task_id, "classification": "automatically_generated",
                "package_digest": snapshot["digest"], "files": snapshot["files"],
                "verification_run": verification_id, "audit_run": audit_id,
                "mutation_run": mutation_id, "mutation": mutation_info, "evidence": evidence_refs})
        export_manifest = {"schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
            "source_generation_run": run_id, "baseline_commit": baseline.base_commit,
            "task_count": len(exported), "development_fixtures_included": 0, "tasks": exported}
        (staging / "export-manifest.json").write_text(json.dumps(export_manifest, indent=2) + "\n", encoding="utf-8")
        if destination.exists():
            destination.rmdir()
        staging.replace(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return destination, export_manifest
