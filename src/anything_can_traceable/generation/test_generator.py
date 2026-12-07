"""Independent feature-test generation from the frozen specification (no solution in context)."""

from __future__ import annotations

import ast
import re
import sys

from ..llm import prompts
from ..llm.schemas import TESTS_SCHEMA, TEST_PLAN_SCHEMA, SchemaError
from ..intelligence.ast_index import module_name
from . import test_dsl
from .identifiers import evidence_id
from ..verification.verifier import BROKEN_TEST_ERRORS

FORBIDDEN_MODULES = {"socket", "subprocess", "urllib", "http", "requests", "ftplib", "smtplib", "ssl", "ctypes",
                     "multiprocessing", "asyncio.subprocess", "webbrowser", "telnetlib", "xmlrpc", "imaplib",
                     "poplib", "pty", "signal"}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input"}
FORBIDDEN_ATTRS = {"system", "popen", "spawnl", "spawnv", "execv", "execl", "fork", "kill", "remove", "unlink",
                   "rmtree", "chmod", "chown"}
RESERVED_FILES = {"test.sh", "verifier.py", "act_pytest_recorder.py", "act_meta.json", "fail_to_pass.json",
                  "pass_to_pass.json"}


def static_check(filename: str, source: str, mapping: dict, spec: dict, baseline_names) -> list[str]:
    """AST-only checks (the module is parsed, never imported or executed on the host)."""
    problems: list[str] = []
    if filename in RESERVED_FILES or not re.fullmatch(r"test_[a-z0-9_]{1,60}\.py", filename):
        problems.append(f"invalid test filename {filename!r}")
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"syntax error: {exc.msg} at line {exc.lineno}"]
    tests = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name.startswith("test_")]
    if not tests:
        problems.append("no test functions")
    if len(tests) != len(set(tests)):
        problems.append("duplicate test function names")
    # Catch the two common model failures before spending Docker/model time: unresolved test
    # parameters (pytest interprets these as fixture names) and names used without imports.
    declared = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    imports = {a.asname or a.name.split('.')[0] for n in ast.walk(tree)
               if isinstance(n, ast.Import) for a in n.names}
    imports |= {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    builtins = set(__builtins__) if isinstance(__builtins__, dict) else set(dir(__builtins__))
    allowed_fixtures = {"tmp_path", "tmp_path_factory", "monkeypatch", "capsys", "capfd", "caplog", "recwarn"}
    for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name.startswith("test_")):
        for arg in fn.args.args + fn.args.kwonlyargs:
            if arg.arg not in allowed_fixtures and arg.arg not in declared:
                problems.append(f"unknown pytest fixture {arg.arg!r} in {fn.name}; use a built-in fixture or define it")
    loaded = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    assigned = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    arguments = {a.arg for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 for a in n.args.args + n.args.kwonlyargs}
    defined = declared | imports | builtins | assigned | arguments | {"pytest"}
    for name in sorted(loaded - defined):
        problems.append(f"undefined name {name!r}; add a module import or define it before use")
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for mod in mods:
                root = mod.split(".")[0]
                if mod in FORBIDDEN_MODULES or root in FORBIDDEN_MODULES:
                    problems.append(f"forbidden import {mod}")
                elif root not in ("click", "pytest") and root not in stdlib:
                    problems.append(f"non-stdlib import {mod}")
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                problems.append(f"forbidden call {func.id}()")
            if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_ATTRS:
                problems.append(f"forbidden call .{func.attr}()")
    for node in tree.body:
        # New API imported at module level would break collection on the baseline.
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("click"):
            for alias in node.names:
                if not baseline_names(f"{node.module}.{alias.name}"):
                    problems.append(f"module-level import of {node.module}.{alias.name}, which does not exist "
                                    "at baseline; import it inside the test")
    ac_ids = {ac["id"] for ac in spec["acceptance_criteria"]}
    missing = sorted(ac_ids - set(mapping))
    if missing:
        problems.append(f"acceptance criteria without tests: {missing}")
    unknown = sorted({t for names in mapping.values() for t in names} - set(tests))
    if unknown:
        problems.append(f"criteria mapping names unknown tests: {unknown}")
    return problems


def baseline_failure_problems(ids: list[str], outcomes: dict[str, str], messages: dict[str, str]) -> list[str]:
    """Each generated test must fail (not error/skip/pass) on the unmodified baseline, for behavioural reasons."""
    problems = []
    for node_id in ids:
        outcome = outcomes.get(node_id, "not_run")
        if outcome == "passed":
            problems.append(f"{node_id} PASSES on the baseline (feature exists or the test is vacuous)")
        elif outcome != "failed":
            problems.append(f"{node_id} has outcome {outcome} on the baseline (must be a clean failure)")
        elif re.match(rf"^({'|'.join(BROKEN_TEST_ERRORS)})\b", messages.get(node_id, "")):
            problems.append(f"{node_id} fails with a broken-test error: {messages[node_id][:160]}")
    return problems


def source_from_reply(reply: str) -> str:
    text = reply.strip()
    fences = list(re.finditer(r"```(?:python|py)?\s*\n(.*?)```", text, re.IGNORECASE | re.DOTALL))
    if fences:
        if len(fences) != 1:
            raise SchemaError("reply must contain exactly one Python code fence")
        text = fences[0].group(1).strip()
    elif text.startswith("```"):
        raise SchemaError("reply contains an unterminated Python code fence")
    source = text + "\n"
    try:
        tree = ast.parse(source)
        compile(tree, "<generated-tests>", "exec")
    except SyntaxError as exc:
        raise SchemaError(f"syntax error: {exc.msg} at line {exc.lineno}") from exc
    return source


def criteria_from_source(source: str, spec: dict) -> dict[str, list[str]]:
    mapping = {ac["id"]: [] for ac in spec["acceptance_criteria"]}
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise SchemaError(f"syntax error: {exc.msg} at line {exc.lineno}") from exc
    lines = source.splitlines()
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name.startswith("test_")]
    for fn in sorted(functions, key=lambda n: n.lineno):
        criteria: list[str] = []
        # Prefer an explicit annotation in the function body; otherwise accept one immediately before its def/decorators.
        body_start = max(0, fn.lineno - 1)
        body_end = min(len(lines), getattr(fn, "end_lineno", fn.lineno) or fn.lineno)
        for line in lines[body_start:body_end]:
            match = re.fullmatch(r"\s*#\s*Covers:\s*(.*)\s*", line, re.I)
            if match:
                criteria += [x.strip() for x in match.group(1).split(",") if x.strip()]
        if not criteria:
            prefix_start = max(0, fn.lineno - 6)
            for line in reversed(lines[prefix_start:body_start]):
                if line.strip().startswith(("def ", "async def ", "@")):
                    continue
                match = re.fullmatch(r"\s*#\s*Covers:\s*(.*)\s*", line, re.I)
                if match:
                    criteria = [x.strip() for x in match.group(1).split(",") if x.strip()]
                    break
                if line.strip() and not line.lstrip().startswith('"""'):
                    break
        if not criteria:
            raise SchemaError(f"{fn.name} has no '# Covers: ACn' comment in its function or immediately before it")
        for criterion in criteria:
            if criterion not in mapping:
                raise SchemaError(f"unknown acceptance criterion {criterion!r} for {fn.name}")
            if fn.name not in mapping[criterion]:
                mapping[criterion].append(fn.name)
    missing = [k for k, v in mapping.items() if not v]
    if missing:
        raise SchemaError(f"criteria without tests: {missing}")
    return mapping


def test_filename(spec: dict) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", spec["title"].lower()).strip("_")[:45]
    return f"test_{slug}.py"


def relevant_test_symbols(bundle: dict, spec: dict) -> dict[str, dict]:
    """Expose only public baseline symbols named by, or enclosing, the frozen public interface."""
    interface_parts = {part for item in spec.get("public_interface", [])
                       for part in re.split(r"[^A-Za-z0-9_]+", item.get("name", "")) if part}
    # Parent classes are useful construction targets for a newly requested method.
    relevant = {}
    for symbol in bundle.get("symbols", []):
        if not symbol.get("is_public", True):
            continue
        components = set(symbol["id"].split("."))
        if components & interface_parts:
            ref = evidence_id("symbol", symbol["id"])
            relevant[ref] = symbol
    return relevant


def generate_tests(spec: dict, bundle: dict, client, baseline_names, diagnostics: str | None = None):
    if client.settings.provider == "ollama":
        refs = relevant_test_symbols(bundle, spec)
        symbols = {ref: {"id": s["id"], "module": module_name(s["path"]) or "click",
                         "qualname": s["id"]} for ref, s in refs.items()}
        model_bundle = dict(bundle)
        model_bundle["symbols"] = [{**s, "id": ref} for ref, s in refs.items()]
        def check(plan):
            test_dsl.validate_plan(plan, {a["id"] for a in spec["acceptance_criteria"]}, set(symbols))
        plan, records = client.complete_json("test_plan", prompts.test_plan(spec, model_bundle, diagnostics),
                                              TEST_PLAN_SCHEMA, check)
        source, mapping = test_dsl.compile_plan(plan, spec, symbols)
        reply = {"filename": test_filename(spec), "source": source, "criteria_mapping": mapping}
        problems = static_check(reply["filename"], source, reply["criteria_mapping"], spec, baseline_names)
        if problems:
            raise SchemaError("; ".join(problems[:8]))
        return reply, records
    def check(reply):
        reply["source"] = source_from_reply(reply["source"])
        problems = static_check(reply["filename"], reply["source"], reply["criteria_mapping"], spec, baseline_names)
        if problems:
            raise SchemaError("; ".join(problems[:8]))
    return client.complete_json("tests", prompts.tests(spec, bundle, diagnostics), TESTS_SCHEMA, check)
