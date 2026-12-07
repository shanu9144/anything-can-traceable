"""Prompt builders. Each stage receives only the inputs listed in its `context_inputs` record."""

from __future__ import annotations

import json

from ..generation.identifiers import evidence_id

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
        allowed.append({"evidence_id": evidence_id("symbol", s["id"]), "kind": "source_symbol",
                        "summary": s.get("signature") or s["id"]})
    for path in sorted({s["path"] for s in bundle.get("symbols", [])}):
        allowed.append({"evidence_id": evidence_id("file", path), "kind": "source_file", "summary": path})
    allowed_text = json.dumps(allowed, indent=1)
    user = f"""Propose {per_area} NEW, self-contained feature-development tasks for Click 8.5.1 in the capability area
"{capability['title']}" (id: {capability['id']}).

Rules:
- A feature adds new public behaviour (new function, new parameter, new method, new attribute or a clearly new
  behaviour). NOT a bug fix, rename/alias, implementation cleanup, or change to an existing function's already
  documented behaviour.
- Prefer additive public utility extensions, isolated public methods, standalone behaviour extensions, and small
  parameter-type additions. Prefer one source file and one or two implementation symbols. Avoid foundational edits
  to option parsing, command lifecycle, or shared help generation in constrained discovery.
- Must be implementable by editing 1-2 existing files under src/click/ and testable offline with pytest.
- Acceptance criteria must describe observable runtime behavior. Put any documentation request in the separate
  `documentation_deliverables` list, not in `acceptance_criteria`; this recovery uses a source-only patch policy.
- Small and precise: under 150 changed lines; no dependencies on another proposed task.
- Do not propose these already-claimed ideas: {json.dumps(avoid)}
- ALLOWED REFERENCES contains two different ID types. `source_references[].evidence_id` MUST be copied from an
  entry whose kind is `source_symbol` (IDs begin with `S-`). A `source_file` ID (begins with `F-`) is NEVER valid
  in `source_references`.
- `target_files[]` MUST contain only IDs from entries whose kind is `source_file` (IDs begin with `F-`). A
  `source_symbol` ID is NEVER valid in `target_files`.
- Copy IDs exactly; do not generate paths, symbol names or line numbers. If unsure, return no candidate.
- public_api_changes[].name must be a genuinely NEW qualified name. For a new parameter use
  "existing.Function.__init__:new_parameter". Never name an existing function/method as a new function.
- If no genuinely new feature can be grounded in the context, return fewer candidates (including none). Never invent
  missing behaviour to fill the requested pool.
- State the exact current behaviour separately from the requested behaviour. Explain the new mechanism or public
  capability that distinguishes the proposal from existing features.

ALLOWED REFERENCES (the complete allowlist):
{allowed_text}

Repository context (verbatim from the verified baseline):
{_bundle_text(bundle, include_tests=False, max_chars=9000)}

Reply with JSON: {"{"}{{"candidates": [{{"title", "capability": "{capability['id']}", "motivation", "current_behaviour",
"proposed_behaviour", "source_references": [{{"evidence_id", "claim"}}],
"public_api_changes": [{{"name", "kind": "new_function|new_parameter|new_method|new_class|new_attribute|behaviour_change",
"description"}}], "acceptance_criteria": [..], "backward_compatibility", "complexity": "low|medium|high",
"novelty_justification", "regression_risks": [..], "target_files": ["<provided source file evidence_id>"],
"depends_on_other_tasks": false, "requires_network_or_credentials": false,
"documentation_deliverables": []}}]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def novelty_review(candidate: dict, upstream_hits: dict, baseline_hits: list[dict], baseline_context: dict) -> list[dict]:
    user = f"""Decide whether this proposed Click feature ALREADY EXISTS, either in the Click 8.5.1 baseline or in the
newer upstream main branch. Base your answer only on the evidence below. "already_exists" requires DIRECT evidence
that the same proposed public behaviour and interface exist. Compare the mechanism and user-observable behaviour,
not just API names. Functionally equivalent behavior through an existing interface counts as already existing even
when the proposed API name is new. An explicit pair or configuration path may satisfy behavior that is not automatic.
Use "novel" only when evidence demonstrates a distinct new capability and explain how it differs. If evidence is
insufficient or the current/requested behaviour comparison is vague, answer "uncertain". Never infer novelty from
the absence of a name.

Candidate:
{json.dumps({k: candidate[k] for k in ('title', 'proposed_behaviour', 'public_api_changes')}, indent=1)}

Baseline symbols with similar names (signature + docstring excerpt):
{json.dumps(baseline_hits, indent=1)[:5000]}

Upstream changes matching the candidate's keywords (titles/ids/changelog text only):
{json.dumps(upstream_hits, indent=1)[:5000]}

Relevant baseline source, public API docs, and existing tests (direct evidence):
{json.dumps(baseline_context, indent=1)[:7000]}

Reply with JSON: {{"verdict": "novel|already_exists|uncertain", "reasoning": "...", "concerns": [..]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def specification(candidate: dict, bundle: dict, host_contract: dict | None = None) -> list[dict]:
    user = f"""Refine this accepted feature candidate into behavioral requirements for Click 8.5.1.
Return only the fields in the strict response schema. Do not generate baseline identity, source references, symbol
names, signatures, permitted edits, implementation boundaries or acceptance IDs; those are supplied by the host.
Do not prescribe internal implementation details or include code solutions.

The `requirements` array must contain exactly one item for every candidate acceptance criterion. Copy each original
criterion verbatim into `candidate_requirement` exactly once; never omit, merge, weaken or silently replace one.
For each item, provide an executable public-API acceptance requirement, a concrete scenario, and its expected
observable outcome. Runtime requirements must be testable without reading documentation or source text. Put any
documentation request only in `documentation_deliverables`; this experiment has a source-only implementation policy,
so any non-empty documentation deliverable will invalidate this candidate rather than be discarded.
`proposed_behaviour` must explain the feature in behavior terms and remain within the candidate's stated scope.

Candidate:
{json.dumps(candidate, indent=1)}

Verified host-owned interface and edit facts (do not alter or regenerate them):
{json.dumps(host_contract or {}, indent=1)}

Relevant baseline source and docs (verbatim):
{_bundle_text(bundle, include_tests=False, max_chars=10000)}
"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def tests_code(spec: dict, bundle: dict, diagnostics: str | None = None) -> list[dict]:
    criteria = "\n".join(f"- {ac['id']}: {ac['text']}" for ac in spec["acceptance_criteria"])
    user = f"""Write ONE small pytest Python module for the frozen specification below.

Rules:
- Output only Python source. You may wrap it in one ```python fence, but no prose before or after it.
- Keep the module under 100 lines and 6000 characters. Write one focused test function per acceptance criterion;
  combine criteria only when the same concrete observable behavior directly proves each one.
- Never repeat imports, tests, comments, or the specification in the output.
- Immediately before each `test_...` function, add exactly one comment `# Covers: ACn` with the exact criterion ID(s).
  Every criterion below must be mapped to a real assertion in at least one test:
{criteria}
- No network, credentials, subprocess, socket, http/urllib, os.system, eval/exec, or writes outside tmp_path.
- Test function parameters are pytest fixture names. Use only these built-in fixtures: tmp_path, tmp_path_factory,
  monkeypatch, capsys, capfd, caplog, recwarn. Do not invent fixtures such as `group_class` or `cmd`.
- Every non-builtin name must be imported or defined in this module. Use `import click` before referring to `click`.
- Before returning, check every AC has a test, every test has its exact `# Covers:` comment, imports resolve, and
  no test function requests an undefined fixture.
- Tests must exercise Click's public API. Never define a test-local replacement/subclass/mock that implements the
  behavior being requested; that would test your own code instead of Click. Do not make the test pass by spelling
  out the expected behavior in a helper class or monkeypatch.
- For each criterion, identify the exact public call and observable result it describes. Assert that result using
  Click's real classes/functions. Keep baseline failures behavioral and clean; do not rely on NameError/import errors.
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
uncovered, add a focused behavior test for its stated public behavior; do not claim coverage by renaming, duplicating,
mocking, or defining the feature in the test itself.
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


def test_plan(spec: dict, bundle: dict, diagnostics: str | None = None) -> list[dict]:
    ids = [s["id"] for s in bundle.get("symbols", [])]
    user = f"""Produce a typed JSON pytest test plan. Do not write Python code.
Each scenario covers one or more acceptance criteria using direct behavior on the real Click API. Never define a
local class, mock or helper that implements the requested behavior. Every scenario must cause a behavioral failure
on baseline, not a syntax/import/NameError failure.

Available host-assigned source symbol IDs (select exactly; no paths or line numbers):
{json.dumps(ids)}

Acceptance criteria (host-assigned IDs):
{json.dumps(spec['acceptance_criteria'], indent=1)}

Operations are call, construct, method, cli, assert_return, assert_output, assert_exit_code, assert_raises,
assert_attribute. Values must be JSON literals or {{"ref":"local_name"}}. Use only locally stored results.
Each criterion must be covered by at least one scenario. Prefer simple plans (at most three steps per scenario).
Relevant baseline context:
{_bundle_text(bundle, include_tests=True, max_chars=2800)}
{('Repair only the plan errors: ' + diagnostics) if diagnostics else ''}

Return JSON with shape {{"scenarios":[{{"criteria":["AC1"],"steps":[{{"op":"call","target_id":"<provided-id>","args":[],"kwargs":{{}},"store":"result"}},{{"op":"assert_return","actual":"result","expected":null}}]}}]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def solution(spec: dict, files: dict[str, str], bundle: dict, diagnostics: str | None = None) -> list[dict]:
    listing = "\n\n".join(f"===== FILE {path} (excerpt of relevant region with line numbers) =====\n{text}"
                          for path, text in files.items())
    symbol_ids = [{"symbol_id": evidence_id("symbol", s["id"]), "symbol": s["id"],
                   "path": s["path"], "lines": s["lines"], "ast_kind": s.get("ast_kind"),
                   "signature": s.get("ast_signature") or s.get("signature"),
                   "permitted_operations": s.get("permitted_operations", [])} for s in bundle.get("symbols", [])
                  if s["path"] in files and (not bundle.get("_allowed_symbol_ids") or
                     evidence_id("symbol", s["id"]) in bundle["_allowed_symbol_ids"])]
    user = f"""Implement this frozen specification in Click 8.5.1 by editing source files under src/click/.

Rules:
- Prefer edits targeted by host-assigned symbol_id from the allowlist below. Each symbol's `permitted_operations`
  was derived from the actual AST node type; use only an operation listed for that exact ID. A class ID never
  supports `replace_function_body`; target a method ID for a method-body change.
  {{"operation": "replace_function_body", "symbol_id": "<provided id>", "body": "<function body without indentation>"}}
  {{"operation": "add_parameter", "symbol_id": "<function/method id>", "parameter": "name",
   "default": null, "annotation": "str | None"}}
  {{"operation": "insert_after_symbol", "symbol_id": "<provided id>", "block": "<small Python block>"}}
  {{"operation": "insert_class_member", "symbol_id": "<class id>", "block": "<method definition(s)>"}}.
  Keep signatures and decorators unchanged for body replacements. Use the smallest relevant callable. Add public
  constructor parameters only with `add_parameter`, using the exact callable and parameter in the frozen
  implementation contract. Preserve the positional/keyword calling form in the frozen signature.
  The host resolves the file from the symbol ID. Do not provide a path for symbol edits; do not edit outside the
  host symbol allowlist.
- Legacy edits are also accepted only when bounded to allowed files. Each is either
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

Frozen implementation/API contract (preserve this callable and parameter exactly):
{json.dumps(bundle.get("implementation_contract", []), indent=1)}

Host-resolved symbol allowlist (IDs are the only valid symbol references):
{json.dumps(symbol_ids, indent=1)}

Source files:
{listing}

Further baseline context:
{_bundle_text(bundle, include_tests=False, max_chars=6000)}

Relevant dependency, inheritance, and public API evidence:
{json.dumps(bundle.get("implementation_dependencies", {}), indent=1)[:4000]}
{('Your previous implementation was rejected. Diagnostics:' + chr(10) + diagnostics) if diagnostics else ''}

Reply with JSON: {{"summary": "...", "edits": [...]}}"""
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
