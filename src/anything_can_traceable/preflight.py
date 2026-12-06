"""Environment preflight checks. Every result comes from a real probe."""

from __future__ import annotations

import importlib.metadata
import json
import platform
import shutil
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import REQUIRED_HARBOR_SPEC, harbor_version_allowed
from .execution import run_command

PASS, FAIL, BLOCKED = "pass", "fail", "blocked"
MIN_FREE_BYTES = 10 * 1024**3


@dataclass
class Check:
    name: str
    status: str
    detail: str
    data: dict = field(default_factory=dict)
    remedy: str | None = None


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def check_python() -> Check:
    ok = sys.version_info >= (3, 11)
    return Check("python", PASS if ok else FAIL, sys.version.split()[0],
                 {"executable": sys.executable, "version": platform.python_version()},
                 None if ok else "Use Python >= 3.11 for the pipeline virtual environment.")


def check_tool(name: str, args: list[str], remedy: str) -> Check:
    rec = run_command(args, timeout=30)
    if rec.ok:
        return Check(name, PASS, _first_line(rec.stdout), {"exit_code": rec.exit_code})
    return Check(name, FAIL, rec.error or _first_line(rec.stderr) or f"exit code {rec.exit_code}",
                 {"status": rec.status, "exit_code": rec.exit_code}, remedy)


ENGINES = ("docker", "podman")
_WINDOWS_ENGINE_PATHS = {
    "docker": [r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"],
    "podman": [r"C:\Program Files\RedHat\Podman\podman.exe"],
}
PROBE_IMAGE = "docker.io/library/hello-world:latest"
INSTALL_HINT = ("Install a container engine: Podman (https://podman.io/docs/installation, then "
                "'podman machine init' and 'podman machine start') or Docker Desktop.")


def find_engine(preference: str = "auto") -> tuple[str, str] | None:
    """Return (engine_name, executable) for the preferred or first available engine."""
    for name in (ENGINES if preference == "auto" else (preference,)):
        exe = shutil.which(name)
        if not exe and sys.platform == "win32":
            exe = next((p for p in _WINDOWS_ENGINE_PATHS.get(name, []) if Path(p).is_file()), None)
        if exe:
            return name, exe
    return None


def check_engine_cli(engine: tuple[str, str] | None, preference: str) -> Check:
    if engine is None:
        wanted = "docker or podman" if preference == "auto" else preference
        return Check("container_cli", FAIL, f"no container engine found ({wanted})", remedy=INSTALL_HINT)
    rec = run_command([engine[1], "--version"], timeout=30)
    data = {"engine": engine[0], "executable": engine[1], "status": rec.status}
    if rec.ok:
        return Check("container_cli", PASS, _first_line(rec.stdout), data)
    return Check("container_cli", FAIL, rec.error or _first_line(rec.stderr) or f"exit code {rec.exit_code}",
                 data, f"'{engine[1]} --version' failed; the executable may be blocked by policy.")


def check_engine_daemon(engine: tuple[str, str] | None, cli_ok: bool) -> Check:
    if not cli_ok or engine is None:
        return Check("container_daemon", BLOCKED, "container CLI unavailable", remedy=INSTALL_HINT)
    rec = run_command([engine[1], "info", "--format", "{{json .}}"], timeout=60)
    if rec.ok and rec.stdout.strip():
        try:
            info = json.loads(rec.stdout)
        except json.JSONDecodeError:
            info = {}
        host = info.get("host", {})
        detail = (info.get("ServerVersion") or info.get("version", {}).get("Version") or "reachable",
                  info.get("OSType") or host.get("os"), info.get("Architecture") or host.get("arch"))
        return Check("container_daemon", PASS, f"{engine[0]} {detail[0]} {detail[1]}/{detail[2]}")
    remedy = ("Run 'podman machine start' (or 'podman machine init' first)." if engine[0] == "podman"
              else "Start Docker Desktop (Linux containers mode).")
    return Check("container_daemon", FAIL, _first_line(rec.stderr) or rec.error or "engine not reachable",
                 {"status": rec.status, "exit_code": rec.exit_code}, remedy)


def check_engine_run(engine: tuple[str, str] | None, daemon_ok: bool, image: str = PROBE_IMAGE) -> Check:
    if not daemon_ok or engine is None:
        return Check("container_run", BLOCKED, "container engine unavailable")
    rec = run_command([engine[1], "run", "--rm", "--network", "none", image], timeout=300)
    if rec.ok:
        return Check("container_run", PASS, f"{engine[0]} ran '{image}' successfully")
    return Check("container_run", FAIL, _first_line(rec.stderr) or rec.error or f"exit code {rec.exit_code}",
                 {"status": rec.status, "exit_code": rec.exit_code},
                 f"Ensure '{engine[0]} run --rm {image}' works (image pull may need network access).")


def check_disk(path: Path, min_free: int = MIN_FREE_BYTES) -> Check:
    usage = shutil.disk_usage(path)
    ok = usage.free >= min_free
    return Check("disk_space", PASS if ok else FAIL, f"{usage.free / 1024**3:.1f} GiB free at {path}",
                 {"free_bytes": usage.free, "total_bytes": usage.total, "required_bytes": min_free},
                 None if ok else "Free disk space for Docker images and run evidence.")


def check_harbor(spec: str = REQUIRED_HARBOR_SPEC) -> Check:
    remedy = f'pip install "harbor{spec}" inside the project virtual environment'
    try:
        version = importlib.metadata.version("harbor")
    except importlib.metadata.PackageNotFoundError:
        return Check("harbor", FAIL, "harbor package not installed", remedy=remedy)
    data = {"version": version, "required": spec}
    exe = Path(sys.executable).parent / ("harbor.exe" if sys.platform == "win32" else "harbor")
    if exe.exists():
        rec = run_command([str(exe), "--version"], timeout=60)
        data["cli_launcher"] = {"path": str(exe), "status": rec.status, "error": rec.error,
                                "output": _first_line(rec.stdout or rec.stderr)}
    # The launcher .exe may be blocked by endpoint policy; the module entry point is equivalent.
    rec = run_command([sys.executable, "-c", "from harbor.cli.main import app; app()", "--version"], timeout=120)
    cli_version = _first_line(rec.stdout)
    data["cli_module"] = {"status": rec.status, "output": cli_version}
    if not harbor_version_allowed(version, spec):
        return Check("harbor", FAIL, f"harbor {version} does not satisfy {spec}", data, remedy)
    if not rec.ok or cli_version != version:
        return Check("harbor", FAIL, f"harbor {version} installed but CLI did not report it ({rec.status})",
                     data, remedy)
    return Check("harbor", PASS, f"harbor {version} (CLI verified)", data)


def run_preflight(workdir: Path, harbor_spec: str = REQUIRED_HARBOR_SPEC, engine_preference: str = "auto") -> dict:
    checks = [check_python(),
              check_tool("git", ["git", "--version"], "Install Git and ensure it is on PATH.")]
    engine = find_engine(engine_preference)
    cli = check_engine_cli(engine, engine_preference)
    daemon = check_engine_daemon(engine, cli.status == PASS)
    checks += [cli, daemon, check_engine_run(engine, daemon.status == PASS),
               check_disk(workdir), check_harbor(harbor_spec)]
    return {
        "platform": {"system": platform.system(), "release": platform.release(), "version": platform.version(),
                     "machine": platform.machine(), "python": platform.python_version()},
        "container_engine": {"name": engine[0], "executable": engine[1]} if engine else None,
        "ok": all(c.status == PASS for c in checks),
        "checks": [asdict(c) for c in checks],
    }
