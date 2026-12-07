"""Command-line entry point.

Exit codes: 0 success, 1 verification failed, 2 usage/config error, 3 blocked by environment.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from .baseline import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_USAGE, verify_baseline
from .config import ConfigError, load_config
from .evidence.manifest import verify_manifest
from .evidence.recorder import RunRecorder
from .preflight import PASS, run_preflight

PROJECT_CONFIG_DEFAULT = "configs/click-8.5.1.toml"


def _load_cfg(path: str):
    try:
        return load_config(Path(path))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return None


def _cmd_task_validate(args: argparse.Namespace) -> int:
    from .packaging import BuildError, baseline_from_run, package_snapshot, validate_package
    task_dir = Path(args.task)
    if not task_dir.is_dir():
        print(f"not a directory: {task_dir}", file=sys.stderr)
        return EXIT_USAGE
    collected = passed = None
    if args.baseline_run:
        try:
            baseline = baseline_from_run(Path(args.baseline_run))
        except (BuildError, OSError, KeyError, ValueError) as exc:
            print(f"baseline evidence unusable: {exc}", file=sys.stderr)
            return EXIT_FAILED
        collected, passed = set(baseline.collected_test_ids), set(baseline.passed_test_ids)
    report = validate_package(task_dir, collected, passed)
    for category, messages in sorted(report.issues.items()):
        for message in messages:
            print(f"[{category}] {message}")
    print(f"FAIL_TO_PASS={len(report.fail_to_pass)} PASS_TO_PASS={len(report.pass_to_pass)} "
          f"patch_paths={report.patch_paths}")
    if report.ok():
        print(f"package digest: {package_snapshot(task_dir)['digest']}")
    print("validation: OK" if report.ok() else "validation: FAILED")
    return EXIT_OK if report.ok() else EXIT_FAILED


def _cmd_task_build(args: argparse.Namespace) -> int:
    from .packaging import BuildError, baseline_from_run, build_package, load_spec
    try:
        baseline = baseline_from_run(Path(args.baseline_run))
        spec = load_spec(Path(args.spec), baseline)
        out = build_package(spec, baseline, Path(args.out))
    except (BuildError, OSError, KeyError, ValueError) as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(f"built {out}")
    return EXIT_OK


def _cmd_llm_check(args: argparse.Namespace) -> int:
    from .llm import LLMClient, LLMConfigError, LLMError, settings_from_config
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    try:
        client = LLMClient(settings_from_config(cfg))
    except (LLMConfigError, ConfigError) as exc:
        print(f"LLM not configured: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    print(json.dumps(client.describe(), indent=2))
    schema = {"type": "object", "required": ["ok", "sum"],
              "properties": {"ok": {"type": "boolean"}, "sum": {"type": "integer"}}}
    try:
        result, records = client.complete_json("llm_check", [
            {"role": "system", "content": "Reply with a single JSON object and nothing else."},
            {"role": "user", "content": 'Return {"ok": true, "sum": <the sum of 17 and 25>}.'}], schema)
    except LLMError as exc:
        print(f"LLM request failed ({exc.category}): {exc}", file=sys.stderr)
        return EXIT_FAILED
    last = records[-1]
    print(json.dumps({"reply": result, "model_reported": last.model_reported, "request_id": last.request_id,
                      "latency_seconds": last.latency_seconds, "usage": last.usage,
                      "attempts": len(records)}, indent=2))
    return EXIT_OK if result.get("sum") == 42 else EXIT_FAILED


def _cmd_audit(args: argparse.Namespace) -> int:
    from .audit import AuditError, execute_audit
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    try:
        code, evidence_dir, result = execute_audit(cfg, args.run, task_id=args.task_id)
    except (AuditError, ConfigError, OSError, ValueError) as exc:
        print(f"audit failed to start: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps({"decision": result.get("decision"), "verdict": result.get("verdict"),
                      "status": result.get("status"), "task_id": result.get("task_id"),
                      "audit_mode": (result.get("auditor") or {}).get("audit_mode", result.get("audit_mode")),
                      "evidence": str(evidence_dir), "reason": result.get("reason")}, indent=2))
    return code


def _cmd_mutate(args: argparse.Namespace) -> int:
    from .verification.mutation import execute_mutation_run, mutation_settings
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    try:
        settings = mutation_settings(cfg)
        attempts = args.attempts if args.attempts is not None else settings["attempts"]
        min_score = args.min_score if args.min_score is not None else settings["min_score"]
        code, evidence, result = execute_mutation_run(cfg, args.run, attempts=attempts,
            required=args.required or settings["required_for_publication"], min_score=min_score)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"mutation run failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps({"status": result.get("status"), "score": result.get("score"),
                      "counts": result.get("counts"), "source_unchanged": result.get("source_unchanged"),
                      "evidence_manifest_ok": result.get("evidence_manifest_ok"),
                      "evidence": str(evidence)}, indent=2))
    return code


def _cmd_report(args: argparse.Namespace) -> int:
    from .reporting import ReportError, create_report
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    try:
        code, evidence, result = create_report(cfg, args.run)
    except (OSError, ValueError) as exc:
        print(f"report failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps({**result, "evidence": str(evidence),
                      "html": str(evidence / "report.html"),
                      "task_matrix": str(evidence / "task_matrix.csv")}, indent=2))
    return code


def _cmd_publish(args: argparse.Namespace) -> int:
    from .publishing import PublishError, publish_verified_run
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    try:
        out, manifest = publish_verified_run(cfg, args.run, args.out)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"publication blocked: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps({"export": str(out), "manifest": str(out / "export-manifest.json"),
                      "task_count": manifest["task_count"], "development_fixtures_included": 0}, indent=2))
    return EXIT_OK


def _cmd_generate(args: argparse.Namespace) -> int:
    from .generation import GenerationRun, load_previous
    from .generation.pipeline import generation_settings
    from .intelligence import IntelligenceError
    from .llm import LLMClient, LLMConfigError, StageModelRouter, settings_from_config
    from .packaging import BuildError
    from .verification.mutation import mutation_settings
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    previous, resumed_from = [], None
    resume_candidate = args.resume_candidate
    try:
        settings = generation_settings(cfg, args.profile)
        mutation_settings(cfg)
    except ValueError as exc:
        print(f"generation profile invalid: {exc}", file=sys.stderr)
        return EXIT_USAGE
    settings.config_path = args.config
    if resume_candidate and (not args.resume or not args.revisit_rejected):
        print("--resume-candidate requires --resume and --revisit-rejected", file=sys.stderr)
        return EXIT_USAGE
    if args.resume:
        try:
            previous, _ = load_previous(Path(args.resume), revisit_rejected=args.revisit_rejected,
                                         candidate_id=resume_candidate)
        except (OSError, ValueError, KeyError) as exc:
            print(f"resume candidate invalid: {exc}", file=sys.stderr)
            return EXIT_USAGE
        resumed_from = Path(args.resume).name
    for name in ("count", "pool_size", "max_candidates", "repair_limit", "deadline_seconds",
                 "model_request_budget"):
        if getattr(args, name) is not None:
            setattr(settings, name, getattr(args, name))
    if args.attempt_budget is not None:
        settings.max_candidates = args.attempt_budget
    settings.cleanup_containers = args.cleanup_containers
    if settings.count < 1 or settings.max_candidates < 1 or not 0 <= settings.repair_limit <= 5 or \
            settings.deadline_seconds < 1 or settings.model_request_budget < 1:
        print("invalid --count/--max-candidates/--repair-limit", file=sys.stderr)
        return EXIT_USAGE
    try:
        llm_settings = settings_from_config(cfg)
        llm_settings = replace(llm_settings, request_budget=min(llm_settings.request_budget,
                                                                  settings.model_request_budget),
                               max_output_tokens=settings.output_token_budget)
        stage_models = cfg.extensions.get("generation", {}).get("models", {})
        if not isinstance(stage_models, dict) or set(stage_models) - {"discovery", "test_generation", "implementation"} or \
                any(not isinstance(v, str) or not v.strip() for v in stage_models.values()):
            raise ConfigError("[generation.models] must map discovery, test_generation and implementation to model names")
        client = StageModelRouter(llm_settings, stage_models) if stage_models else LLMClient(llm_settings)
    except (LLMConfigError, ConfigError) as exc:
        print(f"generation blocked: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    rec = RunRecorder(cfg.runs_dir)
    print(f"run directory: {rec.root}")
    try:
        run = GenerationRun(cfg, rec, client, settings)
    except (IntelligenceError, BuildError, OSError) as exc:
        print(f"generation blocked: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    run.candidates = previous
    run.record_setup(resumed_from, resume_candidate, args.revisit_rejected)
    if run.sandbox is None:
        print("generation blocked: Docker sandbox unavailable (see generation/environment.json)", file=sys.stderr)
        run.finish()
        return EXIT_BLOCKED
    return run.run()


def _cmd_verify(args: argparse.Namespace) -> int:
    from .verification import verify_task
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    task_dir = Path(args.task)
    if not task_dir.is_dir():
        print(f"not a directory: {task_dir}", file=sys.stderr)
        return EXIT_USAGE
    rec = RunRecorder(cfg.runs_dir)
    print(f"run directory: {rec.root}")
    return verify_task(task_dir.resolve(), cfg, rec, Path.cwd())


def _open_intelligence(cfg):
    from .intelligence import Intelligence, IntelligenceError, load_intelligence
    try:
        artifact_dir, _ = load_intelligence(cfg)
    except IntelligenceError as exc:
        print(f"intelligence unavailable: {exc}", file=sys.stderr)
        return None
    return Intelligence(artifact_dir, cfg.repository_path)


def _cmd_repo_index(args: argparse.Namespace) -> int:
    from .intelligence import IntelligenceError, index_repository
    cfg = _load_cfg(args.config)
    if cfg is None:
        return EXIT_USAGE
    rec = RunRecorder(cfg.runs_dir)
    print(f"run directory: {rec.root}")
    try:
        summary = index_repository(cfg, rec, fetch_upstream=not args.no_fetch)
    except IntelligenceError as exc:
        print(f"repo index failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps({k: summary[k] for k in ("baseline_commit", "cache_status", "cache_key", "upstream",
                                              "upstream_sha", "duration_seconds", "evidence_manifest_ok")}, indent=2))
    print(json.dumps(summary["stats"], indent=2))
    return EXIT_OK if summary["evidence_manifest_ok"] else EXIT_FAILED


def _cmd_repo_inspect(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args.config)
    intel = _open_intelligence(cfg) if cfg else None
    if intel is None:
        return EXIT_USAGE if cfg is None else EXIT_FAILED
    try:
        data = intel.inspect(args.symbol, include_source=args.source)
    except KeyError:
        print(f"symbol not found in baseline index: {args.symbol}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return EXIT_OK


def _cmd_repo_context(args: argparse.Namespace) -> int:
    from .intelligence import verify_bundle
    cfg = _load_cfg(args.config)
    intel = _open_intelligence(cfg) if cfg else None
    if intel is None:
        return EXIT_USAGE if cfg is None else EXIT_FAILED
    try:
        bundle = intel.context(category=args.category, module=args.module, symbol=args.symbol, query=args.query,
                               max_chars=args.max_chars or cfg.max_context_chars)
    except (KeyError, ValueError) as exc:
        print(f"context request invalid: {exc}", file=sys.stderr)
        return EXIT_USAGE
    phase0_ids = {t["node_id"] for t in intel.tests["tests"]}
    report = verify_bundle(bundle, intel, phase0_ids)
    if args.record:
        rec = RunRecorder(cfg.runs_dir)
        rec.write_json("run_config.json", {**cfg.to_json(), "command": "repo context", "request": bundle["request"]})
        rec.write_json("context/bundle.json", bundle)
        rec.write_json("context/verification.json", report)
        rec.write_json("summary.json", {"run_id": rec.run_id, "command": "repo context",
                                        "baseline_commit": bundle["baseline_commit"],
                                        "verification_ok": report["ok"], "budget": bundle["budget"]})
        rec.finalize()
        print(f"recorded: {rec.root} (manifest {'verified' if verify_manifest(rec.root).ok else 'FAILED'})",
              file=sys.stderr)
    if args.summary:
        print(json.dumps(_bundle_overview(bundle, report), indent=2, ensure_ascii=False))
    else:
        print(json.dumps({"bundle": bundle, "verification": report}, indent=2, ensure_ascii=False))
    return EXIT_OK if report["ok"] else EXIT_FAILED


def _bundle_overview(bundle: dict, report: dict) -> dict:
    return {
        "request": bundle["request"], "baseline_commit": bundle["baseline_commit"], "budget": bundle["budget"],
        "symbols": [f"{s['id']} [{s['representation']}] {s['path']}:{s['lines'][0]}-{s['lines'][1]}"
                    for s in bundle["symbols"]],
        "related": len(bundle["related"]),
        "tests": [f"{t['node_id']} ({t['baseline_outcome']}){' +source' if 'text' in t else ''}"
                  for t in bundle["tests"]],
        "documentation": [f"{d['path']}:{d['lines'][0]}-{d['lines'][1]} '{d['title']}' [{d['representation']}]"
                          for d in bundle["documentation"]],
        "upstream": {k: (len(v) if isinstance(v, list) else v) for k, v in (bundle["upstream"] or {}).items()
                     if k != "limitation"},
        "omitted": len(bundle["omitted"]),
        "verification": report["summary"] | {"ok": report["ok"]},
    }


def _cmd_repo_screen(args: argparse.Namespace) -> int:
    from .intelligence.retrieval import tokens
    cfg = _load_cfg(args.config)
    intel = _open_intelligence(cfg) if cfg else None
    if intel is None:
        return EXIT_USAGE if cfg is None else EXIT_FAILED
    result = intel.screen(tokens(args.query) or [args.query])
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return EXIT_OK if result.get("upstream_sha") else EXIT_BLOCKED


def _cmd_preflight(args: argparse.Namespace) -> int:
    result = run_preflight(Path.cwd(), engine_preference=args.engine)
    for check in result["checks"]:
        print(f"[{check['status'].upper():7}] {check['name']}: {check['detail']}")
        if check["status"] != PASS and check.get("remedy"):
            print(f"          -> {check['remedy']}")
    if args.json:
        print(json.dumps(result, indent=2))
    if result["ok"]:
        return EXIT_OK
    hard_fail = any(c["status"] == "fail" and c["name"] in ("python", "harbor") for c in result["checks"])
    return EXIT_FAILED if hard_fail else EXIT_BLOCKED


def _cmd_baseline_verify(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    rec = RunRecorder(cfg.runs_dir)
    print(f"run directory: {rec.root}")
    code = verify_baseline(cfg, rec, Path.cwd())
    summary = json.loads((rec.root / "baseline" / "summary.json").read_text(encoding="utf-8"))
    print(f"status: {summary['status']}  release: {summary.get('release_tag')}  sha: {summary.get('commit_sha')}")
    if summary.get("pytest", {}).get("counts"):
        print(f"pytest: {summary['pytest']['counts']}  exit_code: {summary['pytest']['exit_code']}")
    for reason in summary["reasons"]:
        print(f"  - {reason}")
    return code


def _cmd_evidence_verify(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    if not run_dir.is_dir():
        print(f"not a directory: {run_dir}", file=sys.stderr)
        return EXIT_USAGE
    result = verify_manifest(run_dir)
    print(json.dumps(result.to_json(), indent=2))
    print("evidence: OK" if result.ok else "evidence: FAILED")
    return EXIT_OK if result.ok else EXIT_FAILED


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anything-can-traceable")
    sub = parser.add_subparsers(dest="command", required=True)

    pre = sub.add_parser("preflight", help="verify host tools, Docker and Harbor")
    pre.add_argument("--json", action="store_true", help="also print the full JSON result")
    pre.add_argument("--engine", choices=("auto", "docker", "podman"), default="auto",
                     help="container engine to probe (default: auto)")
    pre.set_defaults(func=_cmd_preflight)

    base = sub.add_parser("baseline", help="baseline operations")
    base_sub = base.add_subparsers(dest="baseline_command", required=True)
    bv = base_sub.add_parser("verify", help="establish and verify the Click baseline in Docker")
    bv.add_argument("--config", required=True, help="path to config.toml")
    bv.set_defaults(func=_cmd_baseline_verify)

    ev = sub.add_parser("evidence", help="evidence operations")
    ev_sub = ev.add_subparsers(dest="evidence_command", required=True)
    evv = ev_sub.add_parser("verify", help="verify a run directory against its manifest")
    evv.add_argument("--run", required=True, help="path to runs/<run_id>")
    evv.set_defaults(func=_cmd_evidence_verify)

    task = sub.add_parser("task", help="task package operations")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    tv = task_sub.add_parser("validate", help="statically validate a Harbor task package")
    tv.add_argument("--task", required=True, help="task package directory")
    tv.add_argument("--baseline-run", help="Phase 0 run dir for PASS_TO_PASS cross-checks")
    tv.set_defaults(func=_cmd_task_validate)
    tb = task_sub.add_parser("build", help="build a task package from a TOML spec")
    tb.add_argument("--spec", required=True, help="task spec TOML")
    tb.add_argument("--baseline-run", required=True, help="verified Phase 0 run directory")
    tb.add_argument("--out", required=True, help="output directory (package written to <out>/<task_id>)")
    tb.set_defaults(func=_cmd_task_build)

    ver = sub.add_parser("verify", help="mechanically verify a task package with real Harbor NOP/Oracle runs")
    ver.add_argument("--task", required=True, help="task package directory")
    ver.add_argument("--config", default="config.toml", help="path to config.toml (default: config.toml)")
    ver.set_defaults(func=_cmd_verify)

    repo = sub.add_parser("repo", help="repository intelligence (static, deterministic, no LLM)")
    repo_sub = repo.add_subparsers(dest="repo_command", required=True)
    ri = repo_sub.add_parser("index", help="index the verified baseline commit (cached)")
    ri.add_argument("--config", default=PROJECT_CONFIG_DEFAULT,
                    help=f"config path (default: {PROJECT_CONFIG_DEFAULT})")
    ri.add_argument("--no-fetch", action="store_true", help="do not fetch upstream; use the cached remote ref")
    ri.set_defaults(func=_cmd_repo_index)
    rs = repo_sub.add_parser("inspect", help="show one symbol, its members, references, tests and docs")
    rs.add_argument("--symbol", required=True, help="e.g. click.Context or click.core.Option.get_default")
    rs.add_argument("--source", action="store_true", help="include verbatim source from the baseline commit")
    rs.add_argument("--config", default=PROJECT_CONFIG_DEFAULT,
                    help=f"config path (default: {PROJECT_CONFIG_DEFAULT})")
    rs.set_defaults(func=_cmd_repo_inspect)
    rc = repo_sub.add_parser("context", help="build a verified, budgeted context bundle")
    rc.add_argument("--category", help="capability id, e.g. options")
    rc.add_argument("--module", help="e.g. click.termui")
    rc.add_argument("--symbol")
    rc.add_argument("--query", help="free-text keywords")
    rc.add_argument("--max-chars", type=int, help="context budget (default: config intelligence.max_context_chars)")
    rc.add_argument("--summary", action="store_true", help="print an overview instead of the full bundle")
    rc.add_argument("--record", action="store_true", help="store bundle + verification as a sealed evidence run")
    rc.add_argument("--config", default=PROJECT_CONFIG_DEFAULT,
                    help=f"config path (default: {PROJECT_CONFIG_DEFAULT})")
    rc.set_defaults(func=_cmd_repo_context)
    rsc = repo_sub.add_parser("screen", help="keyword/structural upstream screening (not proof of novelty)")
    rsc.add_argument("--query", required=True)
    rsc.add_argument("--config", default=PROJECT_CONFIG_DEFAULT,
                     help=f"config path (default: {PROJECT_CONFIG_DEFAULT})")
    rsc.set_defaults(func=_cmd_repo_screen)

    llm = sub.add_parser("llm", help="model provider utilities")
    llm_sub = llm.add_subparsers(dest="llm_command", required=True)
    lc = llm_sub.add_parser("check", help="send one minimal structured request to the configured provider")
    lc.add_argument("--config", default="config.toml")
    lc.set_defaults(func=_cmd_llm_check)

    audit = sub.add_parser("audit", help="independently audit one mechanically verified task")
    audit.add_argument("--config", default="config.toml")
    audit.add_argument("--run", required=True, help="source mechanical verification run directory or run ID")
    audit.add_argument("--task-id", help="task ID when the verification run contains multiple tasks")
    audit.set_defaults(func=_cmd_audit)

    mutate = sub.add_parser("mutate", help="mutate a mechanically passing reference in Docker")
    mutate.add_argument("--config", default=PROJECT_CONFIG_DEFAULT)
    mutate.add_argument("--run", required=True, help="source mechanical verification run ID or directory")
    mutate.add_argument("--attempts", type=int, help="maximum deterministic mutants to execute")
    mutate.add_argument("--min-score", type=float, help="minimum score for a required mutation policy")
    mutate.add_argument("--required", action="store_true", help="treat configured score policy as mandatory")
    mutate.set_defaults(func=_cmd_mutate)

    report = sub.add_parser("report", help="aggregate sealed generation and linked evidence runs")
    report.add_argument("--config", default=PROJECT_CONFIG_DEFAULT)
    report.add_argument("--run", action="append", required=True, help="generation or verification run ID; repeatable")
    report.set_defaults(func=_cmd_report)

    publish = sub.add_parser("publish", help="export only fully verified generated task packages")
    publish.add_argument("--config", default=PROJECT_CONFIG_DEFAULT)
    publish.add_argument("--run", required=True, help="sealed generation run ID")
    publish.add_argument("--out", required=True, help="new or empty export directory outside runs/")
    publish.set_defaults(func=_cmd_publish)

    gen = sub.add_parser("generate", help="autonomously generate mechanically verified feature tasks")
    gen.add_argument("--config", default="config.toml")
    gen.add_argument("--count", type=int, help="number of fully VERIFIED generated tasks to produce (default 1)")
    gen.add_argument("--pool-size", type=int, help="feature candidates to discover (default 8)")
    gen.add_argument("--max-candidates", type=int, help="candidate attempt budget (default from profile)")
    gen.add_argument("--attempt-budget", type=int, help="alias for --max-candidates")
    gen.add_argument("--repair-limit", type=int, help="repair attempts per stage (default 2)")
    gen.add_argument("--profile", choices=("constrained", "standard", "advanced"),
                     help="resource profile (default from config, else constrained)")
    gen.add_argument("--deadline-seconds", type=int, help="overall bounded execution deadline")
    gen.add_argument("--model-request-budget", type=int, help="maximum generation model requests")
    gen.add_argument("--resume", help="previous generation run directory to continue from")
    gen.add_argument("--revisit-rejected", action="store_true",
                     help="with --resume, reopen REJECTED candidates as new revisions in the new run")
    gen.add_argument("--resume-candidate", help="with --resume --revisit-rejected, reopen only this candidate ID")
    gen.add_argument("--cleanup-containers", action="store_true",
                     help="afterwards remove only Harbor containers named after this run's task ids")
    gen.set_defaults(func=_cmd_generate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    return args.func(args)
