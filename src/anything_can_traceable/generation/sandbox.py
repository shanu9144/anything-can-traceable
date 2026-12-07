"""Docker sandbox for pre-verification of untrusted generated tests and code (never executed on the host)."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from ..execution import run_command
from ..pytest_report import ReportError, parse_collect_only, parse_junit_xml

SANDBOX_FLAGS = ["--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                 "--memory", "2g", "--pids-limit", "512"]


class SandboxError(RuntimeError):
    pass


@dataclass
class TestRun:
    exit_code: int | None
    status: str
    outcomes: dict[str, str]
    messages: dict[str, str]
    stdout: str
    stderr: str


def baseline_image(baseline_run: Path) -> str:
    summary = json.loads((Path(baseline_run) / "baseline" / "summary.json").read_text(encoding="utf-8"))
    tag = (summary.get("docker_image") or {}).get("tag")
    if not tag:
        raise SandboxError("Phase 0 summary has no docker image tag")
    rec = run_command(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout=60)
    if not rec.ok or rec.stdout.strip() != summary["docker_image"]["id"]:
        raise SandboxError(f"baseline image {tag} missing or differs from Phase 0 evidence; re-run baseline verify")
    return tag


class Sandbox:
    def __init__(self, image: str, timeout: int = 900, deadline: float | None = None):
        self.image, self.timeout, self.deadline = image, timeout, deadline

    def _run(self, mounts: list[tuple[Path, str, bool]], command: list[str], workdir: str | None = None):
        timeout = self.timeout
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxError("generation execution deadline reached")
            timeout = max(1, min(timeout, int(remaining)))
        args = ["docker", "run", "--rm", *SANDBOX_FLAGS]
        for host, target, readonly in mounts:
            args += ["-v", f"{Path(host).resolve()}:{target}{':ro' if readonly else ''}"]
        if workdir:
            args += ["-w", workdir]
        return run_command([*args, self.image, *command], timeout=timeout, env={
            k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT",
                                                         "DOCKER_CONFIG", "XDG_RUNTIME_DIR")})

    def network_probe(self) -> dict:
        code = ("import socket\ns=socket.socket(); s.settimeout(3)\n"
                "try:\n s.connect(('1.1.1.1', 53)); print('CONNECTED')\nexcept OSError as e:\n print('BLOCKED', e)")
        rec = self._run([], ["python", "-c", code])
        return {"sandbox": "docker run --network none", "output": rec.stdout.strip()[:200],
                "enforced": rec.ok and rec.stdout.startswith("BLOCKED")}

    def collect(self, tests_dir: Path) -> tuple[list[str], str]:
        rec = self._run([(tests_dir, "/gen/tests", True)],
                        ["python", "-m", "pytest", "-p", "no:cacheprovider", "-c", "/work/repo/pyproject.toml",
                         "--rootdir=/gen/tests", "--collect-only", "-q", "/gen/tests"], workdir="/gen/tests")
        ids, _ = parse_collect_only(rec.stdout)
        return ids, rec.stdout[-4000:] + rec.stderr[-2000:]

    def run_feature(self, tests_dir: Path, out_dir: Path, src_click: Path | None = None) -> TestRun:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir.chmod(0o777)
        mounts = [(tests_dir, "/gen/tests", True), (out_dir, "/gen/out", False)]
        if src_click is not None:
            mounts.append((src_click, "/work/repo/src/click", True))
        rec = self._run(mounts, ["python", "-m", "pytest", "-p", "no:cacheprovider", "-c", "/work/repo/pyproject.toml",
                                 "--rootdir=/gen/tests", "--basetemp=/tmp/act-gen", "-rA",
                                 "--junitxml=/gen/out/junit.xml", "-o", "junit_family=xunit2", "/gen/tests"],
                        workdir="/gen/tests")
        return self._result(rec, out_dir / "junit.xml")

    def run_regression(self, out_dir: Path, src_click: Path, test_ids: list[str] | None = None) -> TestRun:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir.chmod(0o777)
        command = ["python", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--basetemp=/tmp/act-reg",
                   "--junitxml=/gen/out/regression.xml", "-o", "junit_family=xunit2"]
        if test_ids is not None:
            if not test_ids:
                return TestRun(0, "not_run", {}, {}, "no related baseline tests", "")
            command.extend(test_ids)
        rec = self._run([(out_dir, "/gen/out", False), (src_click, "/work/repo/src/click", True)],
                        command, workdir="/work/repo")
        return self._result(rec, out_dir / "regression.xml")

    @staticmethod
    def _result(rec, junit: Path) -> TestRun:
        outcomes, messages = {}, {}
        if junit.exists():
            try:
                report = parse_junit_xml(junit)
            except ReportError:
                report = None
            for case in (report.cases if report else []):
                if case.node_id in outcomes and outcomes[case.node_id] != "passed":
                    continue
                outcomes[case.node_id] = case.outcome
                if case.message:
                    messages[case.node_id] = case.message[:500]
        return TestRun(rec.exit_code, rec.status, outcomes, messages, rec.stdout[-6000:], rec.stderr[-3000:])
