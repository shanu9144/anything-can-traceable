import json
import os

import pytest

from anything_can_traceable.evidence import (
    MANIFEST_NAME,
    EvidencePathError,
    RunRecorder,
    build_manifest,
    safe_relpath,
    sha256_file,
    verify_manifest,
    write_manifest,
)


@pytest.fixture
def run_dir(tmp_path):
    root = tmp_path / "run"
    (root / "baseline").mkdir(parents=True)
    (root / "a.json").write_text('{"x": 1}\n', encoding="utf-8")
    (root / "baseline" / "log.txt").write_text("hello\n", encoding="utf-8")
    write_manifest(root)
    return root


def test_sha256_known_value(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"abc")
    assert sha256_file(p) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_manifest_excludes_itself(run_dir):
    manifest = json.loads((run_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    paths = [f["path"] for f in manifest["files"]]
    assert paths == ["a.json", "baseline/log.txt"]
    assert MANIFEST_NAME not in paths
    assert all(f["size"] > 0 and len(f["sha256"]) == 64 for f in manifest["files"])


def test_verify_ok(run_dir):
    result = verify_manifest(run_dir)
    assert result.ok and result.checked == 2


def test_detects_missing(run_dir):
    (run_dir / "baseline" / "log.txt").unlink()
    result = verify_manifest(run_dir)
    assert not result.ok and result.missing == ["baseline/log.txt"]


def test_detects_modified_same_size(run_dir):
    (run_dir / "baseline" / "log.txt").write_text("HELLO\n", encoding="utf-8")
    result = verify_manifest(run_dir)
    assert not result.ok and result.modified == ["baseline/log.txt"]


def test_detects_unexpected_file(run_dir):
    (run_dir / "injected.txt").write_text("x", encoding="utf-8")
    result = verify_manifest(run_dir)
    assert not result.ok and result.unexpected == ["injected.txt"]


def test_missing_manifest(tmp_path):
    result = verify_manifest(tmp_path)
    assert not result.ok and result.invalid


def test_empty_manifest_not_ok(tmp_path):
    write_manifest(tmp_path)
    assert not verify_manifest(tmp_path).ok


@pytest.mark.parametrize("bad", ["../x", "a/../../x", "/etc/passwd", "C:/Windows/x", "C:x", "", "a//b",
                                 "..\\x", "a\x00b"])
def test_safe_relpath_rejects(tmp_path, bad):
    with pytest.raises(EvidencePathError):
        safe_relpath(tmp_path, bad)


def test_safe_relpath_accepts_nested(tmp_path):
    assert safe_relpath(tmp_path, "baseline/x.json") == (tmp_path / "baseline" / "x.json").resolve()


def test_manifest_with_traversal_entry_is_invalid(run_dir):
    manifest = json.loads((run_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["files"].append({"path": "../outside.txt", "size": 1, "sha256": "0" * 64})
    (run_dir / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    result = verify_manifest(run_dir)
    assert not result.ok and result.invalid


def test_manifest_listing_itself_is_invalid(run_dir):
    manifest = json.loads((run_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["files"].append({"path": MANIFEST_NAME, "size": 1, "sha256": "0" * 64})
    (run_dir / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_manifest(run_dir).invalid


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_symlink_rejected(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(EvidencePathError):
        build_manifest(tmp_path)


def test_recorder_unique_dirs_events_and_freeze(tmp_path):
    a, b = RunRecorder(tmp_path), RunRecorder(tmp_path)
    assert a.root != b.root
    a.write_json("baseline/summary.json", {"ok": True})
    a.event("hello", n=1)
    with pytest.raises(EvidencePathError):
        a.write_text("../escape.txt", "x")
    a.finalize()
    events = [json.loads(line) for line in (a.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in events] == ["hello", "run_finalized"]
    assert verify_manifest(a.root).ok
    with pytest.raises(RuntimeError):
        a.write_text("late.txt", "x")


def test_recorder_refuses_existing_run_id(tmp_path):
    RunRecorder(tmp_path, run_id="fixed")
    with pytest.raises(FileExistsError):
        RunRecorder(tmp_path, run_id="fixed")


def test_manifest_roundtrip_with_generated_tree(tmp_path, fake):
    files = {}
    for _ in range(25):
        rel = "/".join([*fake.words(nb=fake.random_int(0, 3), unique=True), fake.file_name()])
        files[rel] = fake.binary(length=fake.random_int(0, 4096))
    for rel, data in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    write_manifest(tmp_path)
    assert verify_manifest(tmp_path).ok

    victim = sorted(files)[fake.random_int(0, len(files) - 1)]
    data = bytearray((tmp_path / victim).read_bytes() or b"\x00")
    data[0] ^= 0xFF
    (tmp_path / victim).write_bytes(bytes(data))
    result = verify_manifest(tmp_path)
    assert not result.ok and result.modified == [victim]
