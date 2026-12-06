"""Read-only upstream snapshot for novelty screening. Never merged into, or checked out over, the baseline."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ..execution import run_command
from .ast_index import index_module
from .docs_index import index_changelog, index_markdown
from .gitsource import CommitSnapshot, GitSourceError, resolve_commit

SCREENING_LIMITATION = ("Keyword and structural screening only surfaces potentially related upstream code and text. "
                        "It cannot establish semantic novelty; absence of matches is not proof that a feature does "
                        "not exist upstream.")


def acquire(repo: Path, baseline: CommitSnapshot, ref: str, fetch: bool = True, timeout: int = 300) -> dict:
    status: dict = {"repository": str(repo), "ref": ref, "acquired_at": datetime.now(timezone.utc).isoformat(),
                    "limitation": SCREENING_LIMITATION}
    remote_ref = f"refs/remotes/origin/{ref}"
    if fetch:
        rec = run_command(["git", "-C", str(repo), "fetch", "--no-tags", "origin",
                           f"+refs/heads/{ref}:{remote_ref}"], timeout=timeout)
        status["fetch"] = {"status": rec.status, "exit_code": rec.exit_code,
                           "stderr": rec.stderr.strip()[-1000:] or None, "error": rec.error}
        fetched = rec.ok
    else:
        status["fetch"] = {"status": "skipped"}
        fetched = False
    try:
        sha = resolve_commit(repo, remote_ref)
    except GitSourceError as exc:
        status.update(access="unavailable", sha=None, detail=str(exc))
        return status
    status.update(access="fetched" if fetched else "stale_local_ref", sha=sha)
    if not fetched:
        status["detail"] = "Upstream could not be fetched now; the locally cached remote ref was used. " \
                           "Treat the snapshot as possibly outdated."
    url = run_command(["git", "-C", str(repo), "remote", "get-url", "origin"], timeout=30)
    status["repository_url"] = url.stdout.strip() or None
    date = run_command(["git", "-C", str(repo), "show", "-s", "--format=%cI", sha], timeout=30)
    status["commit_date"] = date.stdout.strip() or None
    base = run_command(["git", "-C", str(repo), "merge-base", baseline.commit, sha], timeout=60)
    status["merge_base"] = base.stdout.strip() or None
    counts = run_command(["git", "-C", str(repo), "rev-list", "--left-right", "--count",
                          f"{baseline.commit}...{sha}"], timeout=60)
    if counts.ok and counts.stdout.split():
        only_base, only_up = counts.stdout.split()
        status["commits_only_in_baseline"], status["commits_only_in_upstream"] = int(only_base), int(only_up)
    return status


def snapshot_index(repo: Path, baseline: CommitSnapshot, baseline_symbols: dict[str, dict],
                   baseline_changelog_texts: set[str], status: dict) -> dict:
    """Index upstream source/docs and classify differences against the baseline (structural only)."""
    if not status.get("sha"):
        return {**status, "symbols": [], "documentation_sections": [], "changelog_entries": [], "changed_files": []}
    upstream = CommitSnapshot(repo, status["sha"])
    diff = run_command(["git", "-C", str(repo), "diff", "--name-status", "--no-renames", baseline.commit,
                        upstream.commit], timeout=120)
    changed = []
    for line in diff.stdout.splitlines():
        kind, _, path = line.partition("\t")
        changed.append({"status": kind, "path": path})

    entries = upstream.entries()
    py = [p for p in entries if p.startswith("src/") and p.endswith(".py")]
    docs = [p for p in entries if p.startswith("docs/") and p.endswith(".md")]
    changelog = [p for p in entries if p.rsplit("/", 1)[-1].upper().startswith("CHANGES")]
    contents = upstream.read_many(py + docs + changelog)

    symbols, parse_failures = [], []
    for path in py:
        record = index_module(path, contents[path].decode("utf-8", errors="replace"))
        if record is None:
            continue
        if record.parse_status != "ok":
            parse_failures.append({"path": path, "status": record.parse_status, "diagnostic": record.diagnostic})
            continue
        for s in record.symbols:
            base = baseline_symbols.get(s.id)
            if base is None:
                state = "added_upstream"
            elif base.get("signature") != s.signature or base.get("bases") != s.bases:
                state = "changed_upstream"
            else:
                state = "same_as_baseline"
            symbols.append({"id": s.id, "kind": s.kind, "path": s.path, "lines": [s.start_line, s.end_line],
                            "signature": s.signature, "docstring": (s.docstring or "")[:300] or None,
                            "state": state})
    upstream_ids = {s["id"] for s in symbols}
    removed = sorted(q for q in baseline_symbols if q.startswith("click") and q not in upstream_ids)

    sections = []
    changed_paths = {c["path"] for c in changed}
    for path in docs:
        for sec in index_markdown(path, contents[path].decode("utf-8", errors="replace"), "click"):
            sections.append({"id": sec["id"], "path": path, "title": sec["title"],
                             "lines": [sec["start_line"], sec["own_end_line"]], "summary": sec["summary"],
                             "file_changed_since_baseline": path in changed_paths})
    log_entries = []
    for path in changelog:
        for entry in index_changelog(path, contents[path].decode("utf-8", errors="replace")):
            entry["state"] = "same_as_baseline" if entry["text"] in baseline_changelog_texts else "added_upstream"
            log_entries.append(entry)
    return {**status, "changed_files": changed, "symbols": symbols, "removed_symbols": removed,
            "documentation_sections": sections, "changelog_entries": log_entries, "parse_failures": parse_failures,
            "counts": {"changed_files": len(changed), "symbols": len(symbols),
                       "symbols_added_upstream": sum(s["state"] == "added_upstream" for s in symbols),
                       "symbols_changed_upstream": sum(s["state"] == "changed_upstream" for s in symbols),
                       "symbols_removed_upstream": len(removed),
                       "changelog_entries_added_upstream": sum(e["state"] == "added_upstream" for e in log_entries)}}
