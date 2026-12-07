"""Prompt builders. Each stage receives only the inputs listed in its `context_inputs` record."""

from __future__ import annotations

import json

SYSTEM = ("You are a senior Python engineer working on the pallets/click library at a fixed, verified commit. "
          "You only reply with one JSON object that matches the requested schema. Never include secrets, "
          "network access, shell commands or anything unrelated to the task.")


def _bundle_text(bundle: dict, include_tests: bool = True, max_chars: int = 14000) -> str:
    parts = []
    for s in bundle.get("symbols", []):
        parts.append(f"### {s['id']} ({s['path']}:{s['lines'][0]}-{s['lines'][1]}, {s['representation']})\n{s['text']}")
    for r in bundle.get("related", [])[:20]:
        parts.append(f"- member {r['id']} {r.get('signature') or ''} ({r['lines'][0]}-{r['lines'][1]})")
    if include_tests:
        for t in bundle.get("tests", []):
            if "text" in t:
                parts.append(f"### existing test {t['node_id']}\n{t['text']}")
    for d in bundle.get("documentation", []):
        body = d.get("text") or d.get("summary") or ""
        parts.append(f"### doc {d['path']}:{d['lines'][0]}-{d['lines'][1]} {d['title']}\n{body}")
    return "\n\n".join(parts)[:max_chars]


def discovery(capability: dict, bundle: dict, per_area: int, avoid: list[str]) -> list[dict]:
    allowed = []
    for s in bundle.get("symbols", []):
        allowed.append({"symbol": s["id"], "path": s["path"], "start_line": s["lines"][0],
                        "end_line": s["lines"][1]})
    allowed_text = json.dumps(allowed, indent=1)
    user = f"""Propose {per_area} NEW, self-contained feature-development tasks for Click 8.5.1 in the capability area
"{capability['title']}" (id: {capability['id']}).

Rules:
- A feature adds new public behaviour (new function, new parameter, new method, new attribute or a clearly new
  behaviour). NOT a bug fix, rename/alias, implementation cleanup, or change to an existing function's already
  documented behaviour.
- Must be implementable by editing 1-3 existing files under src/click/ and testable offline with pytest.
- Small and precise: under 150 changed lines; no dependencies on another proposed task.
- Do not propose these already-claimed ideas: {json.dumps(avoid)}
- CRITICAL: every source reference MUST be copied EXACTLY from the ALLOWED REFERENCES JSON below. Do not invent
  symbols, paths or line numbers. Use only those symbols as evidence.
- public_api_changes[].name must be a genuinely NEW qualified name. For a new parameter use
  "existing.Function.__init__:new_parameter". Never name an existing function/method as a new function.
- If no genuinely new feature can be grounded in the context, still return the required number by choosing small
  missing convenience behaviour, but never claim an existing API is new.

ALLOWED REFERENCES (the complete allowlist):
{allowed_text}

Repository context (verbatim from the verified baseline):
{_bundle_text(bundle, include_tests=False, max_chars=9000)}

Reply with JSON: {"{"}{{"candidates": [{{"title", "capability": "{capability['id']}", "motivation", "current_behaviour",
"proposed_behaviour", "source_references": [{{"path", "symbol", "start_line", "end_line", "claim"}}],
"public_api_changes": [{{"name", "kind": "new_function|new_parameter|new_method|new_class|new_attribute|behaviour_change",
"description"}}], "acceptance_criteria": [..], "backward_compatibility", "complexity": "low|medium|high",
"novelty_justification", "regression_risks": [..], "target_files": ["src/click/..."],
"depends_on_other_tasks": false, "requires_network_or_credentials": false}}]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def novelty_review(candidate: dict, upstream_hits: dict, baseline_hits: list[dict]) -> list[dict]:
    user = f"""Decide whether this proposed Click feature ALREADY EXISTS, either in the Click 8.5.1 baseline or in the
newer upstream main branch. Base your answer only on the evidence below. "already_exists" requires DIRECT evidence
that the same proposed public behaviour and interface exist. Merely seeing a related symbol, a generic signature
change, an import, a type annotation, or a changelog entry is NOT enough. If the exact behaviour is not demonstrated,
answer "uncertain". Do not extrapolate from a symbol being "active" or "capable" in the codebase.

Candidate:
{json.dumps({k: candidate[k] for k in ('title', 'proposed_behaviour', 'public_api_changes')}, indent=1)}

Baseline symbols with similar names (signature + docstring excerpt):
{json.dumps(baseline_hits, indent=1)[:5000]}

Upstream changes matching the candidate's keywords (titles/ids/changelog text only):
{json.dumps(upstream_hits, indent=1)[:5000]}

Reply with JSON: {{"verdict": "novel|already_exists|uncertain", "reasoning": "...", "concerns": [..]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def specification(candidate: dict, bundle: dict) -> list[dict]:
    user = f"""Turn this accepted feature candidate into a precise, implementation-neutral task specification for a
developer who will implement it in Click 8.5.1. Every acceptance criterion must be independently testable through
Click's public API. Do not prescribe internal implementation details. Do not include code solutions.

Candidate:
{json.dumps(candidate, indent=1)}

Relevant baseline source and docs (verbatim):
{_bundle_text(bundle, include_tests=False, max_chars=10000)}

Reply with JSON: {{"title", "problem_statement", "current_behaviour", "required_behaviour",
"public_interface": [{{"name", "signature", "description"}}], "acceptance_criteria": [{{"id": "AC1", "text"}}, ...],
"boundary_conditions": [..], "error_behaviour": [..], "backward_compatibility": [..], "out_of_scope": [..]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def tests_code(spec: dict, bundle: dict, diagnostics: str | None = None) -> list[dict]:
    criteria = ", ".join(ac["id"] for ac in spec["acceptance_criteria"])
    user = f"""Write ONE small pytest Python module for the frozen specification below.

Rules:
- Output only Python source. You may wrap it in one ```python fence, but no prose before or after it.
- Keep the module under 80 lines and 4000 characters. Use 1-3 test functions. Stop after the last complete function.
- Never repeat imports, tests, comments, or the specification in the output.
- Immediately before each `test_...` function, add exactly one comment: `# Covers: AC1` or
  `# Covers: AC1, AC2`. After `# Covers:` use only exact IDs from this list, never descriptions: {criteria}.
- No network, credentials, subprocess, socket, http/urllib, os.system, eval/exec, or writes outside tmp_path.
- Test function parameters are pytest fixture names. Use only these built-in fixtures: tmp_path, tmp_path_factory,
  monkeypatch, capsys, capfd, caplog, recwarn. Do not invent fixtures such as `group_class` or `cmd`.
- Every non-builtin name must be imported or defined in this module. Use `import click` before referring to `click`.
- Before returning, check every AC has a test, every test has its exact `# Covers:` comment, imports resolve, and
  no test function requests an undefined fixture.
- Do not import the new API at module level; access it inside test functions so baseline collection succeeds.
- Every test must fail on baseline because the feature is absent, except a test deliberately checking a listed
  backward-compatibility rule. Do not include vacuous tests that already pass without testing the new behaviour.
- Use only public Click behaviour and pytest.

Specification:
{json.dumps(spec, indent=1)}

Short baseline excerpts:
{_bundle_text(bundle, include_tests=True, max_chars=3500)}
{('Previous diagnostics to fix:' + chr(10) + diagnostics) if diagnostics else ''}
If diagnostics name an undefined pytest fixture, remove that parameter and construct the object in the test or use a
listed built-in fixture. If diagnostics name an undefined name, add the required import or definition. If an AC is
uncovered, add a focused behavior test for it; do not claim coverage by renaming or duplicating an unrelated test.
"""
    return [{"role": "system", "content": "You return only a complete, syntactically valid Python module."},
            {"role": "user", "content": user}]


def tests(spec: dict, bundle: dict, diagnostics: str | None = None) -> list[dict]:
    user = f"""Write a pytest module that tests the NEW behaviour required by this frozen specification for Click 8.5.1.
You do NOT have the implementation; test only the specified public behaviour.

Hard rules:
- Use 1-4 small tests. Keep the entire Python module under 8000 characters.
- Import only: click, click.testing, pytest, pathlib, typing and Python standard-library helpers when necessary.
- No network, credentials, subprocess, socket, http, urllib, os.system, eval/exec, or broad file writes.
- Do NOT import the new API at module level. Access it inside test functions.
- Map every acceptance criterion to at least one exact test function name.
- Every test must FAIL cleanly at runtime on the baseline; collection must succeed.
- Keep assertions behavioural and public; don't assert private internals or exact wrapping.
- CRITICAL JSON: put the complete Python module in the single `source` string. Escape every newline as `\\n`
  and every quote as `\"`. Do not put prose before or after the JSON object.

Specification:
{json.dumps(spec, indent=1)}

Relevant baseline source, existing tests and docs (short excerpts only):
{_bundle_text(bundle, include_tests=True, max_chars=5000)}
{('Previous attempt was rejected. Diagnostics:' + chr(10) + diagnostics) if diagnostics else ''}

Reply with JSON: {{"filename": "test_<short_name>.py", "source": "<complete python module>",
"criteria_mapping": {{"AC1": ["test_name", ...], ...}}}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def solution(spec: dict, files: dict[str, str], bundle: dict, diagnostics: str | None = None) -> list[dict]:
    listing = "\n\n".join(f"===== FILE {path} (excerpt of relevant region with line numbers) =====\n{text}"
                          for path, text in files.items())
    user = f"""Implement this frozen specification in Click 8.5.1 by editing source files under src/click/.

Rules:
- Return edits as JSON. Each edit is either
  {{"path": "src/click/x.py", "operation": "replace", "search": "<exact, unique existing text>", "replace": "<new text>"}}
  or {{"path": "src/click/new_module.py", "operation": "create", "content": "<full file>"}}.
- "search" must be copied EXACTLY (including indentation) from the file excerpts below, must occur exactly once in
  the file, and should span a few whole lines. Do not include the line-number prefixes.
- Only edit src/click/**/*.py. Never touch tests, pyproject.toml, docs or any verifier/reward files.
- Keep existing behaviour backward compatible unless the specification says otherwise. Follow Click's style,
  add type annotations and docstrings for new public API, and export new public names where Click exports
  similar ones (e.g. src/click/__init__.py) when the specification requires `click.<name>`.

Specification:
{json.dumps(spec, indent=1)}

Source files:
{listing}

Further baseline context:
{_bundle_text(bundle, include_tests=False, max_chars=6000)}
{('Your previous implementation was rejected. Diagnostics:' + chr(10) + diagnostics) if diagnostics else ''}

Reply with JSON: {{"summary": "...", "edits": [...]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
