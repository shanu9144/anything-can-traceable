"""LLM configuration from the optional [llm] config section (secrets are referenced by variable name only)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import Config, ConfigError
from .client import LLMClient, LLMConfigError, LLMError, LLMSettings, StageModelRouter

_FIELDS = {"provider": str, "base_url": str, "model": str, "auth_env_var": str, "base_url_env": str,
           "model_env": str, "env_file": str, "timeout_seconds": int, "max_retries": int,
           "max_output_tokens": int, "temperature": float, "request_budget": int, "reasoning_effort": str}


@dataclass(frozen=True)
class AuditorConfig:
    enabled: bool = False
    provider: str = "ollama"
    model: str = ""
    endpoint: str = ""
    api_key_env: str = "AUDITOR_API_KEY"
    timeout: int = 300
    retry_limit: int = 1
    max_context_size: int = 12000
    require_distinct_model: bool = True
    evaluation_mode: str = "full"
    env_file: Path | None = None

    def settings(self) -> LLMSettings:
        return LLMSettings(provider=self.provider, base_url=self.endpoint, model=self.model,
                           auth_env_var=self.api_key_env, env_file=self.env_file,
                           timeout_seconds=self.timeout, max_retries=self.retry_limit,
                           max_output_tokens=1200 if self.evaluation_mode == "per_dimension" else 3000,
                           temperature=0.0, request_budget=10 * (self.retry_limit + 1))


def auditor_from_config(cfg: Config) -> AuditorConfig:
    raw = cfg.extensions.get("auditor", {})
    if not isinstance(raw, dict):
        raise ConfigError("[auditor] must be a table")
    fields = {"enabled": bool, "provider": str, "model": str, "endpoint": str, "api_key_env": str,
              "timeout": int, "retry_limit": int, "max_context_size": int,
              "require_distinct_model": bool, "evaluation_mode": str}
    kwargs = {}
    for key, value in raw.items():
        if key not in fields:
            raise ConfigError(f"unknown key 'auditor.{key}'")
        expected = fields[key]
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ConfigError(f"auditor.{key} must be {expected.__name__}")
        kwargs[key] = value
    if kwargs.get("provider", "ollama") not in ("ollama", "openai_compatible"):
        raise ConfigError("auditor.provider must be 'ollama' or 'openai_compatible'")
    if kwargs.get("evaluation_mode", "full") not in ("per_dimension", "full"):
        raise ConfigError("auditor.evaluation_mode must be 'per_dimension' or 'full'")
    if not 1 <= kwargs.get("timeout", 300) <= 24 * 3600:
        raise ConfigError("auditor.timeout must be between 1 and 86400")
    if not 0 <= kwargs.get("retry_limit", 1) <= 10:
        raise ConfigError("auditor.retry_limit must be between 0 and 10")
    if not 1000 <= kwargs.get("max_context_size", 12000) <= 1_000_000:
        raise ConfigError("auditor.max_context_size must be between 1000 and 1000000")
    llm_raw = cfg.extensions.get("llm", {})
    env_file = llm_raw.get("env_file") if isinstance(llm_raw, dict) else None
    if env_file:
        path = Path(env_file)
        env_file = path if path.is_absolute() else (cfg.config_dir / path).resolve()
    kwargs["env_file"] = env_file
    return AuditorConfig(**kwargs)


def settings_from_config(cfg: Config) -> LLMSettings:
    raw = cfg.extensions.get("llm", {})
    if not isinstance(raw, dict):
        raise ConfigError("[llm] must be a table")
    kwargs = {}
    for key, value in raw.items():
        if key not in _FIELDS:
            raise ConfigError(f"unknown key 'llm.{key}'")
        expected = _FIELDS[key]
        if expected is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, expected) or isinstance(value, bool):
            raise ConfigError(f"llm.{key} must be {expected.__name__}")
        kwargs[key] = value
    if kwargs.get("env_file"):
        path = Path(kwargs["env_file"])
        kwargs["env_file"] = path if path.is_absolute() else (cfg.config_dir / path).resolve()
    else:
        kwargs.pop("env_file", None)
    settings = LLMSettings(**kwargs)
    if not 0 <= settings.max_retries <= 10 or not 1 <= settings.request_budget <= 2000:
        raise ConfigError("llm.max_retries must be 0..10 and llm.request_budget 1..2000")
    return settings


__all__ = ["AuditorConfig", "LLMClient", "LLMConfigError", "LLMError", "LLMSettings", "StageModelRouter",
           "auditor_from_config", "settings_from_config"]
