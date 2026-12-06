"""Build, cache and load repository-intelligence artifacts for the verified baseline commit."""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from ..config import Config
from ..evidence.manifest import verify_manifest, write_manifest
from ..evidence.recorder import RunRecorder
from ..execution import run_command
from ..packaging.builder import BuildError, baseline_from_run, rename_with_retry
from ..pytest_report import parse_junit_xml
from .ast_index import index_module, to_json
from .capabilities import build_capability_index, load_capabilities
from .docs_index import index_changelog, index_markdown
from .gitsource import CommitSnapshot
from .inventory import EXCLUDE_PATTERNS, build_inventory
from .relations import Resolver, build_dependency_index
from .testmap import build_test_index
from .upstream import acquire, snapshot_index

SCHEMA_VERSION = "1"
INTERNAL_PREFIX = "click"
ARTIFACTS = ("repository_profile.json", "file_inventory.json", "symbol_index.json", "dependency_index.json",
             "test_index.json", "documentation_index.json", "capability_index.json", "upstream_snapshot.json")


class IntelligenceError(RuntimeError):
    pass


def extractor_fingerprint() -> str:
    """Hash of the extractor source, so any extraction change invalidates the cache (retrieval is excluded)."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        if path.name == "retrieval.py":
            continue
        digest.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def cache_key(inputs: dict) -> str:
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _dump(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=1, sort_keys=False, ensure_ascii=False) + "\n", encoding="utf-8",
                    newline="\n")


def resolve_doc_ref(target: str, module: str | None, resolver: Resolver) -> str | None:
    target = target.lstrip("~").removesuffix("()")
    for candidate in ([f"{module}.{target}"] if module else []) + [target, f"{INTERNAL_PREFIX}.{target}"]:
        found = resolver.canonical(candidate)
        if found:
            return found
    return None


def _baseline_outcomes(run_dir: Path) -> dict[str, str]:
    report = parse_junit_xml(Path(run_dir) / "baseline" / "pytest.xml")
    return {c.node_id: c.outcome for c in report.cases}


def build_artifacts(out: Path, snapshot: CommitSnapshot, baseline, baseline_run: Path, caps: list[dict],
                    upstream_status: dict, key_inputs: dict) -> None:
    inventory = build_inventory(snapshot)
    indexed_paths = {f["path"] for f in inventory["files"]}
    py_paths = sorted(p for p in indexed_paths if p.endswith(".py"))
    contents = snapshot.read_many(py_paths)
    records, not_indexed, failures = [], [], []
    for path in py_paths:
        try:
            source = contents[path].decode("utf-8")
        except UnicodeDecodeError as exc:
            failures.append({"path": path, "status": "decode_error", "diagnostic": str(exc)})
            continue
        record = index_module(path, source)
        if record is None:
            not_indexed.append({"path": path, "reason": "path is not an importable module name"})
            continue
        if record.parse_status != "ok":
            failures.append({"path": path, "status": record.parse_status, "diagnostic": record.diagnostic})
        records.append(record)

    src_records = [r for r in records if r.path.startswith("src/")]
    test_records = [r for r in records if r.path.startswith("tests/")]
    resolver = Resolver(records)
    dependency = build_dependency_index(src_records, (INTERNAL_PREFIX,))

    outcomes = _baseline_outcomes(baseline_run)
    test_index = build_test_index(list(baseline.collected_test_ids), outcomes, test_records, resolver, INTERNAL_PREFIX)

    doc_paths = sorted(f["path"] for f in inventory["files"] if "documentation" in f["categories"])
    log_paths = sorted(f["path"] for f in inventory["files"] if "changelog" in f["categories"])
    doc_text = snapshot.read_many(doc_paths + log_paths)
    public_names: dict[str, list[str]] = {}
    for s in resolver.symbols.values():
        if s.module.startswith(INTERNAL_PREFIX) and s.is_public:
            public_names.setdefault(s.name, []).append(s.qualname)
    sections = []
    for path in doc_paths:
        text = doc_text[path].decode("utf-8")
        if not path.endswith(".md"):
            continue
        for sec in index_markdown(path, text, INTERNAL_PREFIX):
            resolved, unresolved = set(), []
            for ref in sec["api_refs"] + sec["role_refs"]:
                target = resolve_doc_ref(ref["target"], ref.get("module"), resolver)
                ref["resolved"] = target
                (resolved.add(target) if target else unresolved.append(ref["target"]))
            mentions = set()
            for code in sec["inline_code"]:
                token = code["token"].removesuffix("()").removeprefix("click.")
                tail = token.split(".")[-1]
                cands = [q for q in public_names.get(tail, []) if q.endswith("." + token) or token == tail]
                if len(cands) == 1 and len(tail) >= 4:
                    mentions.add(cands[0])
            sec["resolved_refs"] = sorted(resolved)
            sec["unresolved_refs"] = sorted(set(unresolved))
            sec["heuristic_mentions"] = sorted(mentions - resolved)
            sections.append(sec)
    changelog = []
    for path in log_paths:
        for entry in index_changelog(path, doc_text[path].decode("utf-8")):
            entry["resolved_refs"] = sorted({t for t in (resolve_doc_ref(r["target"], INTERNAL_PREFIX, resolver)
                                                         for r in entry["role_refs"]) if t})
            changelog.append(entry)

    symbol_map = {s.id: {"module": s.module, "path": s.path, "start_line": s.start_line, "end_line": s.end_line,
                         "signature": s.signature, "bases": s.bases}
                  for r in src_records for s in r.symbols}
    symbol_tests: dict[str, list[str]] = {}
    for t in test_index["tests"]:
        for a in t["associations"]:
            if a["type"] == "static_reference":
                symbol_tests.setdefault(a["symbol"], []).append(t["node_id"])
    capability = build_capability_index(caps, symbol_map, {r.module for r in src_records}, symbol_tests, sections,
                                        [t["node_id"] for t in test_index["tests"]])

    if upstream_status.get("access") in ("fetched", "stale_local_ref"):
        upstream = snapshot_index(snapshot.repo, snapshot, symbol_map, {e["text"] for e in changelog},
                                  upstream_status)
    else:
        upstream = {**upstream_status, "symbols": [], "documentation_sections": [], "changelog_entries": [],
                    "changed_files": []}

    pyproject = tomllib.loads(snapshot.text("pyproject.toml")) if "pyproject.toml" in indexed_paths else {}
    project = pyproject.get("project", {})
    profile = {
        "schema_version": SCHEMA_VERSION, "cache_key": key_inputs["_key"], "baseline_commit": snapshot.commit,
        "repository_url": baseline.repository_url, "release_tag": baseline.release_tag, "license": baseline.license,
        "phase0_run": baseline.run_id, "project": {"name": project.get("name"), "version": project.get("version"),
                                                   "requires_python": project.get("requires-python"),
                                                   "dependencies": project.get("dependencies", []),
                                                   "dependency_groups": pyproject.get("dependency-groups", {})},
        "extraction": {k: v for k, v in key_inputs.items() if k != "_key"},
        "upstream_access": upstream_status.get("access"), "upstream_sha": upstream_status.get("sha"),
    }
    _dump(out / "repository_profile.json", profile)
    _dump(out / "file_inventory.json", inventory)
    _dump(out / "symbol_index.json", {
        "baseline_commit": snapshot.commit,
        "modules": [{k: v for k, v in to_json(r).items() if k != "references"} for r in records],
        "parse_failures": failures, "not_indexed": not_indexed})
    _dump(out / "dependency_index.json", {"baseline_commit": snapshot.commit, **dependency})
    _dump(out / "test_index.json", {"baseline_commit": snapshot.commit, "phase0_run": baseline.run_id, **test_index})
    _dump(out / "documentation_index.json", {"baseline_commit": snapshot.commit, "sections": sections,
                                             "changelog": changelog})
    _dump(out / "capability_index.json", {"baseline_commit": snapshot.commit, **capability})
    _dump(out / "upstream_snapshot.json", {"baseline_commit": snapshot.commit, **upstream})
    _dump(out / "cache_key.json", key_inputs)


def compute_stats(artifact_dir: Path) -> dict:
    """Every number here is recomputed from the artifact files themselves."""
    load = lambda name: json.loads((artifact_dir / name).read_text(encoding="utf-8"))  # noqa: E731
    inv, sym, dep = load("file_inventory.json"), load("symbol_index.json"), load("dependency_index.json")
    tests, docs, caps, up = load("test_index.json"), load("documentation_index.json"), load(
        "capability_index.json"), load("upstream_snapshot.json")
    kinds: dict[str, int] = {}
    for m in sym["modules"]:
        for s in m["symbols"]:
            kinds[s["kind"]] = kinds.get(s["kind"], 0) + 1
    ref_types: dict[str, int] = {}
    for r in dep["references"]:
        ref_types[r["type"]] = ref_types.get(r["type"], 0) + 1
    assoc: dict[str, int] = {}
    for t in tests["tests"]:
        for a in t["associations"]:
            assoc[a["type"]] = assoc.get(a["type"], 0) + 1
    return {
        "files_indexed": len(inv["files"]), "files_skipped": len(inv["skipped"]),
        "files_by_category": inv["counts"]["by_category"],
        "python_modules_indexed": len(sym["modules"]),
        "src_modules": sum(m["path"].startswith("src/") for m in sym["modules"]),
        "parse_failures": len(sym["parse_failures"]), "not_indexed_python_files": len(sym["not_indexed"]),
        "symbols_by_kind": dict(sorted(kinds.items())), "symbols_total": sum(kinds.values()),
        "module_import_edges": len(dep["module_imports"]), "inheritance_edges": len(dep["inheritance"]),
        "symbol_references_by_type": dict(sorted(ref_types.items())),
        "public_api_names": len(dep["public_api"]),
        "test_nodes_indexed": len(tests["tests"]), "test_nodes_mapped": sum(t["location"] is not None
                                                                           for t in tests["tests"]),
        "parametrized_test_nodes": sum(t["parametrized"] for t in tests["tests"]),
        "pass_to_pass": len(tests["pass_to_pass"]), "test_associations_by_type": dict(sorted(assoc.items())),
        "documentation_sections": len(docs["sections"]), "changelog_entries": len(docs["changelog"]),
        "code_examples": sum(len(s["code_examples"]) for s in docs["sections"]),
        "doc_api_refs_resolved": sum(len(s["resolved_refs"]) for s in docs["sections"]),
        "capabilities": {c["id"]: {"symbols": len(c["symbols"]), "tests": c["tests"]["total_by_static_reference"],
                                   "docs": len(c["documentation"]), "status": c["evidence_status"]}
                         for c in caps["capabilities"]},
        "upstream": {"access": up.get("access"), "sha": up.get("sha"), "counts": up.get("counts")},
    }


def _baseline_input(cfg: Config):
    if cfg.baseline_run is None:
        raise IntelligenceError("config [verification].baseline_run is unset; run `baseline verify --config "
                                "<config>` and set it to the resulting verified Phase 0 run")
    try:
        baseline = baseline_from_run(cfg.baseline_run)
    except (BuildError, OSError, KeyError, ValueError) as exc:
        raise IntelligenceError(f"Phase 0 baseline evidence at {cfg.baseline_run} is unusable: {exc}; "
                                "run `baseline verify` in this execution environment and update "
                                "[verification].baseline_run") from exc
    manifest = json.loads((Path(cfg.baseline_run) / "manifest.json").read_text(encoding="utf-8"))
    evidence = {f["path"]: f["sha256"] for f in manifest["files"]
                if f["path"] in ("baseline/pytest.xml", "baseline/test_inventory.json", "baseline/repository.json")}
    return baseline, evidence


def _pointer(cfg: Config) -> Path:
    return Path(cfg.intelligence_cache_dir) / "current.json"


def index_repository(cfg: Config, rec: RunRecorder, fetch_upstream: bool = True) -> dict:
    t0 = time.monotonic()
    rec.write_json("run_config.json", {**cfg.to_json(), "command": "repo index"})
    git_version = run_command(["git", "--version"], timeout=30)
    rec.write_json("environment.json", {"python": sys.version, "platform": platform.platform(),
                                        "git": git_version.stdout.strip()})
    baseline, evidence = _baseline_input(cfg)
    snapshot = CommitSnapshot(cfg.repository_path, baseline.base_commit)
    caps, caps_raw = load_capabilities(cfg.capabilities_file)
    rec.event("baseline", commit=snapshot.commit, phase0_run=baseline.run_id)

    if cfg.upstream_enabled:
        upstream_status = acquire(cfg.repository_path, snapshot, cfg.upstream_ref, fetch=fetch_upstream)
    else:
        upstream_status = {"access": "disabled", "sha": None, "ref": cfg.upstream_ref}
    rec.event("upstream", access=upstream_status.get("access"), sha=upstream_status.get("sha"),
              fetch=upstream_status.get("fetch"))

    inputs = {"schema_version": SCHEMA_VERSION, "extractor": extractor_fingerprint(), "baseline_commit":
              snapshot.commit, "phase0_run": baseline.run_id, "phase0_evidence_sha256": evidence,
              "capabilities_sha256": hashlib.sha256(caps_raw.replace(b"\r\n", b"\n")).hexdigest(),
              "exclude_patterns": list(EXCLUDE_PATTERNS), "upstream": {
                  "enabled": cfg.upstream_enabled, "ref": cfg.upstream_ref, "sha": upstream_status.get("sha"),
                  "access": upstream_status.get("access")}}
    key = cache_key(inputs)
    inputs["_key"] = key
    cache_root = Path(cfg.intelligence_cache_dir)
    target = cache_root / key
    cache_status = "miss"
    if target.exists():
        check = verify_manifest(target)
        stored = json.loads((target / "cache_key.json").read_text(encoding="utf-8")) \
            if (target / "cache_key.json").exists() else None
        if check.ok and stored == inputs:
            cache_status = "hit"
        else:
            quarantine = target.with_name(f"{key}.invalid-{rec.run_id}")
            rename_with_retry(target, quarantine)
            cache_status = "invalid_rebuilt"
            rec.event("cache_invalid", key=key, quarantined=str(quarantine), manifest=check.to_json())
    if cache_status != "hit":
        tmp = cache_root / f"{key}.partial-{rec.run_id}"
        tmp.mkdir(parents=True)
        try:
            build_artifacts(tmp, snapshot, baseline, cfg.baseline_run, caps, upstream_status, inputs)
            write_manifest(tmp)
            rename_with_retry(tmp, target)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    check = verify_manifest(target)
    if not check.ok:
        raise IntelligenceError(f"intelligence artifacts failed integrity verification: {check.to_json()}")
    _pointer(cfg).write_text(json.dumps({"key": key, "baseline_commit": snapshot.commit,
                                         "upstream_sha": upstream_status.get("sha"),
                                         "written_at": datetime.now(timezone.utc).isoformat()}, indent=2) + "\n",
                             encoding="utf-8")

    for name in ARTIFACTS + ("cache_key.json",):
        rec.write_bytes(f"repository-intelligence/{name}", (target / name).read_bytes())
    stats = compute_stats(rec.root / "repository-intelligence")
    summary = {"run_id": rec.run_id, "command": "repo index", "baseline_commit": snapshot.commit,
               "cache_key": key, "cache_status": cache_status, "cache_dir": str(target),
               "duration_seconds": round(time.monotonic() - t0, 3), "upstream": upstream_status.get("access"),
               "upstream_sha": upstream_status.get("sha"), "stats": stats}
    rec.write_json("summary.json", summary)
    rec.finalize()
    sealed = verify_manifest(rec.root)
    summary["evidence_manifest_ok"] = sealed.ok
    return summary


def load_intelligence(cfg: Config) -> tuple[Path, dict]:
    pointer = _pointer(cfg)
    if not pointer.exists():
        baseline, evidence = _baseline_input(cfg)
        for profile_path in sorted(Path(cfg.runs_dir).glob("*/repository-intelligence/repository_profile.json"),
                                   reverse=True):
            run_root = profile_path.parents[1]
            if not verify_manifest(run_root).ok:
                continue
            artifact_dir = profile_path.parent
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
            key_path = artifact_dir / "cache_key.json"
            stored = json.loads(key_path.read_text(encoding="utf-8")) if key_path.is_file() else {}
            if profile.get("baseline_commit") == baseline.base_commit \
                    and stored.get("phase0_evidence_sha256") == evidence \
                    and stored.get("extractor") == extractor_fingerprint():
                return artifact_dir, stored
        raise IntelligenceError("no compatible sealed repository index found; run `repo index` first")
    current = json.loads(pointer.read_text(encoding="utf-8"))
    target = Path(cfg.intelligence_cache_dir) / current["key"]
    check = verify_manifest(target)
    if not check.ok:
        raise IntelligenceError(f"cached intelligence failed integrity verification; re-run `repo index`: "
                                f"{check.to_json()}")
    stored = json.loads((target / "cache_key.json").read_text(encoding="utf-8"))
    baseline, evidence = _baseline_input(cfg)
    if stored.get("baseline_commit") != baseline.base_commit or stored.get("phase0_evidence_sha256") != evidence:
        raise IntelligenceError("cached intelligence was built for a different baseline; re-run `repo index`")
    if stored.get("extractor") != extractor_fingerprint():
        raise IntelligenceError("extractor implementation changed since indexing; re-run `repo index`")
    return target, stored
