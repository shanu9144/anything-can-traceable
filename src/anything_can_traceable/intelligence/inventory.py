"""File inventory of an exact commit with categories, hashes and line counts."""

from __future__ import annotations

import fnmatch

from ..execution import redact
from .gitsource import CommitSnapshot, line_count, sha256_bytes

# Never index these even if committed (generated output, environments, caches, credentials).
EXCLUDE_PATTERNS = (
    ".git/*", ".venv/*", "venv/*", "*/.venv/*", "env/*", "build/*", "dist/*", "*/__pycache__/*", "__pycache__/*",
    "*.egg-info/*", ".tox/*", ".nox/*", ".pytest_cache/*", ".mypy_cache/*", ".ruff_cache/*", "jobs/*", "runs/*",
    "*.pyc", ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "*.p12",
)
TEXT_SUFFIXES = (".py", ".md", ".rst", ".txt", ".toml", ".cfg", ".ini", ".yaml", ".yml", ".json", ".lock", ".typed",
                 ".sh", ".gitignore", ".editorconfig", ".svg")


def categories(path: str) -> list[str]:
    name = path.rsplit("/", 1)[-1]
    cats: list[str] = []
    if path.endswith(".py"):
        if path.startswith("tests/"):
            cats.append("test")
        elif path.startswith("src/"):
            cats.append("python_source")
        elif path.startswith("examples/"):
            cats.append("example")
        else:
            cats.append("python_other")
        if name == "__init__.py":
            cats.append("package_init")
    if name.upper().startswith(("CHANGES", "CHANGELOG", "HISTORY")):
        cats.append("changelog")
    elif path.startswith("docs/") and path.endswith((".md", ".rst")) or name.upper().startswith("README"):
        cats.append("documentation")
    if name.upper().startswith(("LICENSE", "COPYING")):
        cats.append("license")
    if name in ("pyproject.toml", "setup.cfg", "setup.py", "tox.ini", "noxfile.py", ".pre-commit-config.yaml",
                ".readthedocs.yaml", ".editorconfig", ".gitignore") or path.startswith((".github/", ".devcontainer/")):
        cats.append("project_config")
    if name in ("pyproject.toml", "uv.lock", "setup.py", "setup.cfg", "Pipfile", "Pipfile.lock", "poetry.lock") \
            or fnmatch.fnmatch(name, "requirements*.txt"):
        cats.append("dependency_definition")
    if path.startswith("examples/") and "example" not in cats:
        cats.append("example")
    return cats or ["other"]


def excluded(path: str) -> str | None:
    for pattern in EXCLUDE_PATTERNS:
        if fnmatch.fnmatch(path, pattern):
            return f"excluded_pattern:{pattern}"
    return None


def build_inventory(snapshot: CommitSnapshot) -> dict:
    entries = snapshot.entries()
    files, skipped = [], []
    candidates = []
    for path in entries:
        reason = excluded(path)
        if reason:
            skipped.append({"path": path, "reason": reason})
        else:
            candidates.append(path)
    contents = snapshot.read_many(candidates)
    for path in candidates:
        data = contents[path]
        is_text = path.endswith(TEXT_SUFFIXES) or "." not in path.rsplit("/", 1)[-1]
        record = {"path": path, "categories": categories(path), "size": len(data), "sha256": sha256_bytes(data),
                  "git_blob": entries[path].blob, "line_count": None, "binary": True,
                  "baseline_commit": snapshot.commit}
        if is_text:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
            if text is not None:
                if redact(text) != text and not path.endswith((".lock",)):
                    skipped.append({"path": path, "reason": "possible_credential"})
                    continue
                record["line_count"] = line_count(data)
                record["binary"] = False
        files.append(record)
    by_category: dict[str, int] = {}
    for f in files:
        for c in f["categories"]:
            by_category[c] = by_category.get(c, 0) + 1
    return {"baseline_commit": snapshot.commit, "files": files, "skipped": skipped,
            "counts": {"indexed": len(files), "skipped": len(skipped), "by_category": dict(sorted(by_category.items()))}}
