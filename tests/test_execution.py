import sys

import pytest

from anything_can_traceable.execution import (
    REDACTED,
    STATUS_ENV_ERROR,
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    STATUS_TIMEOUT,
    redact,
    redact_args,
    run_command,
    secrets_from_env,
)

PY = sys.executable


def test_success_captures_output_and_exit_code(tmp_path):
    rec = run_command([PY, "-c", "import os,sys; print(os.getcwd()); print('err', file=sys.stderr)"],
                      cwd=tmp_path, timeout=30, secrets=[])
    assert rec.status == STATUS_SUCCEEDED and rec.ok
    assert rec.exit_code == 0
    assert str(tmp_path) in rec.stdout
    assert "err" in rec.stderr
    assert rec.duration_seconds >= 0
    assert rec.started_at <= rec.finished_at


def test_nonzero_exit_is_command_failure():
    rec = run_command([PY, "-c", "import sys; sys.exit(7)"], timeout=30, secrets=[])
    assert rec.status == STATUS_FAILED
    assert rec.exit_code == 7
    assert not rec.ok


def test_missing_executable_is_environment_error():
    rec = run_command(["definitely-not-a-real-binary-xyz"], timeout=5, secrets=[])
    assert rec.status == STATUS_ENV_ERROR
    assert rec.exit_code is None
    assert "not found" in rec.error


def test_bad_cwd_is_environment_error(tmp_path):
    rec = run_command([PY, "-c", "pass"], cwd=tmp_path / "missing", timeout=5, secrets=[])
    assert rec.status == STATUS_ENV_ERROR


def test_timeout():
    rec = run_command([PY, "-c", "import time; print('start', flush=True); time.sleep(30)"], timeout=1, secrets=[])
    assert rec.status == STATUS_TIMEOUT
    assert rec.exit_code is None
    assert rec.duration_seconds < 20


def test_shell_strings_rejected():
    with pytest.raises(ValueError):
        run_command("echo hi")
    with pytest.raises(ValueError):
        run_command([])


def test_args_are_not_shell_interpreted(tmp_path):
    marker = tmp_path / "pwned"
    rec = run_command([PY, "-c", "import sys; print(sys.argv[1])", f"x; touch {marker}"], timeout=30, secrets=[])
    assert rec.ok
    assert not marker.exists()


def test_redaction_in_output_and_args():
    secret = "s3cr3t-value-123"
    env = {"MY_API_KEY": secret, "PATH": "/bin"}
    rec = run_command([PY, "-c", "import os; print(os.environ['MY_API_KEY'])", "--token", "abc"],
                      env={**env, "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}, timeout=30)
    assert secret not in rec.stdout
    assert REDACTED in rec.stdout
    assert rec.args[-1] == REDACTED
    assert rec.to_json()["stdout_bytes"] > 0


@pytest.mark.parametrize("text", [
    "OPENAI_API_KEY=abcd1234efgh",
    "--api-key=abcd1234efgh",
    "https://user:pa55word@github.com/x.git",
    "token sk-abcdefghijklmnopqrstuv",
    "ghp_abcdefghijklmnopqrstuvwxyz0123",
])
def test_redact_patterns(text):
    out = redact(text)
    assert REDACTED in out
    assert "abcd1234efgh" not in out and "pa55word" not in out


def test_redaction_keeps_ordinary_test_logs_intact():
    line = "tests/test_termui.py::test_password_prompt PASSED"
    assert redact(line) == line


def test_secrets_from_env_filters_by_name():
    found = secrets_from_env({"GITHUB_TOKEN": "abcdef", "HOME": "/home/x", "DB_PASSWORD": "x"})
    assert found == ["abcdef"]


def test_redaction_of_generated_secrets(fake):
    secrets = [fake.password(length=24), fake.sha256(), fake.uuid4()]
    text = "\n".join(f"{fake.sentence()} {s} {fake.url()}" for s in secrets)
    out = redact(text, secrets)
    assert all(s not in out for s in secrets)
    assert out.count(REDACTED) >= len(secrets)


def test_redaction_leaves_generated_prose_untouched(fake):
    prose = fake.paragraph(nb_sentences=8)
    assert redact(prose) == prose


def test_redact_args_equals_form():
    assert redact_args(["--token=abc12345"]) == [f"--token={REDACTED}"]
