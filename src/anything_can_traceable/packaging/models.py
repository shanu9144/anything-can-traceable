"""Structured inputs for building a Harbor task package."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import is_full_sha

TASK_ID_RE = r"^[a-z0-9][a-z0-9-]{2,63}$"


@dataclass(frozen=True)
class BaselineInfo:
    repository_url: str
    base_commit: str
    release_tag: str | None
    license: str
    base_image: str
    test_requirements: str
    run_id: str
    passed_test_ids: tuple[str, ...]
    collected_test_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not is_full_sha(self.base_commit):
            raise ValueError(f"base_commit is not a full SHA: {self.base_commit!r}")
        if "@sha256:" not in self.base_image:
            raise ValueError("base_image must be pinned by digest")


@dataclass(frozen=True)
class Resources:
    cpus: int = 2
    memory_mb: int = 4096
    build_timeout_sec: float = 1800.0
    agent_timeout_sec: float = 1800.0
    verifier_timeout_sec: float = 1200.0
    pytest_timeout_sec: int = 900


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    title: str
    requirement: str
    reference_patch: str
    feature_test_files: dict[str, str]
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    resources: Resources = field(default_factory=Resources)
    development_fixture: bool = False
