"""Static validation of task packages and package snapshots."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import is_full_sha
from ..evidence.manifest import EvidencePathError, build_manifest
from ..execution import redact
from .models import TASK_ID_RE

MANDATORY_FILES = (
    "instruction.md",
    "task.toml",
    "environment/Dockerfile",
    "solution/solve.sh",
    "solution/feature.patch",
    "tests/test.sh",
    "tests/verifier.py",
    "tests/fail_to_pass.json",
    "tests/pass_to_pass.json",
)
REQUIRED_METADATA = ("task_id", "title", "category", "repository_url", "base_commit", "license")
# Paths a reference patch must never touch: original tests and test/verifier configuration.
PROTECTED_PATCH_PATHS = re.compile(
    r"^(tests/|\.github/)|(^|/)(conftest\.py|pyproject\.toml|setup\.cfg|tox\.ini|pytest\.ini|noxfile\.py)$")
# Strings whose presence in the agent-visible environment indicates solution/verifier leakage.
LEAK_MARKERS = ("/solution", "feature.patch", "solve.sh", "/tests", "fail_to_pass", "pass_to_pass",
                "verifier.py", "test_feature")


@dataclass
class ValidationReport:
    task_dir: str
    issues: dict[str, list[str]] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    patch_paths: list[str] = field(default_factory=list)

    def add(self, category: str, message: str) -> None:
        self.issues.setdefault(category, []).append(message)

    def ok(self, *categories: str) -> bool:
        cats = categories or tuple(self.issues)
        return not any(self.issues.get(c) for c in cats)

    def to_json(self) -> dict:
        return {**asdict(self), "ok": self.ok()}


def package_snapshot(task_dir: Path) -> dict:
    """SHA-256 inventory of every file in the package plus a single digest over it."""
    files = build_manifest(task_dir)["files"]
    canonical = json.dumps([[f["path"], f["size"], f["sha256"]] for f in files], separators=(",", ":"))
    return {"digest": hashlib.sha256(canonical.encode()).hexdigest(), "files": files}


def patch_paths(patch: str) -> list[str]:
    paths: list[str] = []
    for line in patch.splitlines():
        m = re.match(r"^diff --git a/(\S+) b/(\S+)$", line)
        if m:
            paths += [m.group(1), m.group(2)]
    return sorted(set(paths))


# Signature/parameter declarations: the public interface must be stated in the requirements, so these are not leaks.
_INTERFACE_LINE_RE = re.compile(
    r"^(@[\w.]+(\(.*\))?|(async\s+)?def\s+\w+\s*\([^)]*(\)\s*(->\s*[^:]+)?:)?|class\s+\w+[^:]*:|\)\s*(->.*)?:?|"
    r"[*]{0,2}[A-Za-z_]\w*\s*(:\s*[^=]+?)?(\s*=\s*[^,]+?)?\s*,?\s*(\)\s*(->\s*.+)?:)?)$")


def patch_added_lines(patch: str, min_len: int = 24) -> list[str]:
    """Added implementation lines worth checking for verbatim leakage (interface declarations excluded)."""
    lines = []
    for line in patch.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        text = line[1:].strip()
        if len(text) >= min_len and not _INTERFACE_LINE_RE.fullmatch(text):
            lines.append(text)
    return lines


def _load_ids(path: Path, label: str, report: ValidationReport) -> list[str]:
    try:
        ids = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report.add("inventory", f"{label}: unreadable ({exc})")
        return []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        report.add("inventory", f"{label}: must be a JSON list of pytest node IDs")
        return []
    if not ids:
        report.add("inventory", f"{label}: empty")
    dupes = sorted({i for i in ids if ids.count(i) > 1}) if len(ids) != len(set(ids)) else []
    if dupes:
        report.add("inventory", f"{label}: duplicate IDs {dupes[:5]}")
    bad = [i for i in ids if "::" not in i or i.startswith("/") or ".." in i.split("::")[0].split("/")]
    if bad:
        report.add("inventory", f"{label}: invalid node IDs {bad[:5]}")
    return ids


def _check_harbor_config(raw: dict, text: str, report: ValidationReport) -> None:
    try:
        from harbor.models.task.config import TaskConfig
    except ImportError:
        report.add("harbor_config", "harbor package not importable; cannot validate task.toml against Harbor")
        return
    try:
        TaskConfig.model_validate_toml(text)
    except Exception as exc:  # pydantic.ValidationError and friends
        report.add("harbor_config", f"Harbor TaskConfig rejected task.toml: {exc}")
        return
    fields = TaskConfig.model_fields
    for key, value in raw.items():
        if key not in fields and key != "version":
            report.add("harbor_config", f"unsupported top-level field '{key}'")
            continue
        annotation = fields[key].annotation if key in fields else None
        model = next((a for a in getattr(annotation, "__args__", (annotation,))
                      if hasattr(a, "model_fields")), None)
        if isinstance(value, dict) and model is not None:
            for sub in value:
                if sub not in model.model_fields:
                    report.add("harbor_config", f"unsupported field '{key}.{sub}'")


def validate_package(task_dir: Path, baseline_collected: set[str] | None = None,
                     baseline_passed: set[str] | None = None) -> ValidationReport:
    task_dir = Path(task_dir)
    report = ValidationReport(task_dir=str(task_dir))

    try:
        inventory = {f["path"] for f in build_manifest(task_dir)["files"]}
    except EvidencePathError as exc:
        report.add("structure", str(exc))
        return report
    for rel in MANDATORY_FILES:
        path = task_dir / rel
        if rel not in inventory:
            report.add("structure", f"missing mandatory file {rel}")
        elif path.stat().st_size == 0:
            report.add("structure", f"empty mandatory file {rel}")
    if not report.ok("structure"):
        return report

    text = (task_dir / "task.toml").read_text(encoding="utf-8")
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        report.add("harbor_config", f"task.toml is not valid TOML: {exc}")
        return report
    _check_harbor_config(raw, text, report)
    meta = raw.get("metadata", {}) if isinstance(raw.get("metadata"), dict) else {}
    report.metadata = meta
    for key in REQUIRED_METADATA:
        if not meta.get(key):
            report.add("metadata", f"metadata.{key} is required")
    if meta.get("task_id") and not re.match(TASK_ID_RE, str(meta["task_id"])):
        report.add("metadata", "metadata.task_id must match " + TASK_ID_RE)
    if meta.get("task_id") and meta.get("task_id") != task_dir.name:
        report.add("metadata", f"directory name {task_dir.name!r} != metadata.task_id {meta.get('task_id')!r}")
    if meta.get("category") not in (None, "feature"):
        report.add("metadata", "metadata.category must be 'feature' (bug-fix tasks are not allowed)")
    if meta.get("repository_url") and not str(meta["repository_url"]).startswith("https://"):
        report.add("metadata", "metadata.repository_url must be an https URL")
    if meta.get("base_commit") and not is_full_sha(str(meta["base_commit"])):
        report.add("metadata", "metadata.base_commit must be a full 40-character SHA")

    patch = (task_dir / "solution/feature.patch").read_text(encoding="utf-8")
    report.patch_paths = patch_paths(patch)
    if not report.patch_paths:
        report.add("patch", "feature.patch contains no 'diff --git' file sections")
    for p in report.patch_paths:
        if p.startswith("/") or ".." in p.split("/"):
            report.add("patch", f"patch path escapes repository: {p}")
        elif PROTECTED_PATCH_PATHS.search(p):
            report.add("protected_paths", f"reference patch modifies protected path {p}")

    f2p = _load_ids(task_dir / "tests/fail_to_pass.json", "fail_to_pass", report)
    p2p = _load_ids(task_dir / "tests/pass_to_pass.json", "pass_to_pass", report)
    report.fail_to_pass, report.pass_to_pass = f2p, p2p
    overlap = sorted(set(f2p) & set(p2p))
    if overlap:
        report.add("inventory", f"feature and regression lists overlap: {overlap[:5]}")
    for test_id in f2p:
        rel = "tests/" + test_id.split("::")[0]
        if rel not in inventory:
            report.add("inventory", f"FAIL_TO_PASS {test_id} refers to missing file {rel}")
    for test_id in p2p:
        if not test_id.startswith("tests/"):
            report.add("inventory", f"PASS_TO_PASS {test_id} is not an original repository test")
    if baseline_collected is not None:
        missing = [i for i in p2p if i not in baseline_collected]
        if missing:
            report.add("inventory", f"{len(missing)} PASS_TO_PASS IDs were not collected at baseline: {missing[:5]}")
    if baseline_passed is not None:
        not_passing = [i for i in p2p if i in (baseline_collected or set()) and i not in baseline_passed]
        if not_passing:
            report.add("inventory", f"{len(not_passing)} PASS_TO_PASS IDs did not pass at baseline: {not_passing[:5]}")

    for rel in sorted(inventory):
        try:
            content = (task_dir / rel).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if redact(content) != content:
            report.add("credentials", f"possible credential in {rel}")

    env_files = sorted(p for p in inventory if p.startswith("environment/"))
    hidden = {(task_dir / p).read_bytes() for p in inventory if p.startswith(("solution/", "tests/"))}
    for rel in env_files:
        data = (task_dir / rel).read_bytes()
        if data in hidden:
            report.add("isolation", f"{rel} duplicates a solution/tests file")
        lowered = data.decode("utf-8", errors="replace")
        for marker in LEAK_MARKERS:
            if marker in lowered:
                report.add("isolation", f"{rel} references hidden artifact marker {marker!r}")
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
    for line in patch_added_lines(patch):
        if line in instruction:
            report.add("isolation", f"instruction.md contains reference-patch line: {line[:60]!r}")
            break
    return report
