"""Autonomous generation orchestrator: discovery -> screening -> spec -> tests -> solution -> package -> verify.

Model outputs are untrusted inputs. Acceptance is decided only by deterministic checks and the Phase 1 verifier.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
import tomllib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config
from ..evidence.manifest import sha256_file, verify_manifest
from ..evidence.recorder import RunRecorder
from ..execution import run_command
from ..intelligence.engine import load_intelligence
from ..intelligence.retrieval import Intelligence
from ..llm.client import CallRecord, LLMError
from ..llm.schemas import SchemaError
from ..packaging import TaskSpec, baseline_from_run, build_package, package_snapshot, validate_package
from ..verification.verifier import verify_task
from . import discovery, novelty, specification, test_generator
from .models import (BLOCKED, BROKEN_COLLECTION, ENVIRONMENT_FAILURE, FEATURE_EXISTS, MECHANICAL_PASS, MUTATION_FAIL,
                     MUTATION_PENDING,
                     MECHANICAL_RUNNING, ORACLE_FAILURE, PACKAGED, PATCH_FAILURE, PENDING_AUDIT, REGRESSION_FAILURE,
                     REJECTED, REPAIR_PENDING, SCREENED, SOLUTION_GENERATED, SPECIFIED, STRUCTURED_RESPONSE, TERMINAL,
                     TESTS_GENERATED, Candidate, apply_audit_result, mark_mechanical, route_mechanical_failure,
                     sha256_json, transition)
from .sandbox import Sandbox, SandboxError, baseline_image
from .solution_generator import EditError, Workspace, generate_edits, source_excerpts

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INCOMPLETE = 0, 1, 2, 3


@dataclass
class GenerationSettings:
    profile: str = "constrained"
    config_path: str = "configs/click-8.5.1.toml"
    max_complexity: str = "low"
    count: int = 1
    pool_size: int = 8
    per_area: int = 2
    max_candidates: int = 4
    repair_limit: int = 2
    context_chars: int = 9000
    max_changed_files: int = 3
    max_implementation_bytes: int = 24000
    output_token_budget: int = 4000
    model_request_budget: int = 40
    deadline_seconds: int = 7200
    cleanup_containers: bool = False


PROFILE_DEFAULTS = {
    "constrained": {"max_complexity": "low", "pool_size": 4, "per_area": 1, "max_candidates": 2, "repair_limit": 1,
                    "context_chars": 5000, "max_changed_files": 2, "max_implementation_bytes": 12000,
                    "output_token_budget": 2500, "model_request_budget": 24, "deadline_seconds": 3600},
    "standard": {"max_complexity": "medium", "pool_size": 8, "per_area": 2, "max_candidates": 4, "repair_limit": 2,
                 "context_chars": 9000, "max_changed_files": 3, "max_implementation_bytes": 24000,
                 "output_token_budget": 4000, "model_request_budget": 60, "deadline_seconds": 7200},
    "advanced": {"max_complexity": "high", "pool_size": 12, "per_area": 2, "max_candidates": 8, "repair_limit": 3,
                 "context_chars": 12000, "max_changed_files": 5, "max_implementation_bytes": 40000,
                 "output_token_budget": 8000, "model_request_budget": 100, "deadline_seconds": 14400},
}


def generation_settings(cfg: Config, profile: str | None = None) -> GenerationSettings:
    raw = cfg.extensions.get("generation", {})
    if not isinstance(raw, dict):
        raise ValueError("[generation] must be a TOML table")
    selected = profile or raw.get("profile", "constrained")
    if selected not in PROFILE_DEFAULTS:
        raise ValueError(f"unknown generation profile {selected!r}; choose {', '.join(PROFILE_DEFAULTS)}")
    values = {"profile": selected, **PROFILE_DEFAULTS[selected]}
    overrides = raw.get("profiles", {}).get(selected, {}) if isinstance(raw.get("profiles", {}), dict) else {}
    allowed = set(values) - {"profile"}
    if not isinstance(overrides, dict) or set(overrides) - allowed:
        raise ValueError(f"invalid generation profile overrides: {sorted(set(overrides) - allowed) if isinstance(overrides, dict) else overrides}")
    for key, value in overrides.items():
        if key == "max_complexity":
            if value not in ("low", "medium", "high"):
                raise ValueError(f"generation.profiles.{selected}.max_complexity must be low, medium, or high")
        elif not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"generation.profiles.{selected}.{key} must be a positive integer")
        values[key] = value
    for key in ("max_candidates", "repair_limit", "context_chars", "max_changed_files", "max_implementation_bytes",
                "output_token_budget", "model_request_budget", "deadline_seconds"):
        if key in raw and key in allowed:
            value = raw[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < (0 if key == "repair_limit" else 1):
                raise ValueError(f"generation.{key} has an invalid value")
            values[key] = value
    if "max_complexity" in raw:
        if raw["max_complexity"] not in ("low", "medium", "high"):
            raise ValueError("generation.max_complexity must be low, medium, or high")
        values["max_complexity"] = raw["max_complexity"]
    return GenerationSettings(**values)


class GenerationRun:
    def __init__(self, cfg: Config, rec: RunRecorder, client, settings: GenerationSettings):
        self.cfg, self.rec, self.raw_client, self.s = cfg, rec, client, settings
        self.calls = 0
        client.sink = self._record_call
        self.deadline = time.monotonic() + settings.deadline_seconds
        self.client = _DeadlineClient(client, self.deadline)
        artifact_dir, self.intel_key = load_intelligence(cfg)
        self.intel = Intelligence(artifact_dir, cfg.repository_path)
        self.intel_manifest_sha256 = sha256_file(artifact_dir / "manifest.json")
        self.baseline = baseline_from_run(cfg.baseline_run)
        self.inventory_paths = {f["path"] for f in json.loads(
            (artifact_dir / "file_inventory.json").read_text(encoding="utf-8"))["files"]}
        self.candidates: list[Candidate] = []
        self.sandbox: Sandbox | None = None

    # ------------------------------------------------------------- recording
    def _record_call(self, record: CallRecord) -> None:
        self.calls += 1
        self.rec.write_json(f"generation/llm-calls/{self.calls:04d}-{record.stage.replace(':', '-')}.json",
                            record.__dict__)

    def _event(self, event: dict) -> None:
        self.rec.event("candidate_transition", **event)
        print(f"  [{event['candidate']}] {event['from']} -> {event['to']}: {event['reason']}", flush=True)

    def _move(self, cand: Candidate, state: str, reason: str, **details) -> None:
        self._event(transition(cand, state, reason, **details))
        self._save_state()

    def _cdir(self, cand: Candidate) -> str:
        return f"generation/candidates/{cand.id}/rev-{cand.revision}"

    def _save_state(self) -> None:
        self.rec.write_json("generation/state.json", {
            "updated_at": datetime.now(timezone.utc).isoformat(), "settings": self.s.__dict__,
            "llm_requests": self.client.requests_made, "candidates": [c.to_json() for c in self.candidates]})

    def _timed(self, cand: Candidate, stage: str, t0: float) -> None:
        cand.notes.setdefault("durations_seconds", {})[f"rev{cand.revision}:{stage}"] = round(time.monotonic() - t0, 3)

    # ------------------------------------------------------------- run setup
    def record_setup(self, resumed_from: str | None) -> None:
        command = ["python", "-m", "anything_can_traceable", "generate", "--config", self.s.config_path,
                   "--profile", self.s.profile, "--count", str(self.s.count), "--pool-size", str(self.s.pool_size),
                   "--max-candidates", str(self.s.max_candidates), "--repair-limit", str(self.s.repair_limit),
                   "--deadline-seconds", str(self.s.deadline_seconds),
                   "--model-request-budget", str(self.s.model_request_budget)]
        if resumed_from:
            command += ["--resume", f"runs/{resumed_from}"]
        self.rec.write_json("run_config.json", {**self.cfg.to_json(), "command": "generate",
                                                "resumed_from": resumed_from,
                                                "reproduction_command": command})
        up = self.intel.upstream
        self.rec.write_json("generation/config.json", {
            "settings": self.s.__dict__, "llm": self.client.describe(), "baseline_commit": self.baseline.base_commit,
            "phase0_run": self.baseline.run_id, "upstream_sha": up.get("sha"), "upstream_access": up.get("access"),
            "intelligence_cache_key": self.intel_key.get("_key"), "intelligence_manifest_sha256":
                self.intel_manifest_sha256, "pass_to_pass_count": len(self.baseline.passed_test_ids)})
        try:
            image = baseline_image(self.cfg.baseline_run)
            self.sandbox = Sandbox(image, deadline=self.deadline)
            probe = self.sandbox.network_probe()
        except SandboxError as exc:
            probe = {"error": str(exc)}
        self.rec.write_json("generation/environment.json", {"sandbox_image": self.sandbox.image if self.sandbox
                                                            else None, "sandbox_network_probe": probe,
                                                            "harbor_network": "Harbor task.toml network_mode="
                                                            "'no-network' is configured; enforcement inside Harbor "
                                                            "trials is not independently probed here."})
        print(f"[sandbox] {probe}")

    def known_tasks(self) -> list[dict]:
        known = []
        root = Path(__file__).resolve().parents[3] / "fixtures" / "dev"
        for spec in sorted(root.glob("*/spec.toml")):
            data = tomllib.loads(spec.read_text(encoding="utf-8"))
            patch = (spec.parent / data["patch_file"]).read_text(encoding="utf-8")
            names = re.findall(r"^\+def (\w+)", patch, re.M)
            known.append({"title": data["title"], "proposed_behaviour": data["title"],
                          "public_api_changes": [{"name": n, "kind": "new_function"} for n in names]})
        registry = Path(self.cfg.intelligence_cache_dir).parent / "generation" / "registry.jsonl"
        if registry.exists():
            for line in registry.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    known.append(json.loads(line))
        return known

    def _register(self, cand: Candidate, status: str | None = None) -> None:
        registry = Path(self.cfg.intelligence_cache_dir).parent / "generation" / "registry.jsonl"
        registry.parent.mkdir(parents=True, exist_ok=True)
        entry = {k: cand.proposal[k] for k in ("title", "proposed_behaviour", "public_api_changes")}
        entry.update(task_id=cand.task_id, run=self.rec.run_id, verification_runs=cand.verification_runs,
                     candidate_id=cand.id, state=status or cand.state, development_fixture=False,
                     revision=cand.revision, spec_sha256=cand.spec_sha256)
        with open(registry, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------- discovery
    def discover_and_screen(self) -> None:
        if time.monotonic() >= self.deadline:
            raise LLMError("generation execution deadline reached before discovery", "budget")
        print(f"[discovery] pool size {self.s.pool_size}")
        known = self.known_tasks()

        def record(kind, area, data):
            self.rec.write_json(f"generation/discovery/{area}.json", data)
        proposals = discovery.discover(self.intel, self.client, self.s.pool_size, self.s.per_area,
                                       [k["title"] for k in known], self.s.context_chars, record)
        accepted_props: list[dict] = []
        for proposal in proposals:
            cand = Candidate(id=discovery.candidate_id(proposal), capability=proposal["capability"], proposal=proposal)
            if any(c.id == cand.id for c in self.candidates):
                continue
            self.candidates.append(cand)
            problems, refs = discovery.validate_candidate(proposal, self.intel, self.inventory_paths,
                                                          self.s.max_complexity)
            cand.notes["validated_source_references"] = refs
            screening = novelty.deterministic_checks(proposal, self.intel, accepted_props, known)
            self.rec.write_json(f"generation/candidates/{cand.id}/screening.json",
                                {"validation_problems": problems, "novelty_deterministic": screening})
            blocking = problems + screening["blocking"] + ([] if refs else ["no valid source references"])
            if blocking:
                self._move(cand, REJECTED, blocking[0], all_reasons=blocking)
                continue
            cand.notes["novelty_concerns"] = screening["concerns"]
            accepted_props.append(proposal)
            self._move(cand, SCREENED, "scope, source references and deterministic novelty checks passed")
        print(f"[discovery] {len(proposals)} proposals, "
              f"{sum(c.state == SCREENED for c in self.candidates)} screened")

    def ordered_queue(self) -> list[Candidate]:
        """Diversity policy: round-robin across capability areas, low complexity first, stable by id."""
        pending = [c for c in self.candidates if c.state == SCREENED]
        rank = {"low": 0, "medium": 1}
        by_area: dict[str, list[Candidate]] = {}
        for c in sorted(pending, key=lambda c: (rank.get(c.proposal["complexity"], 2), c.id)):
            by_area.setdefault(c.capability, []).append(c)
        queue = []
        while any(by_area.values()):
            for area in sorted(by_area):
                if by_area[area]:
                    queue.append(by_area[area].pop(0))
        return queue

    # ------------------------------------------------------------- one candidate
    def process(self, cand: Candidate) -> None:
        t0 = time.monotonic()
        review = novelty.model_review(cand.proposal, self.intel, self.client)
        self.rec.write_json(f"generation/candidates/{cand.id}/novelty-model-review.json", review)
        self._timed(cand, "novelty_review", t0)
        if review["verdict"] == "already_exists":
            return self._move(cand, REJECTED, f"{FEATURE_EXISTS}: model semantic review says it already exists",
                              reasoning=review["reasoning"])
        if review["verdict"] == "uncertain":
            cand.notes.setdefault("novelty_concerns", []).append("model review uncertain: " + review["reasoning"][:300])

        t0 = time.monotonic()
        query = cand.proposal["title"] + " " + cand.proposal["proposed_behaviour"]
        spec_bundle = self.intel.context(query=query, max_chars=self.s.context_chars)
        spec, _ = specification.generate_spec({k: v for k, v in cand.proposal.items() if not k.startswith("_")},
                                              spec_bundle, self.client)
        frozen, digest = specification.freeze(spec)
        cand.spec_sha256 = digest
        cdir = self._cdir(cand)
        self.rec.write_json(f"{cdir}/spec.json", frozen)
        self.rec.write_text(f"{cdir}/spec.sha256", digest + "\n")
        instruction = specification.render_instruction(frozen)
        self.rec.write_text(f"{cdir}/instruction.md", instruction)
        self._timed(cand, "specification", t0)
        self._move(cand, SPECIFIED, "specification generated and frozen", spec_sha256=digest)

        tests = self._tests(cand, frozen)
        if tests is None:
            return
        filename, source, ids, mapping = tests
        self._solution_and_verify(cand, frozen, instruction, filename, source, ids, mapping)

    def _tests(self, cand: Candidate, spec: dict):
        cdir = self._cdir(cand)
        bundle = self.intel.context(query=spec["title"] + " " + spec["required_behaviour"],
                                    max_chars=self.s.context_chars)
        diagnostics = None
        for attempt in range(1, self.s.repair_limit + 2):
            t0 = time.monotonic()
            cand.test_attempts += 1
            adir = f"{cdir}/tests/attempt-{attempt}"
            self.rec.write_json(f"{adir}/context_inputs.json", {
                "spec_sha256": cand.spec_sha256, "solution_visible": False,
                "bundle_items": {"symbols": [s["id"] for s in bundle["symbols"]],
                                 "tests": [t["node_id"] for t in bundle["tests"]],
                                 "documentation": [d["id"] for d in bundle["documentation"]]},
                "diagnostics_disclosed": diagnostics})
            try:
                reply, _ = test_generator.generate_tests(spec, bundle, self.client, self.intel.resolve_symbol,
                                                         diagnostics)
            except (LLMError, SchemaError) as exc:
                if isinstance(exc, LLMError) and exc.category == "budget":
                    raise
                diagnostics = str(exc)[-1500:]
                cand.repairs.append({"stage": "tests", "attempt": attempt, "category": STRUCTURED_RESPONSE,
                                     "diagnostics": diagnostics})
                continue
            self.rec.write_text(f"{adir}/{reply['filename']}", reply["source"])
            self.rec.write_json(f"{adir}/criteria_mapping.json", reply["criteria_mapping"])
            with tempfile.TemporaryDirectory(prefix="act-tests-") as tmp:
                tdir = Path(tmp) / "tests"
                tdir.mkdir()
                (tdir / reply["filename"]).write_text(reply["source"], encoding="utf-8", newline="\n")
                tdir.chmod(0o755)
                (tdir / reply["filename"]).chmod(0o644)
                ids, collect_out = self.sandbox.collect(tdir)
                run = self.sandbox.run_feature(tdir, Path(tmp) / "out")
            problems = []
            if not ids:
                problems.append(f"{BROKEN_COLLECTION}: no tests collected on the baseline:\n{collect_out[-1500:]}")
            else:
                problems += test_generator.baseline_failure_problems(ids, run.outcomes, run.messages)
            self.rec.write_json(f"{adir}/baseline_check.json", {
                "collected": ids, "outcomes": run.outcomes, "messages": run.messages, "exit_code": run.exit_code,
                "problems": problems, "executed_in": "docker sandbox (--network none), baseline image"})
            self._timed(cand, f"tests_attempt{attempt}", t0)
            if not problems:
                cand.tests_sha256 = sha256_json({"filename": reply["filename"], "source": reply["source"]})
                self._move(cand, TESTS_GENERATED, "feature tests collect and fail cleanly on the baseline",
                           tests_sha256=cand.tests_sha256, fail_to_pass=ids)
                return reply["filename"], reply["source"], ids, reply["criteria_mapping"]
            diagnostics = "\n".join(problems)[:3000]
            cand.repairs.append({"stage": "tests", "attempt": attempt, "category": BROKEN_COLLECTION
                                 if not ids else FEATURE_EXISTS if "PASSES" in diagnostics else BROKEN_COLLECTION,
                                 "diagnostics": diagnostics})
        category = FEATURE_EXISTS if diagnostics and "PASSES on the baseline" in diagnostics else BROKEN_COLLECTION
        self._move(cand, REJECTED, f"{category}: no valid feature tests after {self.s.repair_limit + 1} attempts")
        return None

    def _solution_and_verify(self, cand, spec, instruction, filename, source, ids, mapping) -> None:
        refs = cand.notes.get("validated_source_references", [])
        is_ollama = getattr(getattr(self.client, "settings", None), "provider", "") == "ollama"
        files = source_excerpts(self.intel, spec, refs, cand.proposal["target_files"],
                                cap=8000 if is_ollama else 30000)
        bundle = self.intel.context(query=spec["title"] + " " + spec["required_behaviour"],
                                    max_chars=2400 if is_ollama else self.s.context_chars // 2)
        diagnostics, disclosed = None, []
        while cand.solution_attempts < self.s.repair_limit + 1:
            cand.solution_attempts += 1
            attempt = cand.solution_attempts
            adir = f"{self._cdir(cand)}/solution/attempt-{attempt}"
            t0 = time.monotonic()
            self.rec.write_json(f"{adir}/context_inputs.json", {
                "spec_sha256": cand.spec_sha256, "tests_visible": False, "files_excerpted": sorted(files),
                "bundle_items": {"symbols": [s["id"] for s in bundle["symbols"]]},
                "test_information_disclosed": disclosed})
            outcome = self._solution_attempt(cand, spec, files, bundle, filename, source, ids, adir, diagnostics)
            self._timed(cand, f"solution_attempt{attempt}", t0)
            if outcome["ok"]:
                break
            diagnostics, disclosed = outcome["diagnostics"], outcome["disclosed"]
            cand.repairs.append({"stage": "solution", "attempt": attempt, "category": outcome["category"],
                                 "disclosed_test_information": disclosed})
            if cand.state == TESTS_GENERATED:
                self._move(cand, REPAIR_PENDING, outcome["category"])
            else:
                self.rec.event("repair_attempt_failed", candidate=cand.id, attempt=attempt,
                               category=outcome["category"])
        else:
            return self._move(cand, REJECTED, f"{ORACLE_FAILURE}: no passing implementation after "
                                              f"{cand.solution_attempts} attempts")
        self._package_and_verify(cand, instruction, filename, source, ids, mapping, outcome["patch"])

    def _solution_attempt(self, cand, spec, files, bundle, filename, source, ids, adir, diagnostics) -> dict:
        try:
            reply, _, edits_sha = generate_edits(spec, files, bundle, self.client, diagnostics)
        except LLMError as exc:
            if exc.category == "budget":
                raise
            return {"ok": False, "category": STRUCTURED_RESPONSE, "diagnostics": str(exc)[-1500:], "disclosed": []}
        self.rec.write_json(f"{adir}/edits.json", reply)
        ws_root = Path(tempfile.mkdtemp(prefix="act-ws-"))
        ws = None
        try:
            ws = Workspace.create(self.cfg.repository_path, self.baseline.base_commit, ws_root / "repo")
            try:
                ws.apply(reply["edits"], max_changed_files=self.s.max_changed_files,
                         max_implementation_bytes=self.s.max_implementation_bytes)
                patch, changed = ws.diff(max_changed_files=self.s.max_changed_files,
                                         max_implementation_bytes=self.s.max_implementation_bytes)
            except EditError as exc:
                self.rec.write_json(f"{adir}/result.json", {"ok": False, "category": PATCH_FAILURE, "error": str(exc)})
                return {"ok": False, "category": PATCH_FAILURE, "disclosed": [],
                        "diagnostics": f"Your edits could not be applied: {exc}. Copy `search` text exactly."}
            patch_sha = sha256_json(patch)
            self.rec.write_text(f"{adir}/feature.patch", patch)
            tdir = ws_root / "tests"
            tdir.mkdir()
            (tdir / filename).write_text(source, encoding="utf-8", newline="\n")
            src = ws.path / "src" / "click"
            feature = self.sandbox.run_feature(tdir, ws_root / "out-feature", src)
            regression = self.sandbox.run_regression(ws_root / "out-regression", src)
        finally:
            if ws is not None:
                ws.close()
            shutil.rmtree(ws_root, ignore_errors=True)
        failing = {i: feature.outcomes.get(i, "not_run") for i in ids if feature.outcomes.get(i) != "passed"}
        p2p = set(self.baseline.passed_test_ids)
        broken = {i: regression.outcomes.get(i, "not_run") for i in sorted(p2p)
                  if regression.outcomes.get(i) != "passed"}
        result = {"ok": not failing and not broken, "changed_files": changed, "patch_sha256": patch_sha,
                  "edits_sha256": edits_sha, "feature_outcomes": feature.outcomes,
                  "regression_not_passing": dict(list(broken.items())[:50]),
                  "regression_not_passing_count": len(broken), "executed_in": "docker sandbox (--network none)"}
        self.rec.write_json(f"{adir}/result.json", result)
        if result["ok"]:
            cand.patch_sha256 = patch_sha
            self._move(cand, SOLUTION_GENERATED, "patch applies; feature and regression tests pass in sandbox",
                       patch_sha256=patch_sha, changed_files=changed)
            return {"ok": True, "patch": patch}
        disclosed = [f"feature failure: {i} ({o}): {feature.messages.get(i, '')[:200]}" for i, o in failing.items()]
        disclosed += [f"regression failure: {i} ({o}): {regression.messages.get(i, '')[:200]}"
                      for i, o in list(broken.items())[:10]]
        category = REGRESSION_FAILURE if broken and not failing else ORACLE_FAILURE
        if len(broken) > 200:
            disclosed = disclosed[:5] + [f"{len(broken)} regression tests failed: the change likely breaks import "
                                         "or core behaviour"]
        return {"ok": False, "category": category, "disclosed": disclosed,
                "diagnostics": "Failing checks after applying your edits:\n" + "\n".join(disclosed)}

    def _package_and_verify(self, cand, instruction, filename, source, ids, mapping, patch) -> None:
        cand.task_id = cand.id if cand.revision == 1 else f"{cand.id}-r{cand.revision}"
        spec = TaskSpec(task_id=cand.task_id, title=cand.proposal["title"], requirement=instruction,
                        reference_patch=patch, feature_test_files={filename: source}, fail_to_pass=tuple(ids),
                        pass_to_pass=self.baseline.passed_test_ids)
        task_dir = build_package(spec, self.baseline, self.rec.root / "tasks")
        report = validate_package(task_dir, set(self.baseline.collected_test_ids), set(self.baseline.passed_test_ids))
        cdir = self._cdir(cand)
        self.rec.write_json(f"{cdir}/criteria_to_tests.json", {
            "mapping": mapping, "node_ids": ids, "note": "mapping from the test generator; node IDs collected "
                                                        "in the sandbox"})
        self.rec.write_json(f"{cdir}/package_validation.json", report.to_json())
        if not report.ok():
            return self._move(cand, REJECTED, f"package validation failed: {report.issues}")
        cand.package_digest = package_snapshot(task_dir)["digest"]
        self._move(cand, PACKAGED, "Harbor package built and validated", package_digest=cand.package_digest,
                   task_dir=str(task_dir.relative_to(self.rec.root)))
        self._move(cand, MECHANICAL_RUNNING, "invoking Phase 1 mechanical verifier")
        vrec = RunRecorder(self.cfg.runs_dir)
        t0 = time.monotonic()
        code = verify_task(task_dir, self.cfg, vrec, Path.cwd())
        self._timed(cand, "mechanical_verification", t0)
        cand.verification_runs.append(vrec.run_id)
        verdict_path = vrec.root / "verification" / cand.task_id / "verdict.json"
        verdict = json.loads(verdict_path.read_text(encoding="utf-8")) if verdict_path.exists() else {}
        self.rec.write_json(f"{cdir}/verification_reference.json", {
            "verification_run": vrec.run_id, "exit_code": code, "verdict": verdict,
            "manifest_ok": verify_manifest(vrec.root).ok})
        self._event(mark_mechanical(cand, verdict))
        if cand.state == MECHANICAL_PASS:
            self._register(cand)
            from ..verification.mutation import execute_mutation_run, mutation_settings
            mutation_cfg = mutation_settings(self.cfg)
            mutation_enabled = mutation_cfg["enabled"]
            mutation_result = None
            if mutation_enabled:
                self._move(cand, MUTATION_PENDING, "mechanical pass; configured mutation checks start")
                try:
                    required = mutation_cfg["required_for_publication"]
                    mutation_code, mutation_dir, mutation_result = execute_mutation_run(
                        self.cfg, vrec.root, attempts=mutation_cfg["attempts"], required=required,
                        min_score=mutation_cfg["min_score"], deadline=self.deadline)
                    if not verify_manifest(mutation_dir).ok or not mutation_result.get("source_unchanged"):
                        raise RuntimeError("mutation evidence failed integrity or source-preservation checks")
                    cand.notes["mutation_run"] = mutation_dir.name
                    cand.notes["mutation_status"] = mutation_result.get("status")
                    self.rec.write_json(f"{cdir}/mutation_reference.json", {
                        "mutation_run": mutation_dir.name, "summary": mutation_result,
                        "manifest_ok": verify_manifest(mutation_dir).ok})
                    if required and mutation_result.get("status") != "PASS":
                        self._move(cand, MUTATION_FAIL, "mandatory mutation quality policy did not pass",
                                   mutation_run=mutation_dir.name)
                        return
                    if mutation_code != 0 and mutation_result.get("status") != "FAIL":
                        raise RuntimeError("mutation runner failed before it could record a classified result")
                except (OSError, ValueError, RuntimeError) as exc:
                    self._move(cand, BLOCKED, f"mutation environment/evidence failure: {exc}")
                    return
            self._move(cand, PENDING_AUDIT, "mechanical pass; semantic audit is next")
            if not mutation_enabled:
                cand.notes["mutation_status"] = "NOT_CONFIGURED"
            audit_cfg = self.cfg.extensions.get("auditor", {})
            if isinstance(audit_cfg, dict) and audit_cfg.get("enabled", False):
                self._run_audit(cand, vrec.root)
            return
        state, category = route_mechanical_failure(verdict)
        self._move(cand, state, f"{category}: failed/unresolved gates "
                                f"{sorted(set(verdict.get('failed_gates', [])) | set(verdict.get('unresolved_gates', [])))}"
                                " (sandbox pre-checks had passed; not auto-repaired after packaging)")

    def _run_audit(self, cand: Candidate, verification_run: Path) -> dict | None:
        from ..audit import execute_audit
        cdir = self._cdir(cand)
        try:
            audit_code, audit_dir, audit_result = execute_audit(self.cfg, verification_run)
            audit_sealed = verify_manifest(audit_dir).ok
            self.rec.write_json(f"{cdir}/audit_reference.json", {
                "audit_run": audit_dir.name, "decision": audit_result.get("decision"),
                "manifest_ok": audit_sealed, "audit_exit_code": audit_code,
                "source_unchanged": audit_result.get("source_unchanged")})
            cand.notes["audit_run"] = audit_dir.name
            cand.notes["audit_decision"] = audit_result.get("decision")
            if audit_code == 0 and audit_sealed and audit_result.get("source_unchanged") and \
                    audit_result.get("decision") in ("VERIFIED", "REJECTED_SEMANTIC", "REJECTED_MECHANICAL"):
                event = apply_audit_result(cand, {**audit_result, "audit_run": audit_dir.name})
                if event:
                    self._event(event)
            self._register(cand, status=cand.state)
            return audit_result
        except (OSError, ValueError, RuntimeError) as exc:
            cand.notes["audit_error"] = str(exc)
            self.rec.event("automatic_audit_pending", task_id=cand.task_id, error=str(exc))
            return None

    def _materialize_previous_candidates(self) -> None:
        """Copy only package/evidence references from sealed earlier runs into this new run."""
        for cand in self.candidates:
            if not cand.task_id or not cand.verification_runs:
                continue
            verification_id = cand.verification_runs[-1]
            vroot = Path(self.cfg.runs_dir) / verification_id
            if not verify_manifest(vroot).ok:
                self.rec.event("resume_source_integrity_error", candidate=cand.id,
                               verification_run=verification_id)
                continue
            task_source = vroot / "tasks" / cand.task_id
            if task_source.is_dir():
                target = self.rec.root / "tasks" / cand.task_id
                if not target.exists():
                    shutil.copytree(task_source, target)
                if package_snapshot(target)["digest"] != cand.package_digest:
                    raise RuntimeError(f"resumed task {cand.task_id} package digest changed")
            verdict_file = next(iter((vroot / "verification").glob("*/verdict.json")), None)
            verdict = json.loads(verdict_file.read_text(encoding="utf-8")) if verdict_file else {}
            cdir = self._cdir(cand)
            self.rec.write_json(f"{cdir}/verification_reference.json", {
                "verification_run": verification_id, "verdict": verdict,
                "manifest_ok": True, "resumed_reference": True})
            mutation_id = cand.notes.get("mutation_run")
            if mutation_id:
                mroot = Path(self.cfg.runs_dir) / mutation_id
                if verify_manifest(mroot).ok:
                    self.rec.write_json(f"{cdir}/mutation_reference.json", {
                        "mutation_run": mutation_id, "manifest_ok": True, "resumed_reference": True})
            audit_id = cand.notes.get("audit_run")
            if audit_id:
                aroot = Path(self.cfg.runs_dir) / audit_id
                result = json.loads((aroot / "audit/result.json").read_text(encoding="utf-8")) \
                    if verify_manifest(aroot).ok else {}
                self.rec.write_json(f"{cdir}/audit_reference.json", {"audit_run": audit_id,
                    "decision": result.get("decision"), "manifest_ok": bool(result),
                    "resumed_reference": True})

    # ------------------------------------------------------------- main loop
    def run(self) -> int:
        verified = lambda: [c for c in self.candidates if c.state == "VERIFIED"]  # noqa: E731
        if not hasattr(self, "deadline"):
            self.deadline = time.monotonic() + self.s.deadline_seconds
        try:
            self._materialize_previous_candidates()
            auditor_cfg = getattr(self.cfg, "extensions", {}).get("auditor", {})
            if isinstance(auditor_cfg, dict) and auditor_cfg.get("enabled", False):
                for cand in self.candidates:
                    if cand.state == PENDING_AUDIT and cand.verification_runs:
                        self._run_audit(cand, Path(self.cfg.runs_dir) / cand.verification_runs[-1])
            attempted = 0
            while len(verified()) < self.s.count and attempted < self.s.max_candidates:
                if time.monotonic() >= self.deadline:
                    self.rec.event("execution_deadline_reached", deadline_seconds=self.s.deadline_seconds)
                    break
                queue = self.ordered_queue()
                if not queue:
                    before = len(self.candidates)
                    self.discover_and_screen()
                    queue = self.ordered_queue()
                    if not queue and len(self.candidates) == before:
                        break
                    if not queue:
                        continue
                for cand in queue:
                    if len(verified()) >= self.s.count or attempted >= self.s.max_candidates:
                        break
                    if time.monotonic() >= self.deadline:
                        self.rec.event("execution_deadline_reached", deadline_seconds=self.s.deadline_seconds)
                        break
                    attempted += 1
                    cand.notes["attempted"] = True
                    self.rec.event("candidate_processing_started", candidate=cand.id, revision=cand.revision)
                    self._save_state()
                    print(f"[candidate {attempted}/{self.s.max_candidates}] {cand.id}: {cand.proposal['title']}")
                    try:
                        self.process(cand)
                    except LLMError as exc:
                        if exc.category == "budget":
                            raise
                        self._move(cand, REJECTED, f"{STRUCTURED_RESPONSE}: {exc}")
                    except SandboxError as exc:
                        self._move(cand, BLOCKED, f"{ENVIRONMENT_FAILURE}: {exc}")
        except LLMError as exc:
            self.rec.event("budget_exhausted", error=str(exc))
            print(f"[budget] {exc}")
        finally:
            self._save_state()
        return self.finish()

    def finish(self) -> int:
        mechanically_passing = [c for c in self.candidates if any(e.get("to") == MECHANICAL_PASS for e in c.history)]
        verified = [c for c in self.candidates if c.state == "VERIFIED"]
        pending = [c for c in self.candidates if c.state == PENDING_AUDIT]
        accepted = verified
        complete = len(verified) >= self.s.count
        usage = {"requests": self.client.requests_made}
        totals: dict[str, int] = {}
        for path in sorted((self.rec.root / "generation" / "llm-calls").glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance((data.get("usage") or {}).get(key), int):
                    totals[key] = totals.get(key, 0) + data["usage"][key]
            totals["latency_ms"] = totals.get("latency_ms", 0) + int(data["latency_seconds"] * 1000)
        usage.update(totals)
        summary = {
            "run_id": self.rec.run_id, "command": "generate", "requested": self.s.count, "achieved": len(accepted),
            "counts": {"attempted_candidates": sum(bool(c.notes.get("attempted")) for c in self.candidates),
                       "mechanically_passing_tasks": len(mechanically_passing), "verified_tasks": len(verified),
                       "pending_audits": len(pending),
                       "rejected_candidates": sum(c.state in (REJECTED, MUTATION_FAIL) for c in self.candidates),
                       "blocked_candidates": sum(c.state == BLOCKED for c in self.candidates)},
            "status": "complete" if complete else "incomplete", "baseline_commit": self.baseline.base_commit,
            "upstream_sha": self.intel.upstream.get("sha"), "model": self.client.describe()["model"],
            "llm_usage": usage,
            "candidates": {c.id: {"state": c.state, "capability": c.capability, "title": c.proposal["title"],
                                  "task_id": c.task_id, "verification_runs": c.verification_runs,
                                  "rejection": c.rejection, "repairs": len(c.repairs)} for c in self.candidates},
            "accepted_tasks": [{"task_id": c.task_id, "status": c.state,
                                "verification_runs": c.verification_runs,
                                "audit_run": c.notes.get("audit_run"),
                                "mutation_status": c.notes.get("mutation_status")} for c in accepted],
            "pending_tasks": [{"task_id": c.task_id, "state": c.state, "audit_run": c.notes.get("audit_run")}
                              for c in pending],
            "note": "requested/achieved count refers only to automatically generated VERIFIED tasks; fixtures excluded."}
        self.rec.write_json("summary.json", summary)
        self.rec.finalize()
        ok = verify_manifest(self.rec.root).ok
        print(f"[generate] {summary['status']}: {len(verified)}/{self.s.count} fully verified task(s); "
              f"evidence manifest {'verified' if ok else 'FAILED'}: {self.rec.root}")
        if self.s.cleanup_containers:
            self.cleanup()
        return EXIT_OK if complete and ok else EXIT_INCOMPLETE if ok else EXIT_FAILED

    def cleanup(self) -> None:
        """Remove only Harbor containers whose names contain this run's task ids (never a global prune)."""
        for cand in self.candidates:
            if not cand.task_id:
                continue
            rec = run_command(["docker", "ps", "-a", "--filter", f"name={cand.task_id}", "--format", "{{.ID}}"],
                              timeout=60)
            ids = rec.stdout.split()
            if ids:
                run_command(["docker", "rm", "-f", *ids], timeout=300)
                print(f"[cleanup] removed {len(ids)} container(s) for {cand.task_id}")


class _DeadlineClient:
    """Clamp each provider call and retry count to the remaining overall run budget."""
    def __init__(self, client, deadline: float):
        self._client, self.deadline = client, deadline

    def __getattr__(self, name):
        return getattr(self._client, name)

    def complete_json(self, *args, **kwargs):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LLMError("generation execution deadline reached", "budget")
        original = self._client.settings
        per_call = max(1, min(original.timeout_seconds, int(remaining)))
        attempts = max(1, int(remaining // (per_call + 2)))
        self._client.settings = replace(original, timeout_seconds=per_call,
                                         max_retries=min(original.max_retries, attempts - 1))
        try:
            return self._client.complete_json(*args, **kwargs)
        finally:
            self._client.settings = original


def load_previous(run_dir: Path, *, revisit_rejected: bool = False) -> tuple[list[Candidate], GenerationSettings]:
    state = json.loads((Path(run_dir) / "generation" / "state.json").read_text(encoding="utf-8"))
    settings = GenerationSettings(**state["settings"])
    candidates = []
    for data in state["candidates"]:
        cand = Candidate.from_json(data)
        was_rejected = cand.state in (REJECTED, "REJECTED_SEMANTIC", "REJECTED_MECHANICAL", MUTATION_FAIL)
        should_restart = cand.state not in TERMINAL and cand.state != SCREENED
        should_restart = should_restart or (revisit_rejected and was_rejected)
        if should_restart:
            prior_state = cand.state
            # Interrupted/rejected candidates restart from screened as a new revision; old artifacts stay.
            cand.history.append({"ts": datetime.now(timezone.utc).isoformat(), "candidate": cand.id,
                                 "from": prior_state, "to": SCREENED, "reason": f"resumed from {Path(run_dir).name}" +
                                 (" (explicit rejected revisit)" if was_rejected else ""),
                                 "revision": cand.revision + 1})
            cand.state, cand.revision = SCREENED, cand.revision + 1
            cand.spec_sha256 = cand.tests_sha256 = cand.patch_sha256 = cand.task_id = cand.package_digest = None
            cand.test_attempts = cand.solution_attempts = 0
        candidates.append(cand)
    return candidates, settings
