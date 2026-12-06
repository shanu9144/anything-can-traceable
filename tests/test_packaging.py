import json
import os

import pytest

from anything_can_traceable.packaging import (BaselineInfo, BuildError, Resources, TaskSpec, build_package,
                                              copy_package, package_snapshot, validate_package)
from anything_can_traceable.verification import is_verdict_current

SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
P2P = ("tests/test_basic.py::test_x", "tests/test_basic.py::test_y")
PATCH = """diff --git a/src/click/utils.py b/src/click/utils.py
--- a/src/click/utils.py
+++ b/src/click/utils.py
@@ -1,1 +1,2 @@
 import os
+def brand_new_helper_function(): return 'something distinctive'
"""


def baseline(**kw):
    data = dict(repository_url="https://github.com/pallets/click", base_commit=SHA, release_tag="8.5.1",
                license="BSD-3-Clause", base_image="python@sha256:" + "a" * 64,
                test_requirements="pytest==9.0.2 --hash=sha256:" + "b" * 64 + "\n", run_id="run-1",
                passed_test_ids=P2P, collected_test_ids=P2P + ("tests/test_basic.py::test_skipped",))
    data.update(kw)
    return BaselineInfo(**data)


def spec(**kw):
    data = dict(task_id="unit-task-001", title="Unit task", requirement="Add a helper.\n",
                reference_patch=PATCH, feature_test_files={"test_feature.py": "def test_a():\n    assert 1\n"},
                fail_to_pass=("test_feature.py::test_a",), pass_to_pass=P2P, resources=Resources())
    data.update(kw)
    return TaskSpec(**data)


@pytest.fixture
def pkg(tmp_path):
    return build_package(spec(), baseline(), tmp_path)


def test_built_package_validates(pkg):
    report = validate_package(pkg, set(baseline().collected_test_ids), set(P2P))
    assert report.ok(), report.issues
    assert report.patch_paths == ["src/click/utils.py"]
    assert json.loads((pkg / "tests/act_meta.json").read_text())["base_commit"] == SHA
    assert b"\r\n" not in (pkg / "tests/verifier.py").read_bytes()
    dockerfile = (pkg / "environment/Dockerfile").read_text()
    assert SHA in dockerfile and "@sha256:" in dockerfile and "@@" not in dockerfile


def test_builder_refuses_overwrite(tmp_path, pkg):
    with pytest.raises(BuildError):
        build_package(spec(), baseline(), tmp_path)


@pytest.mark.parametrize("kw", [{"fail_to_pass": ()}, {"pass_to_pass": ()}, {"reference_patch": " "},
                                {"feature_test_files": {"verifier.py": "x"}},
                                {"feature_test_files": {"../evil.py": "x"}}])
def test_builder_rejects_invalid_inputs(tmp_path, kw):
    with pytest.raises(BuildError):
        build_package(spec(**kw), baseline(), tmp_path)


def test_baseline_requires_full_sha_and_pinned_image():
    with pytest.raises(ValueError):
        baseline(base_commit="abc123")
    with pytest.raises(ValueError):
        baseline(base_image="python:3.14-slim")


def _edit_toml(pkg, old, new):
    path = pkg / "task.toml"
    path.write_text(path.read_text().replace(old, new))


def test_missing_mandatory_file(pkg):
    (pkg / "tests/pass_to_pass.json").unlink()
    report = validate_package(pkg)
    assert not report.ok("structure")


def test_invalid_baseline_sha(pkg):
    _edit_toml(pkg, SHA, "deadbeef")
    report = validate_package(pkg)
    assert any("base_commit" in m for m in report.issues["metadata"])


def test_bug_fix_category_rejected(pkg):
    _edit_toml(pkg, 'category = "feature"', 'category = "bugfix"')
    assert not validate_package(pkg).ok("metadata")


def test_unknown_harbor_field_rejected(pkg):
    _edit_toml(pkg, "[agent]", "[agent]\ninvented_field = 1")
    report = validate_package(pkg)
    assert any("invented_field" in m for m in report.issues["harbor_config"])


def test_harbor_rejects_invalid_value(pkg):
    _edit_toml(pkg, 'network_mode = "no-network"', 'network_mode = "sometimes"')
    assert not validate_package(pkg).ok("harbor_config")


def _write_ids(pkg, name, ids):
    (pkg / "tests" / name).write_text(json.dumps(ids))


def test_duplicate_ids(pkg):
    _write_ids(pkg, "pass_to_pass.json", [P2P[0], P2P[0]])
    assert any("duplicate" in m for m in validate_package(pkg).issues["inventory"])


def test_overlapping_lists(pkg):
    _write_ids(pkg, "pass_to_pass.json", list(P2P) + ["test_feature.py::test_a"])
    assert any("overlap" in m for m in validate_package(pkg).issues["inventory"])


def test_empty_inventory(pkg):
    _write_ids(pkg, "fail_to_pass.json", [])
    assert any("empty" in m for m in validate_package(pkg).issues["inventory"])


@pytest.mark.parametrize("ids", [["no_separator"], ["/abs/test.py::t"], ["../x.py::t"], "notalist"])
def test_invalid_ids(pkg, ids):
    _write_ids(pkg, "fail_to_pass.json", ids)
    assert not validate_package(pkg).ok("inventory")


def test_f2p_must_reference_existing_file(pkg):
    _write_ids(pkg, "fail_to_pass.json", ["test_other.py::test_a"])
    assert not validate_package(pkg).ok("inventory")


def test_p2p_cross_checked_against_baseline(pkg):
    _write_ids(pkg, "pass_to_pass.json", ["tests/test_basic.py::test_skipped", "tests/test_basic.py::test_new"])
    report = validate_package(pkg, set(baseline().collected_test_ids), set(P2P))
    messages = " ".join(report.issues["inventory"])
    assert "not collected at baseline" in messages and "did not pass at baseline" in messages


def test_protected_path_in_patch(pkg):
    (pkg / "solution/feature.patch").write_text(PATCH.replace("src/click/utils.py", "tests/conftest.py"))
    assert not validate_package(pkg).ok("protected_paths")


def test_credentials_detected(pkg):
    (pkg / "instruction.md").write_text("Use OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx to call.\n")
    assert not validate_package(pkg).ok("credentials")


def test_solution_leak_in_environment(pkg):
    path = pkg / "environment/Dockerfile"
    path.write_text(path.read_text() + "COPY feature.patch /tmp/\n")
    assert not validate_package(pkg).ok("isolation")


def test_patch_content_leak_in_instruction(pkg):
    (pkg / "instruction.md").write_text("Write def brand_new_helper_function(): return 'something distinctive'\n")
    assert not validate_package(pkg).ok("isolation")


@pytest.mark.parametrize("line, is_interface", [
    ("pattern: str | re.Pattern[str],", True),
    ("force_posix: bool = False,", True),
    ("def get_app_dir(app_name: str, create: bool = False) -> str:", True),
    ("*args: t.Any, **kwargs: t.Any", True),
    ("def helper(): return 'something distinctive'", False),
    (") -> 'click.Context':", True),
    ("return re.compile(value).fullmatch(text) is not None", False),
    ("os.makedirs(path, exist_ok=True)  # create the dir", False),
])
def test_interface_lines_are_not_treated_as_leaks(line, is_interface):
    from anything_can_traceable.packaging.integrity import patch_added_lines
    patch = "diff --git a/x b/x\n+++ b/x\n+" + line + "\n"
    assert (patch_added_lines(patch, min_len=1) == []) == is_interface


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_symlink_rejected(pkg, tmp_path):
    (pkg / "tests/link.py").symlink_to(tmp_path)
    assert not validate_package(pkg).ok("structure")


def test_snapshot_detects_modification_and_invalidates_verdict(pkg, tmp_path):
    before = package_snapshot(pkg)
    verdict = tmp_path / "verdict.json"
    verdict.write_text(json.dumps({"package_digest": before["digest"]}))
    assert is_verdict_current(pkg, verdict)
    (pkg / "tests/test_feature.py").write_text("def test_a():\n    assert 0\n")
    assert package_snapshot(pkg)["digest"] != before["digest"]
    assert not is_verdict_current(pkg, verdict)


def test_copy_package_is_identical_and_refuses_reuse(pkg, tmp_path):
    dest_root = tmp_path / "frozen"
    copy = copy_package(pkg, dest_root)
    assert package_snapshot(copy)["digest"] == package_snapshot(pkg)["digest"]
    with pytest.raises(BuildError):
        copy_package(pkg, dest_root)
