"""Deterministic AST mutation generation and isolated execution for verified task packages."""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import re
import shutil
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..evidence.manifest import sha256_file, verify_manifest
from ..evidence.recorder import RunRecorder
from ..packaging import baseline_from_run, package_snapshot
from ..packaging.integrity import PROTECTED_PATCH_PATHS
from ..execution import run_command
from .gates import MECHANICAL_PASS

MUTATION_OUTCOMES = {"KILLED", "SURVIVED", "INVALID", "TIMEOUT", "ENVIRONMENT_ERROR",
                     "EQUIVALENT_CONFIRMED", "UNRESOLVED"}


def mutation_score(results: list[dict]) -> dict:
    counts = {name: sum(row.get("outcome") == name for row in results) for name in sorted(MUTATION_OUTCOMES)}
    denominator = counts["KILLED"] + counts["SURVIVED"]
    return {"counts": counts, "score": counts["KILLED"] / denominator if denominator else None,
            "denominator": denominator,
            "denominator_definition": "KILLED + SURVIVED valid mutants; equivalence remains unassessed"}


def classify_mutation(feature_status: str, feature_outcomes: dict[str, str],
                      expected_test_ids: list[str], regression_status: str) -> str:
    """Only assertion failures in a complete feature run count as a kill."""
    if feature_status == "timeout" or regression_status == "timeout":
        return "TIMEOUT"
    if feature_status not in ("succeeded", "failed") or regression_status not in ("succeeded", "failed"):
        return "ENVIRONMENT_ERROR"
    if set(feature_outcomes) != set(expected_test_ids) or any(
            outcome not in ("passed", "failed") for outcome in feature_outcomes.values()):
        return "UNRESOLVED"
    return "KILLED" if any(outcome == "failed" for outcome in feature_outcomes.values()) else "SURVIVED"


def mutation_settings(cfg) -> dict:
    raw = cfg.extensions.get("mutation", {})
    if not isinstance(raw, dict):
        raise ValueError("[mutation] must be a TOML table")
    allowed = {"enabled", "required_for_publication", "attempts", "min_score", "timeout_seconds"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown mutation settings: {sorted(unknown)}")
    for key in ("enabled", "required_for_publication"):
        if key in raw and not isinstance(raw[key], bool):
            raise ValueError(f"mutation.{key} must be a boolean")
    attempts = raw.get("attempts", 8)
    timeout = raw.get("timeout_seconds", 900)
    score = raw.get("min_score", 0.0)
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not 1 <= attempts <= 100:
        raise ValueError("mutation.attempts must be 1..100")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 30 <= timeout <= 24 * 3600:
        raise ValueError("mutation.timeout_seconds must be 30..86400")
    if not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 1:
        raise ValueError("mutation.min_score must be between 0 and 1")
    if raw.get("required_for_publication", False) and not raw.get("enabled", False):
        raise ValueError("mutation.required_for_publication requires mutation.enabled = true")
    return {"enabled": bool(raw.get("enabled", False)),
            "required_for_publication": bool(raw.get("required_for_publication", False)),
            "attempts": attempts, "timeout_seconds": timeout, "min_score": float(score)}


@dataclass(frozen=True)
class Mutation:
    mutation_id: str
    operator: str
    source_file: str
    line: int
    original: str
    mutated: str


def _patch_changed_lines(patch: str) -> dict[str, set[int]]:
    current = None
    new_lineno = 0
    in_hunk = False
    lines: dict[str, set[int]] = {}
    for row in patch.splitlines():
        match = re.match(r"^\+\+\+ b/(.+)$", row)
        if match:
            current = match.group(1)
            if not current.startswith("src/click/") or not current.endswith(".py") or PROTECTED_PATCH_PATHS.search(current):
                current = None
            elif current not in lines:
                lines[current] = set()
            in_hunk = False
            continue
        hunk = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", row)
        if current and hunk:
            new_lineno, in_hunk = int(hunk.group(1)), True
            continue
        if not current or not in_hunk or row.startswith("\\"):
            continue
        if row.startswith("+") and not row.startswith("+++"):
            lines[current].add(new_lineno)
            new_lineno += 1
        elif row.startswith(" "):
            new_lineno += 1
        elif row.startswith("-") and not row.startswith("---"):
            continue
        else:
            in_hunk = False
    return lines


def _source_segment(source: str, node: ast.AST) -> str:
    return ast.get_source_segment(source, node) or ast.dump(node, include_attributes=False)


def _candidate_nodes(source: str, filename: str, changed_lines: set[int]) -> list[tuple[ast.AST, str, ast.AST]]:
    tree = ast.parse(source, filename=filename)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Compare, ast.BoolOp, ast.If, ast.Return)):
            continue
        start, end = getattr(node, "lineno", 0), getattr(node, "end_lineno", getattr(node, "lineno", 0))
        if not any(start <= line <= end for line in changed_lines):
            continue
        if isinstance(node, ast.Compare):
            for index, op in enumerate(node.ops):
                alternatives = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt,
                                ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
                replacement = alternatives.get(type(op))
                if replacement:
                    found.append((node, "comparison_operator", (index, replacement())))
        elif isinstance(node, ast.BoolOp) and len(node.values) > 1:
            replacement = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            found.append((node, "boolean_operator", replacement))
        elif isinstance(node, ast.If):
            found.append((node.test, "condition_inversion", ast.UnaryOp(op=ast.Not(), operand=node.test)))
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, (bool, int)):
            if not isinstance(node.value.value, bool):
                altered = node.value.value + 1
            else:
                altered = not node.value.value
            found.append((node.value, "return_value", ast.Constant(value=altered)))
    return found


def _apply_mutation(source: str, filename: str,
                    item: tuple[ast.AST, str, ast.AST]) -> tuple[str, str, str, str, int]:
    node, operator, replacement = item
    tree = ast.parse(source, filename=filename)
    target_line = getattr(node, "lineno", 0)
    original_segment = _source_segment(source, node)
    mutated_segment = ""
    target_column = getattr(node, "col_offset", -1)

    class Transformer(ast.NodeTransformer):
        done = False

        def visit_Compare(self, current):
            nonlocal mutated_segment
            if not self.done and operator == "comparison_operator" and current.lineno == target_line \
                    and current.col_offset == target_column:
                index, new_op = replacement
                if index < len(current.ops):
                    current.ops[index] = new_op
                    self.done = True
                    mutated_segment = ast.unparse(current)
                    return current
            return self.generic_visit(current)

        def visit_BoolOp(self, current):
            nonlocal mutated_segment
            if not self.done and operator == "boolean_operator" and current.lineno == target_line \
                    and current.col_offset == target_column:
                current.op = replacement
                self.done = True
                mutated_segment = ast.unparse(current)
                return current
            return self.generic_visit(current)

        def visit_If(self, current):
            nonlocal mutated_segment
            if not self.done and operator == "condition_inversion" and \
                    getattr(current.test, "lineno", -2) == target_line and \
                    getattr(current.test, "col_offset", -1) == target_column:
                current.test = replacement
                self.done = True
                mutated_segment = ast.unparse(current.test)
                return current
            return self.generic_visit(current)

        def visit_Return(self, current):
            nonlocal mutated_segment
            if not self.done and operator == "return_value" and getattr(current.value, "lineno", -2) == target_line \
                    and getattr(current.value, "col_offset", -1) == target_column:
                current.value = replacement
                self.done = True
                mutated_segment = ast.unparse(current.value)
                return current
            return self.generic_visit(current)

    transformer = Transformer()
    tree = transformer.visit(tree)
    if not transformer.done:
        raise ValueError("mutation target no longer exists")
    ast.fix_missing_locations(tree)
    mutated = ast.unparse(tree) + "\n"
    ast.parse(mutated, filename=filename)
    return mutated, operator, original_segment, mutated_segment, target_line


def generate_mutations(source_root: Path, patch: str, limit: int) -> list[tuple[Mutation, Path | None, str | None]]:
    """Build independent mutant source trees from the mechanically passing reference source."""
    if limit < 1:
        return []
    changed = _patch_changed_lines(patch)
    candidates = []
    for rel, lines in sorted(changed.items()):
        rel_inner = Path(*Path(rel).parts[2:])
        source_path = Path(source_root) / rel_inner
        if not source_path.is_file():
            continue
        source = source_path.read_text(encoding="utf-8")
        for item in _candidate_nodes(source, rel, lines):
            candidates.append((rel, source_path, source, item))
    mutants: list[tuple[Mutation, Path | None, str | None]] = []
    for ordinal, (rel, src, original_source, item) in enumerate(candidates[:limit], 1):
        operator = item[1]
        node = item[0]
        line = getattr(node, "lineno", 0)
        mutant_id = f"M{ordinal:03d}-{hashlib.sha256((rel + str(line) + operator).encode()).hexdigest()[:8]}"
        try:
            mutated_source, operator, old_text, mutated_text, line = _apply_mutation(original_source, rel, item)
        except (SyntaxError, ValueError) as exc:
            invalid = Mutation(mutant_id, operator, rel, line, _source_segment(original_source, node),
                               f"invalid: {type(exc).__name__}: {exc}")
            mutants.append((invalid, None, str(exc)))
            continue
        root = Path(tempfile.mkdtemp(prefix="act-mutant-"))
        shutil.copytree(source_root, root / "click", dirs_exist_ok=True)
        target = root / "click" / Path(*Path(rel).parts[2:])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mutated_source, encoding="utf-8", newline="\n")
        metadata = Mutation(mutant_id, operator, rel, line, old_text, mutated_text)
        mutants.append((metadata, root / "click", None))
    return mutants


def execute_mutation_run(cfg, verification_run: str | Path, *, attempts: int = 10,
                         required: bool = False, min_score: float = 0.0,
                         deadline: float | None = None) -> tuple[int, Path, dict]:
    """Verify a mechanical source run, mutate its frozen solution and execute only in Docker."""
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not 1 <= attempts <= 100:
        raise ValueError("mutation attempts must be between 1 and 100")
    if not isinstance(min_score, (int, float)) or isinstance(min_score, bool) or not 0 <= min_score <= 1:
        raise ValueError("mutation minimum score must be between 0 and 1")
    source_run = Path(verification_run)
    if not source_run.is_absolute():
        source_run = Path(cfg.runs_dir) / source_run
    source_run = source_run.resolve()
    if Path(cfg.runs_dir).resolve() not in source_run.parents:
        raise ValueError("mutation source run must be inside runs_dir")
    seal = verify_manifest(source_run)
    source_manifest_hash = sha256_file(source_run / "manifest.json") if (source_run / "manifest.json").is_file() else None
    if not seal.ok:
        raise ValueError("source verification manifest is invalid")
    verdicts = list((source_run / "verification").glob("*/verdict.json"))
    if len(verdicts) != 1:
        raise ValueError(f"expected exactly one task verdict; found {len(verdicts)}")
    verdict = json.loads(verdicts[0].read_text(encoding="utf-8"))
    if verdict.get("verdict") != MECHANICAL_PASS:
        raise ValueError("mutation testing requires MECHANICAL_PASS")
    task_id = verdict.get("task_id") or verdicts[0].parent.name
    task_dir = source_run / "tasks" / task_id
    snapshot = package_snapshot(task_dir)
    if snapshot["digest"] != verdict.get("package_digest"):
        raise ValueError("source task package digest does not match mechanical verdict")
    task_manifest = json.loads((verdicts[0].parent / "package-manifest.json").read_text(encoding="utf-8"))
    if task_manifest.get("digest") != snapshot["digest"]:
        raise ValueError("source task package digest does not match verification package manifest")
    metadata = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8")).get("metadata", {})
    baseline = baseline_from_run(cfg.baseline_run)
    if metadata.get("base_commit") != baseline.base_commit:
        raise ValueError("task baseline differs from configured verified Phase 0 baseline")
    package_patch = (task_dir / "solution/feature.patch").read_text(encoding="utf-8")
    recorder = RunRecorder(cfg.runs_dir)
    started = time.monotonic()
    recorder.write_json("run_config.json", {**cfg.to_json(), "command": "mutate", "source_run": source_run.name,
                                             "attempts": attempts, "required": required, "min_score": min_score})
    recorder.write_json("mutation/source.json", {"source_run": source_run.name,
        "source_manifest_sha256": source_manifest_hash, "task_id": task_id, "package_digest": snapshot["digest"],
        "mechanical_verdict": verdict.get("verdict"), "development_fixture": bool(metadata.get("development_fixture"))})
    from ..generation.sandbox import Sandbox, baseline_image
    temp = None
    worktree = None
    generated = []
    results = []
    run_error = None
    try:
        options = mutation_settings(cfg)
        image = baseline_image(cfg.baseline_run)
        sandbox = Sandbox(image, timeout=options["timeout_seconds"], deadline=deadline)
        temp = Path(tempfile.mkdtemp(prefix="act-mutation-base-"))
        worktree = temp / "repo"
        rec = run_command(["git", "-C", str(cfg.repository_path), "worktree", "add", "--detach", str(worktree), baseline.base_commit], timeout=300)
        if not rec.ok:
            raise RuntimeError(f"baseline worktree unavailable: {rec.stderr.strip()}")
        applied = run_command(["git", "-C", str(worktree), "apply", "--check", str(task_dir / "solution/feature.patch")], timeout=60)
        if not applied.ok:
            raise ValueError(f"reference patch does not apply to baseline: {applied.stderr.strip()}")
        applied = run_command(["git", "-C", str(worktree), "apply", str(task_dir / "solution/feature.patch")], timeout=60)
        if not applied.ok:
            raise ValueError(f"reference patch could not be applied: {applied.stderr.strip()}")
        source_root = worktree / "src" / "click"
        generated = generate_mutations(source_root, package_patch, attempts)
        ids = json.loads((task_dir / "tests/fail_to_pass.json").read_text(encoding="utf-8"))
        feature_dir = recorder.path("mutation/tests")
        shutil.copytree(task_dir / "tests", feature_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("verifier.py", "test.sh", "act_pytest_recorder.py", "act_meta.json",
                                                      "fail_to_pass.json", "pass_to_pass.json"))
        for mutation, mutant_src, invalid_reason in generated:
            if mutant_src is None:
                row = {"mutation_id": mutation.mutation_id, "operator": mutation.operator,
                       "source_file": mutation.source_file, "line": mutation.line,
                       "original_expression": mutation.original, "mutated_expression": mutation.mutated,
                       "patch_sha256": None, "outcome": "INVALID", "invalid_reason": invalid_reason,
                       "feature_outcomes": {}, "regression_outcomes": {}, "duration_seconds": 0,
                       "equivalence": "not assessed"}
                recorder.write_json(f"mutation/results/{mutation.mutation_id}.json", row)
                results.append(row)
                continue
            t0 = time.monotonic()
            feature_out = recorder.path(f"mutation/runs/{mutation.mutation_id}/feature")
            regression_out = recorder.path(f"mutation/runs/{mutation.mutation_id}/regression")
            feature = sandbox.run_feature(feature_dir, feature_out, mutant_src)
            regression = sandbox.run_regression(regression_out, mutant_src)
            required_outcomes = {test_id: feature.outcomes.get(test_id, "not_run") for test_id in ids}
            p2p = json.loads((task_dir / "tests/pass_to_pass.json").read_text(encoding="utf-8"))
            regression_outcomes = {test_id: regression.outcomes.get(test_id, "not_run") for test_id in p2p}
            # Collection errors, skips, xfails, and missing outcomes do not prove that
            # feature tests detected a behavioral mutant.
            outcome = classify_mutation(feature.status, required_outcomes, ids, regression.status)
            rel_inner = Path(*Path(mutation.source_file).parts[2:])
            diff = "\n".join(difflib.unified_diff(
                (worktree / "src" / "click" / rel_inner).read_text(encoding="utf-8").splitlines(),
                (mutant_src / rel_inner).read_text(encoding="utf-8").splitlines(),
                fromfile="reference", tofile=mutation.mutation_id, lineterm=""))
            patch_hash = hashlib.sha256(diff.encode()).hexdigest()
            row = {"mutation_id": mutation.mutation_id, "operator": mutation.operator,
                   "source_file": mutation.source_file, "line": mutation.line,
                   "original_expression": mutation.original, "mutated_expression": mutation.mutated,
                   "patch_sha256": patch_hash, "outcome": outcome,
                   "feature_outcomes": required_outcomes, "regression_outcomes": regression_outcomes,
                   "feature_status": feature.status, "regression_status": regression.status,
                   "duration_seconds": round(time.monotonic() - t0, 3),
                   "equivalence": "unassessed; no mutant is considered equivalent"}
            recorder.write_text(f"mutation/patches/{mutation.mutation_id}.patch", diff + "\n")
            recorder.write_json(f"mutation/results/{mutation.mutation_id}.json", row)
            results.append(row)
            shutil.rmtree(mutant_src.parent, ignore_errors=True)
    except Exception as exc:
        run_error = f"{type(exc).__name__}: {exc}"
    finally:
        for _, mutant_src, _ in generated:
            if mutant_src is not None:
                shutil.rmtree(mutant_src.parent, ignore_errors=True)
        if worktree is not None:
            run_command(["git", "-C", str(cfg.repository_path), "worktree", "remove", "--force", str(worktree)], timeout=300)
            run_command(["git", "-C", str(cfg.repository_path), "worktree", "prune"], timeout=120)
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
    score_report = mutation_score(results)
    counts, denominator, score = score_report["counts"], score_report["denominator"], score_report["score"]
    enough = denominator >= min(attempts, len(results)) and denominator > 0
    policy_pass = bool(enough and score is not None and score >= min_score)
    unchanged = verify_manifest(source_run).ok and sha256_file(source_run / "manifest.json") == source_manifest_hash
    summary = {"run_id": recorder.run_id, "command": "mutate", "source_run": source_run.name,
        "task_id": task_id, "requested_mutants": attempts, "generated_mutants": len(generated),
        "counts": counts, "score": score,
        "score_denominator": score_report["denominator_definition"],
        "equivalence_assessment": "none; all mutants remain unassessed for equivalence",
        "mutation_quality_policy": {"required": required, "minimum_score": min_score,
                                     "pass": policy_pass if required else None},
        "status": "ENVIRONMENT_ERROR" if run_error else "PASS" if policy_pass else "FAIL" if required else "RECORDED_OPTIONAL",
        "error": run_error,
        "source_unchanged": unchanged, "execution_seconds": round(time.monotonic() - started, 3),
        "results": results}
    recorder.write_json("summary.json", summary)
    recorder.finalize()
    seal = verify_manifest(recorder.root)
    summary["evidence_manifest_ok"] = seal.ok
    return (0 if seal.ok and unchanged and not run_error and (policy_pass or not required) else 1), recorder.root, summary
