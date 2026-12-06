"""Command execution with timeouts, redaction and machine-readable records."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

REDACTED = "***REDACTED***"
_SECRET_NAME_RE = re.compile(r"(api[_-]?key|token|secret|password|passwd|credential|auth)", re.IGNORECASE)
# Only ENV_STYLE=value and --long-option=value; looser forms would mangle ordinary test logs.
_INLINE_SECRET_RE = re.compile(
    r"(?P<key>\b[A-Z0-9_]*(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD)[A-Z0-9_]*"
    r"|--[a-z0-9-]*(?:api-?key|token|secret|password)[a-z0-9-]*)"
    r"(?P<sep>=)(?P<value>[^\s'\"]+)"
)
_KNOWN_TOKEN_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b")
_URL_CREDS_RE = re.compile(r"(?P<scheme>https?://)[^/\s:@]+:[^/\s@]+@")

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"            # command ran and returned non-zero
STATUS_TIMEOUT = "timeout"          # command exceeded its time budget
STATUS_ENV_ERROR = "environment_error"  # command could not be started at all


def secrets_from_env(env: Mapping[str, str] | None = None, min_len: int = 4) -> list[str]:
    env = os.environ if env is None else env
    return [v for k, v in env.items() if _SECRET_NAME_RE.search(k) and v and len(v) >= min_len]


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    text = _URL_CREDS_RE.sub(lambda m: f"{m.group('scheme')}{REDACTED}@", text)
    text = _KNOWN_TOKEN_RE.sub(REDACTED, text)
    return _INLINE_SECRET_RE.sub(
        lambda m: m.group(0) if m.group("value") == REDACTED
        else f"{m.group('key')}{m.group('sep')}{REDACTED}", text)


def redact_args(args: Sequence[str], secrets: Iterable[str] = ()) -> list[str]:
    secrets = list(secrets)
    out: list[str] = []
    hide_next = False
    for arg in args:
        if hide_next:
            out.append(REDACTED)
            hide_next = False
            continue
        if arg.startswith("-") and "=" not in arg and _SECRET_NAME_RE.search(arg):
            out.append(arg)
            hide_next = True
            continue
        out.append(redact(arg, secrets))
    return out


@dataclass
class ExecutionRecord:
    args: list[str]
    cwd: str | None
    started_at: str
    finished_at: str
    duration_seconds: float
    timeout_seconds: float | None
    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_SUCCEEDED

    def to_json(self, include_output: bool = False) -> dict:
        data = asdict(self)
        if not include_output:
            data.pop("stdout")
            data.pop("stderr")
            data["stdout_bytes"] = len(self.stdout.encode("utf-8"))
            data["stderr_bytes"] = len(self.stderr.encode("utf-8"))
        return data


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def run_command(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = 600,
    env: Mapping[str, str] | None = None,
    secrets: Iterable[str] | None = None,
    stdin: bytes | None = None,
) -> ExecutionRecord:
    """Run an argument vector (never via a shell) and return a redacted record."""
    if isinstance(args, (str, bytes)) or not args:
        raise ValueError("args must be a non-empty sequence of arguments, not a shell string")
    args = [str(a) for a in args]
    secret_values = list(secrets) if secrets is not None else secrets_from_env(env)
    started = _now()
    t0 = time.monotonic()
    status, code, out, err, error = STATUS_ENV_ERROR, None, "", "", None
    try:
        proc = subprocess.run(
            args, cwd=cwd, env=dict(env) if env is not None else None, input=stdin,
            capture_output=True, timeout=timeout, shell=False, check=False,
        )
        code, out, err = proc.returncode, _decode(proc.stdout), _decode(proc.stderr)
        status = STATUS_SUCCEEDED if code == 0 else STATUS_FAILED
    except subprocess.TimeoutExpired as exc:
        status, out, err = STATUS_TIMEOUT, _decode(exc.stdout), _decode(exc.stderr)
        error = f"timed out after {timeout} seconds"
    except FileNotFoundError as exc:
        error = f"executable not found: {exc.filename or args[0]}"
    except NotADirectoryError as exc:
        error = f"invalid working directory: {exc}"
    except PermissionError as exc:
        error = f"permission denied: {exc}"
    except OSError as exc:
        error = f"could not start command: {exc}"
    duration = round(time.monotonic() - t0, 3)
    return ExecutionRecord(
        args=redact_args(args, secret_values),
        cwd=str(cwd) if cwd is not None else None,
        started_at=started,
        finished_at=_now(),
        duration_seconds=duration,
        timeout_seconds=timeout,
        status=status,
        exit_code=code,
        stdout=redact(out, secret_values),
        stderr=redact(err, secret_values),
        error=redact(error, secret_values) if error else None,
    )
