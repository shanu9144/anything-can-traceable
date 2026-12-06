"""Validated configuration model loaded from TOML."""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?(@sha256:[0-9a-f]{64})?$")
# Credential-bearing key names; token *counts* such as max_output_tokens are not credentials.
SECRET_KEY_RE = re.compile(r"(api[_-]?key|(^|_)token$|access[_-]?token|auth[_-]?token|secret|password|credential)",
                           re.IGNORECASE)
REQUIRED_HARBOR_SPEC = "==0.25.*"


class ConfigError(ValueError):
    pass


def is_full_sha(value: str) -> bool:
    return bool(SHA_RE.match(value))


def harbor_version_allowed(version: str, spec: str = REQUIRED_HARBOR_SPEC) -> bool:
    try:
        return SpecifierSet(spec).contains(Version(version), prereleases=False)
    except (InvalidVersion, InvalidSpecifier):
        return False


@dataclass(frozen=True)
class Config:
    repository_url: str = "https://github.com/pallets/click.git"
    repository_path: Path = Path("repositories/click")
    release_tag: str | None = None
    baseline_sha: str | None = None
    runs_dir: Path = Path("runs")
    python_image: str = "auto"
    container_engine: str = "auto"
    harbor_version_spec: str = REQUIRED_HARBOR_SPEC
    timeout_seconds: int = 1800
    task_count: int = 5
    baseline_run: Path | None = None
    harbor_timeout_seconds: int = 3600
    keep_environments: bool = True
    intelligence_cache_dir: Path = Path("cache/intelligence")
    capabilities_file: Path | None = None
    upstream_enabled: bool = True
    upstream_ref: str = "main"
    max_context_chars: int = 12000
    config_dir: Path = Path(".")
    # Sections not understood by this phase are preserved for later phases.
    extensions: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        errors: list[str] = []
        if not self.repository_url.startswith(("https://", "file://")) and not Path(self.repository_url).is_absolute():
            errors.append("repository.url must be an https:// or file:// URL or absolute path")
        if self.baseline_sha is not None and not is_full_sha(self.baseline_sha):
            errors.append("repository.baseline_sha must be a full 40-character lowercase hex SHA")
        if self.release_tag is not None and not re.match(r"^[A-Za-z0-9._/-]+$", self.release_tag):
            errors.append("repository.release_tag contains invalid characters")
        if self.python_image != "auto" and not IMAGE_RE.match(self.python_image):
            errors.append("container.python_image is not a valid image reference")
        if self.container_engine not in ("auto", "docker", "podman"):
            errors.append("container.engine must be 'auto', 'docker' or 'podman'")
        try:
            spec = SpecifierSet(self.harbor_version_spec)
        except InvalidSpecifier:
            errors.append("harbor.version_spec is not a valid version specifier")
        else:
            if not any(Version("0.25." + str(p)) in spec for p in range(0, 100)) or Version("0.26.0") in spec \
                    or Version("0.24.99") in spec:
                errors.append("harbor.version_spec must restrict Harbor to 0.25.x")
        if not isinstance(self.timeout_seconds, int) or not 1 <= self.timeout_seconds <= 24 * 3600:
            errors.append("execution.timeout_seconds must be an integer between 1 and 86400")
        if not isinstance(self.task_count, int) or not 1 <= self.task_count <= 100:
            errors.append("factory.task_count must be an integer between 1 and 100")
        if not isinstance(self.harbor_timeout_seconds, int) or not 60 <= self.harbor_timeout_seconds <= 24 * 3600:
            errors.append("verification.harbor_timeout_seconds must be an integer between 60 and 86400")
        if not isinstance(self.keep_environments, bool):
            errors.append("verification.keep_environments must be a boolean")
        if not isinstance(self.upstream_enabled, bool):
            errors.append("intelligence.upstream_enabled must be a boolean")
        if not isinstance(self.upstream_ref, str) or not re.match(r"^[A-Za-z0-9._/-]+$", self.upstream_ref) \
                or ".." in self.upstream_ref:
            errors.append("intelligence.upstream_ref contains invalid characters")
        if not isinstance(self.max_context_chars, int) or not 1000 <= self.max_context_chars <= 1_000_000:
            errors.append("intelligence.max_context_chars must be an integer between 1000 and 1000000")
        if errors:
            raise ConfigError("; ".join(errors))

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["repository_path"] = str(self.repository_path)
        data["runs_dir"] = str(self.runs_dir)
        data["baseline_run"] = str(self.baseline_run) if self.baseline_run else None
        data["intelligence_cache_dir"] = str(self.intelligence_cache_dir)
        data["capabilities_file"] = str(self.capabilities_file) if self.capabilities_file else None
        data["config_dir"] = str(self.config_dir)
        return data


_KNOWN = {
    "repository": {"url": "repository_url", "path": "repository_path", "release_tag": "release_tag",
                   "baseline_sha": "baseline_sha"},
    "output": {"runs_dir": "runs_dir"},
    "container": {"engine": "container_engine", "python_image": "python_image"},
    "harbor": {"version_spec": "harbor_version_spec"},
    "execution": {"timeout_seconds": "timeout_seconds"},
    "factory": {"task_count": "task_count"},
    "verification": {"baseline_run": "baseline_run", "harbor_timeout_seconds": "harbor_timeout_seconds",
                     "keep_environments": "keep_environments"},
    "intelligence": {"cache_dir": "intelligence_cache_dir", "capabilities_file": "capabilities_file",
                     "upstream_enabled": "upstream_enabled", "upstream_ref": "upstream_ref",
                     "max_context_chars": "max_context_chars"},
}


def _reject_secrets(data: Any, prefix: str = "") -> None:
    if isinstance(data, dict):
        for key, value in data.items():
            # Environment variable names are references to secrets, not secret values.
            env_reference = str(key).lower().endswith(("_env", "_env_var"))
            if SECRET_KEY_RE.search(str(key)) and not env_reference and value not in ("", None):
                raise ConfigError(f"credential-like key '{prefix}{key}' must not be stored in config; use environment")
            _reject_secrets(value, f"{prefix}{key}.")


def config_from_dict(data: dict[str, Any], base_dir: Path) -> Config:
    _reject_secrets(data)
    kwargs: dict[str, Any] = {}
    extensions: dict[str, Any] = {}
    for section, values in data.items():
        if section not in _KNOWN:
            extensions[section] = values
            continue
        if not isinstance(values, dict):
            raise ConfigError(f"[{section}] must be a table")
        for key, value in values.items():
            if key not in _KNOWN[section]:
                raise ConfigError(f"unknown key '{section}.{key}'")
            kwargs[_KNOWN[section][key]] = value
    for opt in ("release_tag", "baseline_sha", "baseline_run", "capabilities_file"):
        if kwargs.get(opt) == "":
            kwargs[opt] = None
    for p in ("repository_path", "runs_dir", "baseline_run", "intelligence_cache_dir", "capabilities_file"):
        if kwargs.get(p) is not None:
            if not isinstance(kwargs[p], str) or not kwargs[p]:
                raise ConfigError(f"{p} must be a non-empty string")
            path = Path(kwargs[p])
            kwargs[p] = path if path.is_absolute() else (base_dir / path).resolve()
    for p, default in (("repository_path", Config.repository_path), ("runs_dir", Config.runs_dir),
                       ("intelligence_cache_dir", Config.intelligence_cache_dir)):
        kwargs.setdefault(p, (base_dir / default).resolve())
    try:
        return Config(**kwargs, extensions=extensions, config_dir=Path(base_dir).resolve())
    except TypeError as exc:
        raise ConfigError(str(exc)) from exc


def load_config(path: Path) -> Config:
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    return config_from_dict(data, path.resolve().parent)
