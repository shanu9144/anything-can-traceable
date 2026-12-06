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
from dataclasses import dataclass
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
from .models import (BLOCKED, BROKEN_COLLECTION, ENVIRONMENT_FAILURE, FEATURE_EXISTS, MECHANICAL_PASS,
                     MECHANICAL_RUNNING, ORACLE_FAILURE, PACKAGED, PATCH_FAILURE, PENDING_AUDIT, REGRESSION_FAILURE,
                     REJECTED, REPAIR_PENDING, SCREENED, SOLUTION_GENERATED, SPECIFIED, STRUCTURED_RESPONSE, TERMINAL,
                     TESTS_GENERATED, Candidate, mark_mechanical, route_mechanical_failure, sha256_json, transition)
from .sandbox import Sandbox, SandboxError, baseline_image
from .solution_generator import EditError, Workspace, generate_edits, source_excerpts

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INCOMPLETE = 0, 1, 2, 3


@dataclass
class GenerationSettings:
    count: int = 1
    pool_size: int = 8
    per_area: int = 2
    max_candidates: int = 4
    repair_limit: int = 2
    context_chars: int = 9000
    cleanup_containers: bool = False


class GenerationRun:
    def __init__(self, cfg: Config, rec: RunRecorder, client, settings: GenerationSettings):
        self.cfg, self.rec, self.client, self.s = cfg, rec, client, settings
        self.calls = 0
        client.sink = self._record_call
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
        self.rec.write_json("run_config.json", {**self.cfg.to_json(), "command": "generate",
                                                "resumed_from": resumed_from})
        up = self.intel.upstream
        self.rec.write_json("generation/config.json", {
            "settings": self.s.__dict__, "llm": self.client.describe(), "baseline_commit": self.baseline.base_commit,
            "phase0_run": self.baseline.run_id, "upstream_sha": up.get("sha"), "upstream_access": up.get("access"),
            "intelligence_cache_key": self.intel_key.get("_key"), "intelligence_manifest_sha256":
                self.intel_manifest_sha256, "pass_to_pass_count": len(self.baseline.passed_test_ids)})
        try:
            image = baseline_image(self.cfg.baseline_run)
            self.sandbox = Sandbox(image)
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

    def _register(self, cand: Candidate) -> None:
        registry = Path(self.cfg.intelligence_cache_dir).parent / "generation" / "registry.jsonl"
        registry.parent.mkdir(parents=True, exist_ok=True)
        entry = {k: cand.proposal[k] for k in ("title", "proposed_behaviour", "public_api_changes")}
        entry.update(task_id=cand.task_id, run=self.rec.run_id, verification_runs=cand.verification_runs)
        with open(registry, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------- discovery
    def discover_and_screen(self) -> None:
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
            problems, refs = discovery.validate_candidate(proposal, self.intel, self.inventory_paths)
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
                ws.apply(reply["edits"])
                patch, changed = ws.diff()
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
            self._move(cand, PENDING_AUDIT, "mechanical pass; independent AI audit not yet performed")
            self._register(cand)
            return
        state, category = route_mechanical_failure(verdict)
        self._move(cand, state, f"{category}: failed/unresolved gates "
                                f"{sorted(set(verdict.get('failed_gates', [])) | set(verdict.get('unresolved_gates', [])))}"
                                " (sandbox pre-checks had passed; not auto-repaired after packaging)")

    # ------------------------------------------------------------- main loop
    def run(self) -> int:
        passed = lambda: [c for c in self.candidates if c.state == PENDING_AUDIT]  # noqa: E731
        try:
            if not any(c.state == SCREENED for c in self.candidates) and len(passed()) < self.s.count:
                self.discover_and_screen()
            # This is a per-invocation limit. Historical attempts from a resumed run do not consume it.
            attempted = 0
            for cand in self.ordered_queue():
                if len(passed()) >= self.s.count or attempted >= self.s.max_candidates:
                    break
                attempted += 1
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
        accepted = [c for c in self.candidates if c.state == PENDING_AUDIT]
        complete = len(accepted) >= self.s.count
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
            "status": "complete" if complete else "incomplete", "baseline_commit": self.baseline.base_commit,
            "upstream_sha": self.intel.upstream.get("sha"), "model": self.client.describe()["model"],
            "llm_usage": usage,
            "candidates": {c.id: {"state": c.state, "capability": c.capability, "title": c.proposal["title"],
                                  "task_id": c.task_id, "verification_runs": c.verification_runs,
                                  "rejection": c.rejection, "repairs": len(c.repairs)} for c in self.candidates},
            "accepted_tasks": [{"task_id": c.task_id, "status": "MECHANICAL_PASS / PENDING_AUDIT",
                                "verification_runs": c.verification_runs} for c in accepted],
            "note": "PENDING_AUDIT means mechanically verified only; no independent AI audit has been performed."}
        self.rec.write_json("summary.json", summary)
        self.rec.finalize()
        ok = verify_manifest(self.rec.root).ok
        print(f"[generate] {summary['status']}: {len(accepted)}/{self.s.count} mechanically passing task(s); "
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


def load_previous(run_dir: Path, *, revisit_rejected: bool = False) -> tuple[list[Candidate], GenerationSettings]:
    state = json.loads((Path(run_dir) / "generation" / "state.json").read_text(encoding="utf-8"))
    settings = GenerationSettings(**state["settings"])
    candidates = []
    for data in state["candidates"]:
        cand = Candidate.from_json(data)
        was_rejected = cand.state == REJECTED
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
