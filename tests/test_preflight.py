from anything_can_traceable import preflight
from anything_can_traceable.preflight import BLOCKED, FAIL, check_engine_cli, check_engine_daemon, find_engine


def _which(available):
    return lambda name: f"/usr/bin/{name}" if name in available else None


def test_find_engine_auto_prefers_docker(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", _which({"docker", "podman"}))
    assert find_engine("auto") == ("docker", "/usr/bin/docker")


def test_find_engine_auto_falls_back_to_podman(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", _which({"podman"}))
    monkeypatch.setattr(preflight, "_WINDOWS_ENGINE_PATHS", {})
    assert find_engine("auto") == ("podman", "/usr/bin/podman")


def test_find_engine_explicit_preference(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", _which({"docker", "podman"}))
    assert find_engine("podman") == ("podman", "/usr/bin/podman")


def test_no_engine_fails_and_blocks_downstream(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", _which(set()))
    monkeypatch.setattr(preflight, "_WINDOWS_ENGINE_PATHS", {})
    engine = find_engine("auto")
    assert engine is None
    assert check_engine_cli(engine, "auto").status == FAIL
    assert check_engine_daemon(engine, False).status == BLOCKED
