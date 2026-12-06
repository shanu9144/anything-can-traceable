from pathlib import Path

import pytest

from anything_can_traceable.config import (
    Config,
    ConfigError,
    config_from_dict,
    harbor_version_allowed,
    is_full_sha,
    load_config,
)

SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def test_defaults_are_valid():
    cfg = Config()
    assert cfg.task_count == 5
    assert cfg.harbor_version_spec == "==0.25.*"


def test_example_config_loads(tmp_path):
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    cfg = load_config(example)
    assert cfg.release_tag is None and cfg.baseline_sha is None
    assert cfg.repository_path.is_absolute()
    assert cfg.task_count == 5


def test_relative_paths_resolve_against_config_dir(tmp_path):
    cfg = config_from_dict({"repository": {"path": "repo"}, "output": {"runs_dir": "out"}}, tmp_path)
    assert cfg.repository_path == (tmp_path / "repo").resolve()
    assert cfg.runs_dir == (tmp_path / "out").resolve()


@pytest.mark.parametrize("data, fragment", [
    ({"repository": {"baseline_sha": "abc123"}}, "baseline_sha"),
    ({"repository": {"baseline_sha": SHA.upper()}}, "baseline_sha"),
    ({"repository": {"url": "git@github.com:pallets/click.git"}}, "repository.url"),
    ({"harbor": {"version_spec": ">=0.24"}}, "0.25.x"),
    ({"harbor": {"version_spec": "==0.26.*"}}, "0.25.x"),
    ({"harbor": {"version_spec": "not a spec"}}, "version_spec"),
    ({"execution": {"timeout_seconds": 0}}, "timeout_seconds"),
    ({"factory": {"task_count": 0}}, "task_count"),
    ({"container": {"python_image": "Bad Image!"}}, "python_image"),
    ({"container": {"engine": "lxc"}}, "engine"),
    ({"repository": {"unknown": 1}}, "unknown key"),
    ({"llm": {"api_key": "sk-live-123"}}, "credential"),
])
def test_invalid_config_rejected(tmp_path, data, fragment):
    with pytest.raises(ConfigError, match=fragment):
        config_from_dict(data, tmp_path)


def test_unknown_sections_preserved_for_future_phases(tmp_path):
    cfg = config_from_dict({"generation": {"model": "x"}}, tmp_path)
    assert cfg.extensions == {"generation": {"model": "x"}}


@pytest.mark.parametrize("key", ["token", "github_token", "access_token", "auth-token", "api_key", "client_secret"])
def test_credential_keys_rejected(tmp_path, key):
    with pytest.raises(ConfigError, match="credential"):
        config_from_dict({"llm": {key: "x"}}, tmp_path)


def test_token_count_settings_allowed(tmp_path):
    cfg = config_from_dict({"llm": {"max_output_tokens": 8000, "auth_env_var": "LLM_API_KEY"}}, tmp_path)
    assert cfg.extensions["llm"]["max_output_tokens"] == 8000


def test_invalid_toml(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[repository\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(p)


@pytest.mark.parametrize("version, ok", [
    ("0.25.0", True), ("0.25.7", True), ("0.24.9", False), ("0.26.0", False),
    ("0.25.1rc1", False), ("garbage", False),
])
def test_harbor_version_range(version, ok):
    assert harbor_version_allowed(version) is ok


@pytest.mark.parametrize("value, ok", [
    (SHA, True), (SHA[:12], False), (SHA + "0", False), ("g" * 40, False), (SHA.upper(), False), ("", False),
])
def test_git_sha_validation(value, ok):
    assert is_full_sha(value) is ok
