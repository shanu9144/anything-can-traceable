"""Deterministic Harbor task package builder."""

from __future__ import annotations

import json
import shutil
import time
import tomllib
from pathlib import Path

from .. import __version__
from ..evidence.manifest import EvidencePathError, safe_relpath, verify_manifest
from ..pytest_report import parse_junit_xml
from .models import BaselineInfo, Resources, TaskSpec

TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "templates" / "task"
VERIFIER_FILES = ("tests/test.sh", "tests/verifier.py", "tests/act_pytest_recorder.py")


class BuildError(ValueError):
    pass


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_lf(text), encoding="utf-8", newline="\n")
    if executable:
        path.chmod(0o755)


def _toml_str(value: str) -> str:
    return json.dumps(value)


def rename_with_retry(src: Path, dst: Path, attempts: int = 10) -> None:
    # On Windows, real-time scanners briefly lock freshly written files and the rename fails with WinError 5.
    for attempt in range(attempts):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


def baseline_from_run(run_dir: Path) -> BaselineInfo:
    """Load verified Phase 0 evidence; refuse anything unverified or tampered."""
    run_dir = Path(run_dir)
    check = verify_manifest(run_dir)
    if not check.ok:
        raise BuildError(f"baseline evidence failed manifest verification: {check.to_json()}")
    base = run_dir / "baseline"
    summary = json.loads((base / "summary.json").read_text(encoding="utf-8"))
    if summary.get("status") != "verified" or not summary.get("verified"):
        raise BuildError(f"baseline run {run_dir.name} is not verified (status={summary.get('status')})")
    repo = json.loads((base / "repository.json").read_text(encoding="utf-8"))
    inventory = json.loads((base / "test_inventory.json").read_text(encoding="utf-8"))
    report = parse_junit_xml(base / "pytest.xml")
    passed = tuple(c.node_id for c in report.cases if c.outcome == "passed")
    return BaselineInfo(
        repository_url=repo["repository_url"].removesuffix(".git"),
        base_commit=repo["commit_sha"],
        release_tag=repo.get("release_tag"),
        license=repo.get("license") or "",
        base_image=summary["docker_image"]["base"],
        test_requirements=(base / "test-requirements.lock.txt").read_text(encoding="utf-8"),
        run_id=run_dir.name,
        passed_test_ids=passed,
        collected_test_ids=tuple(inventory["test_ids"]),
    )


def _task_toml(spec: TaskSpec, baseline: BaselineInfo) -> str:
    r = spec.resources
    lines = [
        'schema_version = "1.4"',
        "",
        "[metadata]",
        f"task_id = {_toml_str(spec.task_id)}",
        f"title = {_toml_str(spec.title)}",
        'category = "feature"',
        f"repository_url = {_toml_str(baseline.repository_url)}",
        f"base_commit = {_toml_str(baseline.base_commit)}",
        f"release_tag = {_toml_str(baseline.release_tag or '')}",
        f"license = {_toml_str(baseline.license)}",
        f"baseline_run = {_toml_str(baseline.run_id)}",
        f"generator = {_toml_str('anything-can-traceable ' + __version__)}",
        f"development_fixture = {'true' if spec.development_fixture else 'false'}",
        "",
        "[verifier]",
        f"timeout_sec = {float(r.verifier_timeout_sec)}",
        f'env = {{ ACT_PYTEST_TIMEOUT = "{int(r.pytest_timeout_sec)}" }}',
        "",
        "[agent]",
        f"timeout_sec = {float(r.agent_timeout_sec)}",
        "",
        "[environment]",
        f"build_timeout_sec = {float(r.build_timeout_sec)}",
        'network_mode = "no-network"',
        f"cpus = {int(r.cpus)}",
        f"memory_mb = {int(r.memory_mb)}",
        "",
    ]
    return "\n".join(lines)


def build_package(spec: TaskSpec, baseline: BaselineInfo, out_dir: Path) -> Path:
    """Render a Harbor task package; refuses to overwrite an existing directory."""
    out = Path(out_dir) / spec.task_id
    if out.exists():
        raise BuildError(f"{out} already exists; packages are immutable once built")
    if not spec.fail_to_pass or not spec.pass_to_pass:
        raise BuildError("FAIL_TO_PASS and PASS_TO_PASS must both be non-empty")
    if not spec.reference_patch.strip() or not spec.requirement.strip():
        raise BuildError("requirement text and reference patch must be non-empty")
    reserved = {"test.sh", "verifier.py", "act_pytest_recorder.py", "act_meta.json",
                "fail_to_pass.json", "pass_to_pass.json"}
    for name in spec.feature_test_files:
        if name in reserved or "/" in name or "\\" in name or not name.startswith("test_") \
                or not name.endswith(".py"):
            raise BuildError(f"invalid feature test filename {name!r}")

    tmp = out.with_name(out.name + ".partial")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        _write(tmp / "instruction.md", spec.requirement.rstrip() + "\n")
        _write(tmp / "task.toml", _task_toml(spec, baseline))
        dockerfile = (TEMPLATE_DIR / "environment/Dockerfile").read_text(encoding="utf-8")
        dockerfile = (dockerfile.replace("@@BASE_IMAGE@@", baseline.base_image)
                      .replace("@@REPOSITORY_URL@@", baseline.repository_url + ".git")
                      .replace("@@BASE_COMMIT@@", baseline.base_commit))
        _write(tmp / "environment/Dockerfile", dockerfile)
        _write(tmp / "environment/test-requirements.txt", baseline.test_requirements)
        _write(tmp / "solution/solve.sh", (TEMPLATE_DIR / "solution/solve.sh").read_text(encoding="utf-8"), True)
        _write(tmp / "solution/feature.patch", spec.reference_patch)
        for rel in VERIFIER_FILES:
            _write(tmp / rel, (TEMPLATE_DIR / rel).read_text(encoding="utf-8"), rel.endswith(".sh"))
        for name, source in sorted(spec.feature_test_files.items()):
            _write(tmp / "tests" / name, source)
        _write(tmp / "tests/act_meta.json",
               json.dumps({"task_id": spec.task_id, "base_commit": baseline.base_commit}, indent=2) + "\n")
        _write(tmp / "tests/fail_to_pass.json", json.dumps(list(spec.fail_to_pass), indent=2) + "\n")
        _write(tmp / "tests/pass_to_pass.json", json.dumps(list(spec.pass_to_pass), indent=2) + "\n")
        rename_with_retry(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return out


def load_spec(spec_path: Path, baseline: BaselineInfo) -> TaskSpec:
    """Load a TOML task spec; file references are resolved relative to the spec file."""
    spec_path = Path(spec_path)
    base = spec_path.parent
    data = tomllib.loads(spec_path.read_text(encoding="utf-8"))

    def read(rel: str) -> str:
        path = (base / rel).resolve()
        if not path.is_file():
            raise BuildError(f"spec references missing file {rel}")
        return path.read_text(encoding="utf-8")

    p2p_mode = data.get("pass_to_pass", "baseline-passed")
    if p2p_mode == "baseline-passed":
        p2p = baseline.passed_test_ids
    elif isinstance(p2p_mode, list):
        p2p = tuple(p2p_mode)
    else:
        raise BuildError("pass_to_pass must be 'baseline-passed' or a list of node IDs")
    try:
        return TaskSpec(
            task_id=data["task_id"],
            title=data["title"],
            requirement=read(data["instruction_file"]),
            reference_patch=read(data["patch_file"]),
            feature_test_files={Path(rel).name: read(rel) for rel in data["feature_test_files"]},
            fail_to_pass=tuple(data["fail_to_pass"]),
            pass_to_pass=p2p,
            resources=Resources(**data.get("resources", {})),
            development_fixture=bool(data.get("development_fixture", False)),
        )
    except (KeyError, TypeError) as exc:
        raise BuildError(f"invalid spec {spec_path}: {exc}") from exc


def copy_package(task_dir: Path, dest_root: Path) -> Path:
    """Freeze a package copy (no symlinks, contained paths) for execution."""
    dest = Path(dest_root) / Path(task_dir).name
    if dest.exists():
        raise BuildError(f"{dest} already exists")
    for path in sorted(Path(task_dir).rglob("*")):
        if path.is_symlink():
            raise EvidencePathError(f"symlink in package: {path}")
        rel = path.relative_to(task_dir).as_posix()
        target = safe_relpath(dest, rel)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    return dest
