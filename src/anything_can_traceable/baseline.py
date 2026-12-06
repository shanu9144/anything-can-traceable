"""Click baseline acquisition, pinning, Docker build and original test execution."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tarfile
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from .config import Config, is_full_sha
from .evidence.manifest import verify_manifest
from .evidence.recorder import RunRecorder
from .execution import ExecutionRecord, run_command
from .preflight import PASS, run_preflight
from .pytest_report import ReportError, evaluate_baseline, parse_collect_only, parse_junit_xml

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "baseline"
STABLE_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_BLOCKED = 0, 1, 2, 3


class BaselineError(RuntimeError):
    """Baseline cannot be established; ``blocked`` marks environmental causes."""

    def __init__(self, message: str, blocked: bool = False):
        super().__init__(message)
        self.blocked = blocked


# ---------------------------------------------------------------- pure helpers

def select_stable_tag(tags: list[str]) -> str:
    """Highest final release tag (X.Y.Z); pre-releases, dev and rc tags are ignored."""
    stable = []
    for tag in tags:
        if STABLE_TAG_RE.match(tag.strip()):
            try:
                version = Version(tag.strip())
            except InvalidVersion:
                continue
            if not version.is_prerelease and not version.is_devrelease:
                stable.append((version, tag.strip()))
    if not stable:
        raise BaselineError("no stable release tags found")
    return max(stable)[1]


def _normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    return url[:-4] if url.endswith(".git") else url


def select_python_version(pyproject: dict) -> str:
    """Highest CPython version tested by the release's own tox env_list that satisfies requires-python."""
    requires = SpecifierSet(pyproject.get("project", {}).get("requires-python", ""))
    envs = pyproject.get("tool", {}).get("tox", {}).get("env_list", [])
    candidates = []
    for env in envs:
        m = re.fullmatch(r"py(3)\.(\d+)", env)
        if m:
            v = Version(f"{m.group(1)}.{m.group(2)}")
            if requires.contains(f"{v}.0"):
                candidates.append(v)
    if not candidates:
        raise BaselineError("cannot derive a Python version from tox env_list/requires-python")
    return str(max(candidates))


def _combine_markers(a: str | None, b: str | None) -> str | None:
    if a and b:
        return f"({a}) and ({b})"
    return a or b


def pinned_requirements_from_uv_lock(lock_text: str, project: str, group: str) -> list[str]:
    """Hash-pinned requirement lines for a dependency group, resolved from uv.lock."""
    lock = tomllib.loads(lock_text)
    packages = lock.get("package", [])
    by_name: dict[str, list[dict]] = {}
    for pkg in packages:
        by_name.setdefault(pkg["name"], []).append(pkg)
    roots = [p for p in by_name.get(project, []) if "editable" in p.get("source", {}) or "virtual" in p.get("source", {})]
    if not roots:
        raise BaselineError(f"project '{project}' not found in uv.lock")
    group_deps = roots[0].get("dev-dependencies", {}).get(group)
    if group_deps is None:
        raise BaselineError(f"dependency group '{group}' not found in uv.lock")

    resolved: dict[tuple[str, str], set[str | None]] = {}

    def visit(dep: dict, marker: str | None, stack: tuple[str, ...]) -> None:
        name = dep["name"]
        options = by_name.get(name, [])
        if "version" in dep:
            options = [p for p in options if p["version"] == dep["version"]]
        if len(options) != 1:
            raise BaselineError(f"ambiguous or missing lock entry for '{name}'")
        pkg = options[0]
        key = (name, pkg["version"])
        if name in stack:
            return
        markers = resolved.setdefault(key, set())
        if marker in markers:
            return
        markers.add(marker)
        for sub in pkg.get("dependencies", []):
            visit(sub, _combine_markers(marker, sub.get("marker")), stack + (name,))

    for dep in group_deps:
        visit(dep, dep.get("marker"), (project,))

    lines = []
    for (name, version), markers in sorted(resolved.items()):
        pkg = next(p for p in by_name[name] if p["version"] == version)
        hashes = sorted({w["hash"] for w in pkg.get("wheels", []) if "hash" in w}
                        | ({pkg["sdist"]["hash"]} if "hash" in pkg.get("sdist", {}) else set()))
        if not hashes:
            raise BaselineError(f"no hashes recorded for {name}=={version}")
        marker = None if None in markers else " or ".join(f"({m})" for m in sorted(markers))
        line = f"{name}=={version}" + (f" ; {marker}" if marker else "")
        lines.append(" \\\n    ".join([line] + [f"--hash={h}" for h in hashes]))
    return lines


def default_test_command(pyproject: dict) -> list[str]:
    """The release's documented tox test command, minus tox-only placeholders."""
    cmds = pyproject.get("tool", {}).get("tox", {}).get("env_run_base", {}).get("commands", [])
    if not cmds or not cmds[0] or cmds[0][0] != "pytest":
        raise BaselineError("could not find the documented pytest command in [tool.tox.env_run_base]")
    return [a for a in cmds[0] if isinstance(a, str) and "{" not in a]


# --------------------------------------------------------------- git operations

def _git(args: list[str], cwd: Path | None, rec: RunRecorder, timeout: int = 300) -> ExecutionRecord:
    result = run_command(["git", *args], cwd=cwd, timeout=timeout)
    rec.event("command", **result.to_json())
    return result


def _require(result: ExecutionRecord, what: str) -> str:
    if result.ok:
        return result.stdout.strip()
    blocked = result.status != "failed"
    raise BaselineError(f"{what} failed: {result.error or result.stderr.strip() or result.exit_code}", blocked)


def ensure_clone(cfg: Config, rec: RunRecorder) -> Path:
    path = cfg.repository_path
    if path.exists():
        top = _git(["rev-parse", "--show-toplevel"], path, rec)
        if not top.ok or Path(top.stdout.strip()).resolve() != path.resolve():
            raise BaselineError(f"{path} exists but is not the root of a git clone; refusing to touch it")
        origin = _require(_git(["remote", "get-url", "origin"], path, rec), "reading origin")
        if _normalize_url(origin) != _normalize_url(cfg.repository_url):
            raise BaselineError(f"{path} origin is {origin!r}, expected {cfg.repository_url!r}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        _require(_git(["clone", "--no-checkout", cfg.repository_url, str(path)], None, rec, cfg.timeout_seconds),
                 "git clone")
    fetch = _git(["fetch", "--tags", "origin"], path, rec, cfg.timeout_seconds)
    if not fetch.ok:
        rec.event("warning", message="git fetch --tags failed; using local tags", stderr=fetch.stderr[-2000:])
    return path


def resolve_baseline(cfg: Config, repo: Path, rec: RunRecorder) -> tuple[str | None, str]:
    tags = _require(_git(["tag", "--list"], repo, rec), "listing tags").splitlines()
    if cfg.baseline_sha:
        sha = _require(_git(["rev-parse", "--verify", f"{cfg.baseline_sha}^{{commit}}"], repo, rec),
                       "resolving baseline_sha")
        tag = cfg.release_tag
        if tag:
            tag_sha = _require(_git(["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], repo, rec),
                               f"resolving tag {tag}")
            if tag_sha != sha:
                raise BaselineError(f"tag {tag} points to {tag_sha}, not configured baseline_sha {sha}")
    else:
        tag = cfg.release_tag or select_stable_tag(tags)
        sha = _require(_git(["rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], repo, rec),
                       f"resolving tag {tag}")
    if not is_full_sha(sha):
        raise BaselineError(f"resolved commit is not a full SHA: {sha!r}")
    return tag, sha


def ensure_worktree(repo: Path, sha: str, rec: RunRecorder) -> Path:
    wt = repo.parent / "worktrees" / f"{repo.name}-{sha[:12]}"
    if not wt.exists():
        _require(_git(["worktree", "add", "--detach", str(wt), sha], repo, rec), "git worktree add")
    head = _require(_git(["rev-parse", "HEAD"], wt, rec), "reading worktree HEAD")
    if head != sha:
        raise BaselineError(f"worktree {wt} is at {head}, expected {sha}; remove it manually to recreate")
    return wt


# ---------------------------------------------------------- container helpers

def _ctr(exe: str, args: list[str], rec: RunRecorder, timeout: int) -> ExecutionRecord:
    result = run_command([exe, *args], timeout=timeout, env=_engine_env())
    rec.event("command", **result.to_json())
    return result


def _engine_env() -> dict[str, str]:
    # Pass only what the engine CLI needs; credentials in the host env never reach build args.
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
            "ProgramData", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
            "CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINER_SSHKEY", "CONTAINERS_CONF")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["DOCKER_BUILDKIT"] = "1"
    return env


def _log_text(result: ExecutionRecord) -> str:
    header = (f"# args: {result.args}\n# status: {result.status} exit_code: {result.exit_code}\n"
              f"# started: {result.started_at} finished: {result.finished_at} duration_s: {result.duration_seconds}\n")
    return header + "\n## stdout\n" + result.stdout + "\n## stderr\n" + result.stderr


def _export_source(repo: Path, sha: str, dest: Path, rec: RunRecorder, timeout: int) -> None:
    tar_path = dest.parent / "source.tar"
    _require(_git(["archive", "--format=tar", "-o", str(tar_path), sha], repo, rec, timeout), "git archive")
    with tarfile.open(tar_path) as tar:
        tar.extractall(dest, filter="data")
    tar_path.unlink()


# ------------------------------------------------------------------ pipeline

def _read_repo_metadata(wt: Path, cfg: Config, tag: str | None, sha: str,
                        rec: RunRecorder) -> tuple[dict, dict]:
    pyproject_text = (wt / "pyproject.toml").read_text(encoding="utf-8")
    pyproject = tomllib.loads(pyproject_text)
    project = pyproject.get("project", {})
    status = _require(_git(["status", "--porcelain", "--untracked-files=all"], wt, rec), "git status")
    commit_date = _require(_git(["show", "-s", "--format=%cI", sha], wt, rec), "reading commit date")
    subject = _require(_git(["show", "-s", "--format=%s", sha], wt, rec), "reading commit subject")
    tag_type = _require(_git(["cat-file", "-t", f"refs/tags/{tag}"], wt, rec), "tag type") if tag else None
    license_files = project.get("license-files") or [p.name for p in wt.glob("LICENSE*")]
    licenses = {f: hashlib.sha256((wt / f).read_bytes()).hexdigest() for f in license_files if (wt / f).is_file()}
    groups = pyproject.get("dependency-groups", {})
    pytest_ini = pyproject.get("tool", {}).get("pytest", {}).get("ini_options", {})
    return {
        "repository_url": cfg.repository_url,
        "release_tag": tag,
        "tag_object_type": tag_type,
        "commit_sha": sha,
        "commit_date": commit_date,
        "commit_subject": subject,
        "license": project.get("license"),
        "license_files_sha256": licenses,
        "worktree_path": str(wt),
        "working_tree_status": "clean" if not status else "dirty",
        "working_tree_porcelain": status.splitlines(),
        "project_name": project.get("name"),
        "project_version": project.get("version"),
        "requires_python": project.get("requires-python"),
        "runtime_dependencies": project.get("dependencies", []),
        "build_system": pyproject.get("build-system", {}),
        "test_dependency_group": groups.get("tests"),
        "pytest_ini_options": pytest_ini,
        "documented_test_command": default_test_command(pyproject),
        "tox_env_list": pyproject.get("tool", {}).get("tox", {}).get("env_list", []),
        "has_uv_lock": (wt / "uv.lock").is_file(),
    }, pyproject


def _finish(rec: RunRecorder, summary: dict, exit_code: int) -> int:
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    rec.write_json("baseline/summary.json", summary)
    rec.finalize()
    check = verify_manifest(rec.root)
    if not check.ok:
        print(f"manifest self-check failed: {check.to_json()}")
        return EXIT_FAILED
    return exit_code


def verify_baseline(cfg: Config, rec: RunRecorder, workdir: Path) -> int:
    summary: dict[str, Any] = {"run_id": rec.run_id, "status": "incomplete", "verified": False,
                               "started_at": datetime.now(timezone.utc).isoformat(), "reasons": []}
    rec.write_json("run_config.json", cfg.to_json())
    rec.event("run_started", run_id=rec.run_id)

    env = run_preflight(workdir, cfg.harbor_version_spec, cfg.container_engine)
    rec.write_json("environment.json", env)
    checks = {c["name"]: c for c in env["checks"]}
    rec.event("preflight", ok=env["ok"], failing=[n for n, c in checks.items() if c["status"] != PASS])

    try:
        repo = ensure_clone(cfg, rec)
        tag, sha = resolve_baseline(cfg, repo, rec)
        wt = ensure_worktree(repo, sha, rec)
        meta, pyproject = _read_repo_metadata(wt, cfg, tag, sha, rec)
        summary.update(release_tag=tag, commit_sha=sha)
        if meta["working_tree_status"] != "clean":
            raise BaselineError("baseline worktree is not clean; refusing to use it")
        py_version = select_python_version(pyproject)
        # Fully qualified so podman never prompts for a short-name registry.
        image = cfg.python_image if cfg.python_image != "auto" else f"docker.io/library/python:{py_version}-slim"
        meta["selected_python"] = py_version
        meta["python_image"] = image
        lock_text = (wt / "uv.lock").read_text(encoding="utf-8")
        requirements = pinned_requirements_from_uv_lock(lock_text, meta["project_name"], "tests")
        rec.write_text("baseline/test-requirements.lock.txt", "\n".join(requirements) + "\n")
        rec.write_json("baseline/repository.json", meta)
    except BaselineError as exc:
        summary["reasons"].append(str(exc))
        summary["status"] = "blocked" if exc.blocked else "failed"
        return _finish(rec, summary, EXIT_BLOCKED if exc.blocked else EXIT_FAILED)

    engine_ready = all(checks[n]["status"] == PASS for n in ("container_cli", "container_daemon", "container_run"))
    if not engine_ready:
        summary["status"] = "blocked"
        summary["reasons"].append("No working container engine (docker/podman); original tests were NOT executed. "
                                  "See environment.json for the failing checks and remedies.")
        return _finish(rec, summary, EXIT_BLOCKED)

    engine = env["container_engine"]
    summary["container_engine"] = engine
    return _run_in_docker(cfg, rec, summary, repo, sha, meta, requirements, engine)


def _run_in_docker(cfg: Config, rec: RunRecorder, summary: dict, repo: Path, sha: str, meta: dict,
                   requirements: list[str], engine: dict) -> int:
    def _docker(args: list[str], rec: RunRecorder, timeout: int) -> ExecutionRecord:
        return _ctr(engine["executable"], args, rec, timeout)

    t = cfg.timeout_seconds
    image_tag = f"anything-can-traceable/baseline:{sha[:12]}"
    container = f"act-baseline-{rec.run_id.lower()}"
    try:
        pull = _docker(["pull", meta["python_image"]], rec, t)
        _require(pull, f"{engine['name']} pull {meta['python_image']}")
        digest = _require(_docker(["image", "inspect", "--format", "{{index .RepoDigests 0}}", meta["python_image"]],
                                  rec, 60), "resolving base image digest")
        summary["base_image_digest"] = digest

        with tempfile.TemporaryDirectory(prefix="act-baseline-") as tmp:
            ctx = Path(tmp) / "context"
            (ctx / "source").mkdir(parents=True)
            _export_source(repo, sha, ctx / "source", rec, t)
            shutil.copyfile(TEMPLATE_DIR / "Dockerfile", ctx / "Dockerfile")
            (ctx / "test-requirements.txt").write_text("\n".join(requirements) + "\n", encoding="utf-8")
            # podman build has no --progress flag; docker needs it for plain, loggable output.
            progress = ["--progress=plain"] if engine["name"] == "docker" else []
            build = _docker(["build", *progress, "--pull=false", "-t", image_tag,
                             "--build-arg", f"PYTHON_IMAGE={digest}", "--build-arg", f"BASELINE_SHA={sha}",
                             str(ctx)], rec, t)
        rec.write_text("baseline/docker-build.log", _log_text(build))
        _require(build, f"{engine['name']} build")
        image_id = _require(_docker(["image", "inspect", "--format", "{{.Id}}", image_tag], rec, 60),
                            "reading image id")
        summary["docker_image"] = {"engine": engine["name"], "tag": image_tag, "id": image_id, "base": digest}

        run_base = ["run", "--rm", "--network", "none", "--cap-drop", "ALL",
                    "--security-opt", "no-new-privileges", image_tag]
        in_image_sha = _require(_docker([*run_base, "cat", "/opt/baseline/BASELINE_SHA"], rec, 120),
                                "reading baseline SHA from image")
        if in_image_sha != sha:
            raise BaselineError(f"image baseline SHA {in_image_sha!r} != {sha}")

        freeze = _docker([*run_base, "python", "-m", "pip", "freeze", "--all"], rec, 300)
        pyver = _docker([*run_base, "python", "-VV"], rec, 120)
        os_pkgs = _docker([*run_base, "dpkg-query", "-W", "-f", "${Package}=${Version}\n"], rec, 120)
        _require(freeze, "pip freeze")
        rec.write_text("baseline/dependencies.txt",
                       f"# {pyver.stdout.strip()}\n# image {image_id}\n# base {digest}\n"
                       f"# [python packages]\n{freeze.stdout}\n# [os packages]\n{os_pkgs.stdout}")

        test_cmd = ["python", "-m", *meta["documented_test_command"], "-p", "no:cacheprovider",
                    "--basetemp=/tmp/pytest-basetemp"]
        # -v from the documented command would cancel -q and print a tree instead of node IDs.
        collect_cmd = [a for a in test_cmd if a not in ("-v", "--verbose")]
        collect = _docker([*run_base, *collect_cmd, "--collect-only", "-q"], rec, t)
        rec.write_text("baseline/pytest-collect.log", _log_text(collect))
        ids, reported = parse_collect_only(collect.stdout)
        deselected = re.search(r"(\d+) deselected", collect.stdout)
        exclusions = {"addopts": meta["pytest_ini_options"].get("addopts"),
                      "deselected_by_default": int(deselected.group(1)) if deselected else 0}
        rec.write_json("baseline/test_inventory.json", {
            "collect_exit_code": collect.exit_code, "reported_count": reported,
            "count": len(ids), "default_exclusions": exclusions, "test_ids": ids})

        test = _docker(["run", "--name", container, "--network", "none", "--cap-drop", "ALL",
                        "--security-opt", "no-new-privileges", image_tag,
                        *test_cmd, "--junitxml=/tmp/pytest.xml", "-o", "junit_family=xunit2"], rec, t)
        rec.write_text("baseline/pytest-stdout.log", test.stdout)
        rec.write_text("baseline/pytest-stderr.log", test.stderr)
        with tempfile.TemporaryDirectory(prefix="act-junit-") as tmp:
            cp = _docker(["cp", f"{container}:/tmp/pytest.xml", str(Path(tmp) / "pytest.xml")], rec, 120)
            if cp.ok:
                rec.write_bytes("baseline/pytest.xml", (Path(tmp) / "pytest.xml").read_bytes())
        _docker(["rm", "-f", container], rec, 120)

        report = None
        if cp.ok:
            try:
                report = parse_junit_xml(rec.root / "baseline" / "pytest.xml")
            except ReportError as exc:
                summary["reasons"].append(str(exc))
        ok, reasons = evaluate_baseline(report, test.exit_code, ids)
        summary["reasons"].extend(reasons)
        summary["pytest"] = {
            "command": test.args, "exit_code": test.exit_code, "status": test.status,
            "started_at": test.started_at, "finished_at": test.finished_at,
            "duration_seconds": test.duration_seconds,
            "counts": report.counts() if report else None,
            "collected": len(ids),
            "default_exclusions": exclusions,
            "skipped_tests": [{"id": c.node_id, "reason": c.message} for c in report.cases
                              if c.outcome == "skipped"] if report else [],
            "xfailed_tests": [{"id": c.node_id, "reason": c.message} for c in report.cases
                               if c.outcome == "xfailed"] if report else [],
            "failed_tests": [c.node_id for c in report.cases if c.outcome in ("failed", "error")] if report else [],
        }
        summary["verified"] = ok and not summary["reasons"]
        summary["status"] = "verified" if summary["verified"] else "failed"
        return _finish(rec, summary, EXIT_OK if summary["verified"] else EXIT_FAILED)
    except BaselineError as exc:
        _docker(["rm", "-f", container], rec, 120)
        summary["reasons"].append(str(exc))
        summary["status"] = "blocked" if exc.blocked else "failed"
        return _finish(rec, summary, EXIT_BLOCKED if exc.blocked else EXIT_FAILED)
