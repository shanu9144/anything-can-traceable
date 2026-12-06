"""Adapter around the real `harbor run` CLI (Harbor 0.25.x)."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..execution import ExecutionRecord, run_command

AGENTS = ("nop", "oracle")
# Host variables Harbor and the docker CLI need; nothing credential-bearing is forwarded.
_ENV_KEEP = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
             "XDG_CACHE_HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
             "DOCKER_TLS_VERIFY", "SYSTEMROOT", "VIRTUAL_ENV")

ENV_OK = "ok"
ENV_HARBOR_FAILED = "harbor_command_failed"
ENV_NO_TRIAL = "no_trial_result"
ENV_TRIAL_EXCEPTION = "trial_exception"
ENV_NULL_REWARD = "null_reward"
ENV_VERIFIER_INFRA = "verifier_infrastructure_error"


@dataclass
class HarborExecution:
    agent: str
    task_dir: str
    jobs_dir: str
    job_name: str
    command: ExecutionRecord
    trial_dir: str | None = None
    trial_result: dict | None = None
    reward: float | None = None
    environment_status: str = ENV_NO_TRIAL
    environment_errors: list[str] = field(default_factory=list)

    @property
    def environment_ok(self) -> bool:
        return self.environment_status == ENV_OK

    def to_json(self) -> dict:
        data = asdict(self)
        data["command"] = self.command.to_json()
        data["trial_result_summary"] = _summarize(self.trial_result)
        data.pop("trial_result")
        return data


def _summarize(result: dict | None) -> dict | None:
    if not result:
        return None
    return {k: result.get(k) for k in ("task_name", "trial_name", "task_checksum", "started_at", "finished_at",
                                        "verifier_result", "exception_info")}


def harbor_executable() -> str | None:
    found = shutil.which("harbor")
    if found:
        return found
    candidate = Path(sys.executable).with_name("harbor")
    return str(candidate) if candidate.exists() else None


def harbor_command(task_dir: Path, agent: str, jobs_dir: Path, job_name: str, keep_environment: bool) -> list[str]:
    exe = harbor_executable() or "harbor"
    return [exe, "run", "-p", str(task_dir), "-a", agent, "-k", "1", "-o", str(jobs_dir),
            "--job-name", job_name, "--no-delete" if keep_environment else "--delete", "-y"]


def find_trial(job_dir: Path) -> tuple[Path | None, dict | None]:
    """Locate the single trial's result.json (trial results carry 'trial_name')."""
    found = []
    for path in sorted(Path(job_dir).glob("*/result.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "trial_name" in data:
            found.append((path.parent, data))
    if len(found) != 1:
        return None, None
    return found[0]


def extract_reward(trial_result: dict) -> float | None:
    verifier = trial_result.get("verifier_result") or {}
    rewards = verifier.get("rewards")
    if not isinstance(rewards, dict) or "reward" not in rewards:
        return None
    value = rewards["reward"]
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def classify(execution: HarborExecution) -> None:
    errors = []
    status = ENV_OK
    if not execution.command.ok:
        status = ENV_HARBOR_FAILED
        errors.append(f"harbor exited with status={execution.command.status} code={execution.command.exit_code}: "
                      f"{execution.command.error or execution.command.stderr[-1000:]}")
    if execution.trial_result is None:
        status = ENV_NO_TRIAL if status == ENV_OK else status
        errors.append("no single trial result.json found in the Harbor job directory")
    else:
        exc = execution.trial_result.get("exception_info")
        if exc:
            status = ENV_TRIAL_EXCEPTION if status == ENV_OK else status
            errors.append(f"trial exception {exc.get('exception_type')}: {str(exc.get('exception_message'))[:500]}")
        if execution.reward is None:
            status = ENV_NULL_REWARD if status == ENV_OK else status
            errors.append("Harbor recorded no numeric reward (null reward)")
        summary = Path(execution.trial_dir or "") / "verifier" / "verifier-summary.json"
        if summary.exists():
            try:
                if json.loads(summary.read_text(encoding="utf-8")).get("status") != "ok":
                    status = ENV_VERIFIER_INFRA if status == ENV_OK else status
                    errors.append("in-container verifier reported an infrastructure error")
            except (OSError, ValueError):
                errors.append("verifier-summary.json is malformed")
                status = ENV_VERIFIER_INFRA if status == ENV_OK else status
    execution.environment_status, execution.environment_errors = status, errors


def run_harbor(task_dir: Path, agent: str, jobs_dir: Path, job_name: str, timeout: int,
               keep_environment: bool = True) -> HarborExecution:
    if agent not in AGENTS:
        raise ValueError(f"agent must be one of {AGENTS}")
    jobs_dir = Path(jobs_dir)
    if (jobs_dir / job_name).exists():
        raise FileExistsError(f"refusing to reuse existing Harbor job directory {jobs_dir / job_name}")
    jobs_dir.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEEP}
    env["NO_COLOR"] = "1"
    record = run_command(harbor_command(task_dir, agent, jobs_dir, job_name, keep_environment),
                         timeout=timeout, env=env)
    execution = HarborExecution(agent=agent, task_dir=str(task_dir), jobs_dir=str(jobs_dir),
                                job_name=job_name, command=record)
    trial_dir, result = find_trial(jobs_dir / job_name)
    if trial_dir is not None:
        execution.trial_dir, execution.trial_result = str(trial_dir), result
        execution.reward = extract_reward(result)
    classify(execution)
    return execution
