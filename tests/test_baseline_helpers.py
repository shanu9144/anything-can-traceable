import pytest

from anything_can_traceable.baseline import (
    BaselineError,
    default_test_command,
    pinned_requirements_from_uv_lock,
    select_python_version,
    select_stable_tag,
)

LOCK = '''
version = 1
[[package]]
name = "click"
version = "9.0.0"
source = { editable = "." }
[package.dev-dependencies]
tests = [{ name = "pytest" }]

[[package]]
name = "pytest"
version = "9.0.2"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "pluggy" },
    { name = "tomli", marker = "python_full_version < '3.11'" },
]
sdist = { url = "u", hash = "sha256:aa" }
wheels = [{ url = "u", hash = "sha256:bb" }]

[[package]]
name = "pluggy"
version = "1.6.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "u", hash = "sha256:cc" }]

[[package]]
name = "tomli"
version = "2.3.0"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "u", hash = "sha256:dd" }]
'''


def test_select_stable_tag_ignores_prereleases():
    tags = ["8.1.8", "8.5.1", "8.5.0", "9.0.0rc1", "9.0.0.dev0", "8.10.0a1", "v8.2.0", "release-x", "8.4.2"]
    assert select_stable_tag(tags) == "8.5.1"


def test_select_stable_tag_numeric_ordering():
    assert select_stable_tag(["8.9.0", "8.10.0"]) == "8.10.0"


def test_select_stable_tag_none():
    with pytest.raises(BaselineError):
        select_stable_tag(["1.0rc1", "foo"])


def test_select_python_version():
    pyproject = {"project": {"requires-python": ">=3.10"},
                 "tool": {"tox": {"env_list": ["py3.14", "py3.13", "py3.14t", "pypy3.11", "style"]}}}
    assert select_python_version(pyproject) == "3.14"


def test_select_python_version_respects_requires_python():
    pyproject = {"project": {"requires-python": "<3.13"}, "tool": {"tox": {"env_list": ["py3.14", "py3.12"]}}}
    assert select_python_version(pyproject) == "3.12"


def test_pinned_requirements_closure_with_markers_and_hashes():
    lines = pinned_requirements_from_uv_lock(LOCK, "click", "tests")
    assert lines[0].startswith("pluggy==1.6.0 \\\n    --hash=sha256:cc")
    assert lines[1].startswith("pytest==9.0.2 \\") and "sha256:aa" in lines[1] and "sha256:bb" in lines[1]
    assert lines[2].startswith("tomli==2.3.0 ; (python_full_version < '3.11')")


def test_pinned_requirements_missing_group():
    with pytest.raises(BaselineError):
        pinned_requirements_from_uv_lock(LOCK, "click", "nope")


def test_default_test_command_strips_tox_placeholders():
    pyproject = {"tool": {"tox": {"env_run_base": {"commands": [[
        "pytest", "-v", "--tb=short", "--basetemp={env_tmp_dir}", {"replace": "posargs"}]]}}}}
    assert default_test_command(pyproject) == ["pytest", "-v", "--tb=short"]
