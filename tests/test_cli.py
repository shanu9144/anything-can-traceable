from anything_can_traceable import cli
from anything_can_traceable.evidence import write_manifest


def test_evidence_verify_cli(tmp_path, capsys):
    (tmp_path / "x.txt").write_text("x", encoding="utf-8")
    write_manifest(tmp_path)
    assert cli.main(["evidence", "verify", "--run", str(tmp_path)]) == 0
    (tmp_path / "x.txt").write_text("y", encoding="utf-8")
    assert cli.main(["evidence", "verify", "--run", str(tmp_path)]) == 1


def test_baseline_verify_bad_config(tmp_path):
    assert cli.main(["baseline", "verify", "--config", str(tmp_path / "missing.toml")]) == 2


def test_usage_error():
    assert cli.main(["nonsense"]) == 2
