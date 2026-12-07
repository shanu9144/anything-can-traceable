"""Phase 3 unit tests. ALL model replies here are SIMULATED (fake transport / scripted stubs); no real model calls
and no Harbor execution happen in this file."""

from __future__ import annotations

import json
import hashlib
import subprocess
from pathlib import Path

import pytest

from anything_can_traceable.evidence import RunRecorder, verify_manifest
from anything_can_traceable.generation import models as M
from anything_can_traceable.generation import discovery, novelty, specification, test_generator
from anything_can_traceable.generation.pipeline import GenerationRun, GenerationSettings, load_previous
from anything_can_traceable.generation.solution_generator import EditError, Workspace, symbol_edit_contract
from anything_can_traceable.llm import client as C
from anything_can_traceable.llm import StageModelRouter
from anything_can_traceable.llm import prompts
from anything_can_traceable.llm.schemas import CANDIDATES_SCHEMA, SchemaError, extract_json, validate

SECRET = "sk-or-test-SECRET-value-1234567890"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for name in ("EXPLABS_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ACT_LLM_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(C.time, "sleep", lambda s: None)


def settings(tmp_path, **kw):
    env = tmp_path / ".env"
    env.write_text(f"LLM_API_KEY={SECRET}\nLLM_BASE_URL=https://openrouter.ai/api/v1\n"
                   "LLM_MODEL=openrouter/free\nEXPLABS_API_KEY=xpl-unused\n")
    return C.LLMSettings(env_file=env, **kw)


def reply(content, status=200, usage=None, headers=None):
    body = {"id": "gen-1", "model": "vendor/model", "choices": [{"message": {"content": content}}]}
    if usage:
        body["usage"] = usage
    return status, headers or {}, json.dumps(body)


class FakeTransport:
    """SIMULATED provider: returns scripted responses and captures requests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, url, headers, payload, timeout):
        self.requests.append((url, headers, payload))
        return self.responses.pop(0)


SCHEMA = {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}}


# ------------------------------------------------------------------ LLM config/client


def test_missing_credentials_fail_explicitly(tmp_path):
    with pytest.raises(C.LLMConfigError, match="LLM_API_KEY"):
        C.resolve(C.LLMSettings(env_file=tmp_path / "absent.env"))


def test_gateway_endpoint_and_key_resolution(tmp_path):
    endpoint, key = C.resolve(settings(tmp_path))
    assert endpoint.base_url == "https://openrouter.ai/api/v1" and endpoint.model == "openrouter/free"
    assert key == SECRET  # EXPLABS_API_KEY left in the file is not read
    with pytest.raises(C.LLMConfigError):
        C.resolve(C.LLMSettings(base_url="http://evil.example", model="m", env_file=settings(tmp_path).env_file))


def test_request_shape_has_no_openrouter_only_fields_and_records_cost(tmp_path):
    records = []
    t = FakeTransport([reply('{"x": 3}', usage={"total_tokens": 9, "cost": 0.0, "is_byok": False},
                            headers={"X-Request-Id": "req-abc"})])
    client = C.LLMClient(settings(tmp_path, reasoning_effort="low"), sink=records.append, transport=t)
    client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    url, headers, payload = t.requests[0]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert set(headers) == {"Content-Type", "Authorization", "User-Agent"}
    assert payload["reasoning_effort"] == "low"
    assert not {"reasoning", "provider", "transforms", "route", "models", "plugins", "usage"} & set(payload)
    assert records[0].cost_usd == 0.0 and records[0].gateway_request_id == "req-abc"


def test_ollama_provider_does_not_require_or_send_a_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LLM_BASE_URL=http://127.0.0.1:11434/v1\nLLM_MODEL=qwen3.5:4b\n")
    t = FakeTransport([(200, {}, json.dumps({"model": "qwen3.5:4b", "message": {"content": '{"x": 5}'},
                                             "prompt_eval_count": 10, "eval_count": 2}))])
    client = C.LLMClient(C.LLMSettings(provider="ollama", env_file=env), transport=t)
    value, records = client.complete_json("local", [{"role": "user", "content": "q"}], SCHEMA)
    assert value == {"x": 5}
    assert t.requests[0][0] == "http://127.0.0.1:11434/api/chat"
    assert "Authorization" not in t.requests[0][1]
    assert t.requests[0][2]["think"] is False and t.requests[0][2]["format"] == SCHEMA
    assert records[0].usage == {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}


def test_valid_response_and_usage_recorded(tmp_path):
    records = []
    t = FakeTransport([reply('{"x": 3}', usage={"total_tokens": 9})])
    client = C.LLMClient(settings(tmp_path), sink=records.append, transport=t)
    value, recs = client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    assert value == {"x": 3} and recs[0].usage == {"total_tokens": 9} and recs[0].request_id == "gen-1"
    assert t.requests[0][2]["model"] == "openrouter/free"


def test_malformed_then_valid_is_retried(tmp_path):
    t = FakeTransport([reply("not json"), reply('```json\n{"x": "wrong"}\n```'), reply('{"x": 1}')])
    client = C.LLMClient(settings(tmp_path), transport=t)
    value, recs = client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    assert value == {"x": 1} and [r.status for r in recs] == ["invalid_response", "invalid_response", "ok"]
    assert "rejected by the validator" in t.requests[1][2]["messages"][-1]["content"]


def test_ollama_truncation_status_is_rejected_even_if_partial_content_is_valid_json(tmp_path):
    transport = FakeTransport([
        (200, {}, json.dumps({"model": "qwen2.5-coder:3b", "done": True, "done_reason": "length",
                             "message": {"content": '{"x": 1}'}})),
    ])
    client = C.LLMClient(C.LLMSettings(provider="ollama", base_url="http://127.0.0.1:11434/v1",
                                        model="qwen2.5-coder:3b", max_retries=0), transport=transport)
    with pytest.raises(C.LLMError, match="truncated"):
        client.complete_json("test_plan", [{"role": "user", "content": "return JSON"}], SCHEMA)


def test_stage_model_router_uses_configured_local_model_and_shared_budget():
    transport = FakeTransport([(200, {}, json.dumps({"model": "local-test-model", "done": True,
                                                     "message": {"content": '{"x": 1}'}}))])
    settings = C.LLMSettings(provider="ollama", base_url="http://127.0.0.1:11434/v1", model="default",
                             request_budget=2)
    router = StageModelRouter(settings, {"test_generation": "local-test-model"}, transport=transport)
    value, _ = router.complete_json("test_plan", [{"role": "user", "content": "q"}], SCHEMA)
    assert value == {"x": 1}
    assert transport.requests[0][2]["model"] == "local-test-model"
    assert router.describe()["stage_models"]["test_generation"] == "local-test-model"


def test_stage_model_router_enforces_remaining_global_budget_with_cumulative_stage_calls():
    transport = FakeTransport([
        (200, {}, json.dumps({"model": "local-test-model", "done": True, "message": {"content": '{"x": 1}'}})),
        (200, {}, json.dumps({"model": "local-test-model", "done": True, "message": {"content": '{"x": 2}'}})),
    ])
    settings = C.LLMSettings(provider="ollama", base_url="http://127.0.0.1:11434/v1", model="default",
                             request_budget=2)
    router = StageModelRouter(settings, {"test_generation": "local-test-model"}, transport=transport)
    assert router.complete_json("test_plan", [{"role": "user", "content": "q"}], SCHEMA)[0] == {"x": 1}
    assert router.complete_json("test_plan", [{"role": "user", "content": "q"}], SCHEMA)[0] == {"x": 2}
    assert router.requests_made == 2


def test_python_reply_extraction_discards_trailing_model_prose():
    source = test_generator.source_from_reply("```python\ndef test_x():\n    assert True\n```\nExplanation after code.")
    assert source == "def test_x():\n    assert True\n"
    with pytest.raises(SchemaError, match="syntax error"):
        test_generator.source_from_reply("```python\ndef test_x():\n    assert\n```\nExplanation")


def test_retry_limit_and_transient_errors(tmp_path):
    t = FakeTransport([reply("", status=429)] + [reply("nope")] * 3)
    client = C.LLMClient(settings(tmp_path, max_retries=3), transport=t)
    with pytest.raises(C.LLMError) as exc:
        client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    assert exc.value.category == "structured_response" and len(t.requests) == 4


def test_provider_error_not_retried_and_secret_redacted(tmp_path):
    records = []
    t = FakeTransport([(401, {}, json.dumps({"error": f"bad key {SECRET}"}))])
    client = C.LLMClient(settings(tmp_path), sink=records.append, transport=t)
    with pytest.raises(C.LLMError) as exc:
        client.complete_json("s", [{"role": "user", "content": f"echo {SECRET}"}], SCHEMA)
    assert exc.value.category == "provider" and SECRET not in str(exc.value)
    dumped = json.dumps([r.__dict__ for r in records])
    assert SECRET not in dumped and "REDACTED" in dumped
    assert t.requests[0][1]["Authorization"] == f"Bearer {SECRET}"  # only the wire request carries it


def test_request_budget(tmp_path):
    client = C.LLMClient(settings(tmp_path, request_budget=1), transport=FakeTransport([reply("bad"), reply("x")]))
    with pytest.raises(C.LLMError) as exc:
        client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    assert exc.value.category == "budget"


def test_reasoning_exhaustion_is_diagnosed_and_effort_sent(tmp_path):
    usage = {"completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 50}}
    t = FakeTransport([reply("", usage=usage), reply('{"x": 2}')])
    records = []
    client = C.LLMClient(settings(tmp_path, reasoning_effort="low"), sink=records.append, transport=t)
    value, _ = client.complete_json("s", [{"role": "user", "content": "q"}], SCHEMA)
    assert value == {"x": 2} and "hidden reasoning consumed" in records[0].error
    assert t.requests[0][2]["reasoning_effort"] == "low"


def test_schema_validation():
    validate({"candidates": []}, CANDIDATES_SCHEMA)
    with pytest.raises(SchemaError):
        validate({"candidates": [{}]}, CANDIDATES_SCHEMA)
    assert extract_json('prose {"a": 1} trailing') == {"a": 1}
    with pytest.raises(SchemaError):
        extract_json("no json here")


# ------------------------------------------------------------------ stubs for intelligence


class StubIntel:
    def __init__(self):
        self.symbols = {
            "click.utils.echo": {"path": "src/click/utils.py", "start_line": 10, "end_line": 40, "name": "echo",
                                 "is_public": True, "signature": "def echo(message=None)", "docstring": "Print.",
                                 "parameters": [{"name": "message"}]},
            "click.core.Option.__init__": {"path": "src/click/core.py", "start_line": 100, "end_line": 200,
                                           "name": "__init__", "is_public": True, "signature": "def __init__(self, x)",
                                           "docstring": None, "parameters": [{"name": "self"}, {"name": "x"}]},
        }
        self.upstream = {"sha": "u" * 40, "symbols": [
            {"id": "click.utils.format_size", "state": "added_upstream", "path": "src/click/utils.py",
             "lines": [1, 2], "signature": "def format_size(n)"}]}

    def resolve_symbol(self, name):
        return name if name in self.symbols else ("click.utils.echo" if name == "click.echo" else None)

    def screen(self, terms, limit=20):
        return {"access": "fetched", "upstream_sha": "u" * 40, "status": "screened", "limitation": "not proof",
                "symbols": [], "changelog_entries": [], "documentation_sections": []}


def proposal(**kw):
    data = {"title": "Add a quiet flag to echo output", "capability": "utilities", "motivation": "m",
            "current_behaviour": "c", "proposed_behaviour": "echo gains a quiet switch that suppresses output",
            "source_references": [{"path": "src/click/utils.py", "symbol": "click.utils.echo", "start_line": 12,
                                   "end_line": 20, "claim": "echo writes"}],
            "public_api_changes": [{"name": "click.utils.echo:quiet", "kind": "new_parameter", "description": "d"}],
            "acceptance_criteria": ["a", "b"], "backward_compatibility": "b", "complexity": "low",
            "novelty_justification": "n", "regression_risks": [], "target_files": ["src/click/utils.py"]}
    data.update(kw)
    return data


INVENTORY = {"src/click/utils.py", "src/click/core.py"}


def test_candidate_validation_accepts_good_proposal():
    problems, refs = discovery.validate_candidate(proposal(), StubIntel(), INVENTORY)
    assert problems == [] and refs[0]["symbol"] == "click.utils.echo" and refs[0]["lines"] == [10, 40]


@pytest.mark.parametrize("change, fragment", [
    ({"source_references": [{"path": "src/click/utils.py", "symbol": "click.nope"}]}, "not in baseline index"),
    ({"source_references": [{"path": "src/click/core.py", "symbol": "click.utils.echo"}]}, "is in src/click/utils.py"),
    ({"source_references": [{"path": "src/click/utils.py", "symbol": "click.utils.echo", "start_line": 500,
                             "end_line": 600}]}, "outside"),
    ({"title": "Fix crash when echo gets bytes"}, "bug fix"),
    ({"proposed_behaviour": "download a theme over the network"}, "network"),
    ({"complexity": "high"}, "too broad"),
    ({"target_files": ["tests/test_utils.py"]}, "outside src/click"),
    ({"depends_on_other_tasks": True}, "depends on another"),
])
def test_candidate_validation_rejections(change, fragment):
    problems, _ = discovery.validate_candidate(proposal(**change), StubIntel(), INVENTORY)
    assert any(fragment in p for p in problems), problems


def test_candidate_documentation_requirements_are_rejected_without_being_dropped():
    candidate = proposal(acceptance_criteria=["runtime behavior", "Update the README for the feature"])
    problems, _ = discovery.validate_candidate(candidate, StubIntel(), INVENTORY)
    assert any("documentation acceptance criteria" in item for item in problems)
    candidate = proposal(documentation_deliverables=["Add a README section"])
    problems, _ = discovery.validate_candidate(candidate, StubIntel(), INVENTORY)
    assert any("documentation deliverables" in item for item in problems)


def test_novelty_rejects_existing_and_upstream_and_duplicates():
    intel = StubIntel()
    existing = proposal(public_api_changes=[{"name": "click.utils.echo", "kind": "new_function", "description": "d"}])
    assert any("already exists in baseline" in b for b in novelty.deterministic_checks(existing, intel, [], [])["blocking"])
    param = proposal(public_api_changes=[{"name": "click.core.Option.__init__:x", "kind": "new_parameter",
                                          "description": "d"}])
    assert any("parameter 'x' already exists" in b for b in novelty.deterministic_checks(param, intel, [], [])["blocking"])
    upstream = proposal(public_api_changes=[{"name": "click.utils.format_size", "kind": "new_function",
                                             "description": "d"}])
    assert any("exists upstream" in b for b in novelty.deterministic_checks(upstream, intel, [], [])["blocking"])
    dup = novelty.deterministic_checks(proposal(), intel, [proposal(title="Quiet echo")], [])
    assert any(b.startswith(M.DUPLICATE) for b in dup["blocking"])
    clean = novelty.deterministic_checks(proposal(), intel, [], [])
    assert clean["blocking"] == [] and "not proof" in clean["limitation"]


# ------------------------------------------------------------------ spec + context isolation


SPEC = {"title": "Quiet echo output", "problem_statement": "p", "current_behaviour": "c", "required_behaviour": "r",
        "public_interface": [{"name": "click.echo", "signature": "def echo(message=None, quiet: bool = False):",
                              "description": "d"}],
        "acceptance_criteria": [{"id": "AC1", "text": "quiet suppresses output"}, {"id": "AC2", "text": "default"}],
        "boundary_conditions": ["b"], "error_behaviour": ["e"], "backward_compatibility": ["k"], "out_of_scope": []}


def test_spec_freeze_hash_is_stable_and_sensitive():
    _, h1 = specification.freeze(SPEC)
    _, h2 = specification.freeze(json.loads(json.dumps(SPEC)))
    _, h3 = specification.freeze({**SPEC, "required_behaviour": "changed"})
    assert h1 == h2 and h1 != h3
    text = specification.render_instruction(SPEC)
    assert "def echo" not in text and "`echo(message=None, quiet: bool = False)`" in text
    with pytest.raises(SchemaError):
        specification.check_spec({**SPEC, "acceptance_criteria": [{"id": "AC1", "text": "a"}] * 2})


def test_spec_must_keep_new_parameter_bound_to_owning_callable():
    candidate = {"public_api_changes": [{"name": "click.core.Option.__init__:envvar_prefix",
                                         "kind": "new_parameter"}]}
    collapsed = {**SPEC, "public_interface": [{"name": "Option", "signature": "Option(envvar_prefix: str)",
                                                 "description": "new option prefix"}]}
    with pytest.raises(SchemaError, match="preserve the new parameter contract"):
        specification.check_spec(collapsed, candidate)
    precise = {**SPEC, "public_interface": [{"name": "Option.__init__",
                                               "signature": "Option.__init__(envvar_prefix: str)",
                                               "description": "new option prefix"}]}
    specification.check_spec(precise, candidate)
    docs_only = {**precise, "acceptance_criteria": [{"id": "AC1", "text": "The parameter is documented."}]}
    with pytest.raises(SchemaError, match="documentation changes are outside"):
        specification.check_spec(docs_only, candidate)


def test_spec_host_composition_preserves_requirements_and_host_owned_contract():
    candidate = {**proposal(), "motivation": "Expose quiet output control"}
    requirements = [{"candidate_requirement": criterion, "acceptance_requirement": "The API supports the behavior",
                     "scenario": f"When {criterion}", "expected_outcome": "The observable result matches"}
                    for criterion in candidate["acceptance_criteria"]]
    response = {"proposed_behaviour": "Add quiet output control", "requirements": requirements,
                "boundary_conditions": [], "error_behaviour": [], "backward_compatibility": [],
                "out_of_scope": [], "documentation_deliverables": []}
    host = {"baseline_commit": "a" * 40, "source_references": [{"symbol": "click.utils.echo"}],
            "public_interface": [{"name": "click.utils.echo", "signature": "def echo(message=None)",
                                  "description": "Adds quiet behavior", "parameter_contract": {
                                      "owner": "click.utils.echo", "name": "quiet",
                                      "existing_signature": "def echo(message=None)",
                                      "permitted_operation": "add_parameter"}}],
            "symbols": [{"id": "click.utils.echo", "symbol_kind": "function",
                         "signature": "def echo(message=None)",
                         "permitted_operations": ["replace_function_body", "insert_after_symbol", "add_parameter"]}],
            "implementation_boundaries": ["src/click/utils.py"], "acceptance_criterion_ids": ["AC01", "AC02"],
            "documentation_policy": "source_only"}
    spec = specification.finalize_spec(candidate, response, host)
    assert spec["host_contract"] == host
    assert spec["public_interface"][0]["signature"] == "def echo(message=None)"
    assert [item["id"] for item in spec["acceptance_criteria"]] == ["AC01", "AC02"]
    assert [item["candidate_requirement"] for item in spec["acceptance_requirements"]] == candidate["acceptance_criteria"]
    with pytest.raises(SchemaError, match="preserve every candidate acceptance criterion"):
        specification.finalize_spec(candidate, {**response, "requirements": requirements[:1]}, host)
    with pytest.raises(SchemaError, match="documentation deliverables are prohibited"):
        specification.finalize_spec(candidate, {**response, "documentation_deliverables": ["README"]}, host)


def test_test_and_solution_contexts_are_separated():
    bundle = {"symbols": [], "related": [], "documentation": [],
              "tests": [{"node_id": "tests/t.py::x", "text": "EXISTING_TEST_MARKER"}]}
    test_prompt = json.dumps(prompts.tests(SPEC, bundle))
    solution_prompt = json.dumps(prompts.solution(SPEC, {"src/click/utils.py": "1| x"}, bundle))
    assert "EXISTING_TEST_MARKER" in test_prompt  # tests may see existing repository tests
    assert "EXISTING_TEST_MARKER" not in solution_prompt  # the solution sees no tests at all
    assert "feature.patch" not in test_prompt and "edits" not in test_prompt.split("Specification")[0]


def test_solution_prompt_receives_ast_scoped_operations_and_callable_contract():
    bundle = {"symbols": [
        {"id": "click.core.Option", "path": "src/click/core.py", "lines": [1, 4],
         "representation": "full_source", "text": "class Option:\n    def __init__(self):\n        pass\n",
         "ast_kind": "class", "ast_signature": "class Option:",
         "permitted_operations": ["insert_after_symbol", "insert_class_member"]},
        {"id": "click.core.Option.__init__", "path": "src/click/core.py", "lines": [2, 3],
         "representation": "full_source", "text": "def __init__(self, **attrs):\n    pass\n",
         "ast_kind": "function", "ast_signature": "def __init__(self, **attrs):",
         "permitted_operations": ["replace_function_body", "insert_after_symbol", "add_parameter"]}],
        "implementation_contract": [{"callable": "Option.__init__", "added_parameter": "envvar_prefix",
                                     "parameter_contract": {"name": "envvar_prefix", "annotation": "str",
                                                             "default": "None"}}]}
    prompt = prompts.solution(SPEC, {"src/click/core.py": "1| class Option:"}, bundle)[1]["content"]
    assert "Option.__init__" in prompt and "envvar_prefix" in prompt
    allowlist = prompt.split("Host-resolved symbol allowlist (IDs are the only valid symbol references):\n", 1)[1]
    allowlist = json.loads(allowlist.split("\n\nSource files:", 1)[0])
    by_kind = {item["ast_kind"]: item["permitted_operations"] for item in allowlist}
    assert "replace_function_body" not in by_kind["class"]
    assert "add_parameter" in by_kind["function"]


# ------------------------------------------------------------------ generated tests


GOOD_TESTS = """import click
from click.testing import CliRunner


def test_quiet_suppresses():
    assert click.echo("x", quiet=True) is None


def test_default_unchanged():
    from click.utils import echo
    assert echo
"""


def test_plain_python_criteria_mapping():
    source = "# Covers: AC1\ndef test_a():\n    assert True\n\n# Covers: AC2\ndef test_b():\n    assert 1\n"
    assert test_generator.criteria_from_source(source, SPEC) == {"AC1": ["test_a"], "AC2": ["test_b"]}
    with pytest.raises(SchemaError, match="no '# Covers: ACn' comment"):
        test_generator.criteria_from_source("def test_a():\n    pass\n", SPEC)
    assert test_generator.source_from_reply("```python\ndef test_a():\n    pass\n```") == "def test_a():\n    pass\n"


def test_static_check_accepts_valid_module():
    mapping = {"AC1": ["test_quiet_suppresses"], "AC2": ["test_default_unchanged"]}
    assert test_generator.static_check("test_quiet.py", GOOD_TESTS, mapping, SPEC, lambda n: n) == []


@pytest.mark.parametrize("source, fragment", [
    ("import socket\ndef test_a():\n    pass\n", "forbidden import socket"),
    ("import requests\ndef test_a():\n    pass\n", "forbidden import requests"),
    ("import numpy\ndef test_a():\n    pass\n", "non-stdlib import numpy"),
    ("import os\ndef test_a():\n    os.system('x')\n", "forbidden call .system"),
    ("def test_a(:\n", "syntax error"),
    ("from click.utils import brand_new\ndef test_a():\n    pass\n", "module-level import"),
    ("def helper():\n    pass\n", "no test functions"),
])
def test_static_check_rejections(source, fragment):
    problems = test_generator.static_check("test_x.py", source, {"AC1": ["test_a"], "AC2": ["test_a"]}, SPEC,
                                           lambda n: None if "brand_new" in n else n)
    assert any(fragment in p for p in problems), problems


def test_static_check_requires_full_criteria_mapping():
    problems = test_generator.static_check("test_q.py", GOOD_TESTS, {"AC1": ["test_quiet_suppresses"]}, SPEC,
                                           lambda n: n)
    assert any("AC2" in p for p in problems)


def test_static_check_rejects_unknown_fixtures_and_undefined_names():
    source = "def test_x(group_class):\n    return click.Group\n"
    problems = test_generator.static_check("test_x.py", source, {"AC1": ["test_x"], "AC2": ["test_x"]},
                                           SPEC, lambda n: n)
    assert any("unknown pytest fixture 'group_class'" in p for p in problems), problems
    assert any("undefined name 'click'" in p for p in problems), problems


def test_static_check_accepts_defined_local_names_and_builtin_fixtures():
    source = "import click\ndef test_x(tmp_path):\n    value = click.Group\n    assert value\n"
    assert test_generator.static_check("test_x.py", source, {"AC1": ["test_x"], "AC2": ["test_x"]},
                                       SPEC, lambda n: n) == []


def test_baseline_failure_classification():
    ids = ["t.py::a", "t.py::b", "t.py::c", "t.py::d"]
    outcomes = {"t.py::a": "failed", "t.py::b": "passed", "t.py::c": "error"}
    messages = {"t.py::a": "AttributeError: no echo quiet"}
    problems = test_generator.baseline_failure_problems(ids, outcomes, messages)
    assert len(problems) == 3 and "PASSES" in problems[0] and "error" in problems[1] and "not_run" in problems[2]
    assert test_generator.baseline_failure_problems(["t.py::a"], {"t.py::a": "failed"},
                                                    {"t.py::a": "NameError: x"})


# ------------------------------------------------------------------ workspace / patch


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.email=t@e.invalid", "-c", "user.name=t", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "click"
    (root / "src/click").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/click/utils.py").write_text("def echo(message=None):\n    return message\n", newline="\n")
    (root / "tests/test_u.py").write_text("def test_x():\n    pass\n", newline="\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    git(root, "config", "core.autocrlf", "false")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root, git(root, "rev-parse", "HEAD")


def test_workspace_generates_patch_and_leaves_repo_unchanged(repo, tmp_path):
    root, sha = repo
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"path": "src/click/utils.py", "operation": "replace", "search": "    return message\n",
                   "replace": "    return None if message is None else str(message)\n"},
                  {"path": "src/click/extra.py", "operation": "create", "content": "X = 1\n"}])
        patch, changed = ws.diff()
    finally:
        ws.close()
    assert changed == ["src/click/extra.py", "src/click/utils.py"] and "+    return None if message" in patch
    assert (root / "src/click/utils.py").read_text() == "def echo(message=None):\n    return message\n"
    assert git(root, "status", "--porcelain") == "" and not (tmp_path / "ws").exists()


def test_workspace_size_limit_counts_added_implementation_bytes(repo, tmp_path):
    root, sha = repo
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"path": "src/click/utils.py", "operation": "replace", "search": "    return message\n",
                   "replace": "    return 1\n"}])
        patch, _ = ws.diff(max_implementation_bytes=20)
        assert "+    return 1" in patch
    finally:
        ws.close()


def test_workspace_rejects_unrelated_or_too_many_changed_symbols(repo, tmp_path):
    root, sha = repo
    edit = {"path": "src/click/utils.py", "operation": "replace", "search": "    return message\n",
            "replace": "    return str(message)\n"}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([edit])
        with pytest.raises(EditError, match="unrelated symbols"):
            ws.diff(allowed_symbols={"click.utils.other"})
    finally:
        ws.close()
    ws = Workspace.create(root, sha, tmp_path / "ws2")
    try:
        ws.apply([edit])
        with pytest.raises(EditError, match="implementation symbols"):
            ws.diff(max_changed_symbols=0)
    finally:
        ws.close()


def test_workspace_replaces_function_body_by_verified_host_symbol(repo, tmp_path):
    root, sha = repo
    source = "def echo(message=None):\n    return message\n"
    symbol = {"S-host": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py",
                         "lines": [1, 2], "sha256": hashlib.sha256(source.encode()).hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"path": "src/click/utils.py", "operation": "replace_function_body", "symbol_id": "S-host",
                   "body": "return None if message is None else str(message)"}], symbols=symbol,
                 allowed_files={"src/click/utils.py"})
        assert (ws.path / "src/click/utils.py").read_text() == \
            "def echo(message=None):\n    return None if message is None else str(message)\n"
    finally:
        ws.close()


def test_workspace_resolves_decorated_symbol_boundary(repo, tmp_path):
    root, _ = repo
    source = "@property\ndef echo(self):\n    return 1\n"
    (root / "src/click/utils.py").write_text(source, newline="\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "decorated baseline")
    sha = git(root, "rev-parse", "HEAD")
    symbol = {"S-host": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py",
                         "lines": [1, 3], "sha256": hashlib.sha256(source.encode()).hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"path": "src/click/utils.py", "operation": "replace_function_body", "symbol_id": "S-host",
                   "body": "return 2"}], symbols=symbol, allowed_files={"src/click/utils.py"})
        assert (ws.path / "src/click/utils.py").read_text() == "@property\ndef echo(self):\n    return 2\n"
    finally:
        ws.close()


def test_workspace_rejects_unknown_or_modified_symbol_identity(repo, tmp_path):
    root, sha = repo
    source = "def echo(message=None):\n    return message\n"
    symbol = {"S-host": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py",
                         "lines": [1, 2], "sha256": hashlib.sha256(b"different source").hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        edit = {"path": "src/click/utils.py", "operation": "replace_function_body", "symbol_id": "S-host",
                "body": "return 1"}
        with pytest.raises(EditError, match="source identity changed"):
            ws.apply([edit], symbols=symbol, allowed_files={"src/click/utils.py"})
        edit["symbol_id"] = "S-unknown"
        with pytest.raises(EditError, match="unknown host symbol id"):
            ws.apply([edit], symbols=symbol, allowed_files={"src/click/utils.py"})
    finally:
        ws.close()


def test_workspace_inserts_a_block_after_verified_symbol(repo, tmp_path):
    root, sha = repo
    source = "def echo(message=None):\n    return message\n"
    symbol = {"S-host": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py",
                         "lines": [1, 2], "sha256": hashlib.sha256(source.encode()).hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"path": "src/click/utils.py", "operation": "insert_after_symbol", "symbol_id": "S-host",
                   "block": "def added():\n    return 1"}], symbols=symbol,
                 allowed_files={"src/click/utils.py"})
        assert (ws.path / "src/click/utils.py").read_text().endswith("\ndef added():\n    return 1\n")
    finally:
        ws.close()


def test_symbol_edit_operations_follow_the_actual_ast_kind():
    class_symbol = {"id": "click.core.Option", "text": "class Option:\n    pass\n"}
    method_symbol = {"id": "click.core.Option.__init__",
                     "text": "def __init__(self, value=None):\n    self.value = value\n"}
    class_contract = symbol_edit_contract(class_symbol)
    method_contract = symbol_edit_contract(method_symbol)
    assert class_contract["ast_kind"] == "class"
    assert "replace_function_body" not in class_contract["permitted_operations"]
    assert "insert_class_member" in class_contract["permitted_operations"]
    assert method_contract["ast_kind"] == "function"
    assert "add_parameter" in method_contract["permitted_operations"]
    assert method_contract["ast_signature"].startswith("def __init__(self, value=None)")


def test_workspace_adds_parameter_to_verified_function(repo, tmp_path):
    root, sha = repo
    source = "def echo(message=None):\n    return message\n"
    symbol = {"S-host": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py",
                         "lines": [1, 2], "sha256": hashlib.sha256(source.encode()).hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([{"operation": "add_parameter", "symbol_id": "S-host", "parameter": "prefix",
                   "default": None, "annotation": "str | None"}], symbols=symbol,
                 allowed_files={"src/click/utils.py"})
        result = (ws.path / "src/click/utils.py").read_text()
        assert result == "def echo(message=None, prefix: str | None = None):\n    return message\n"
    finally:
        ws.close()


def test_workspace_rejects_function_body_edit_on_class(repo, tmp_path):
    root, _ = repo
    source = "class Echo:\n    value = 1\n"
    (root / "src/click/utils.py").write_text(source, newline="\n")
    git(root, "add", "-A"); git(root, "commit", "-qm", "class symbol baseline")
    sha = git(root, "rev-parse", "HEAD")
    symbol = {"S-class": {"id": "click.utils.Echo", "name": "Echo", "path": "src/click/utils.py",
                           "lines": [1, 2], "sha256": hashlib.sha256(source.encode()).hexdigest()}}
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        with pytest.raises(EditError, match="not allowed for AST symbol kind ClassDef"):
            ws.apply([{"operation": "replace_function_body", "symbol_id": "S-class", "body": "pass"}],
                     symbols=symbol, allowed_files={"src/click/utils.py"})
    finally:
        ws.close()


def test_workspace_applies_multiple_symbol_edits_to_one_file_from_baseline_identity(repo, tmp_path):
    root, _ = repo
    source = "def echo(message=None):\n    return message\n\ndef size(message):\n    return len(message)\n"
    (root / "src/click/utils.py").write_text(source, newline="\n")
    git(root, "add", "-A"); git(root, "commit", "-qm", "two symbols baseline")
    sha = git(root, "rev-parse", "HEAD")
    symbols = {
        "S-echo": {"id": "click.utils.echo", "name": "echo", "path": "src/click/utils.py", "lines": [1, 2],
                   "sha256": hashlib.sha256("def echo(message=None):\n    return message\n".encode()).hexdigest()},
        "S-size": {"id": "click.utils.size", "name": "size", "path": "src/click/utils.py", "lines": [4, 5],
                   "sha256": hashlib.sha256("def size(message):\n    return len(message)\n".encode()).hexdigest()},
    }
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        ws.apply([
            {"operation": "replace_function_body", "symbol_id": "S-echo", "body": "return str(message)"},
            {"operation": "replace_function_body", "symbol_id": "S-size", "body": "return len(str(message))"},
        ], symbols=symbols, allowed_files={"src/click/utils.py"})
        assert (ws.path / "src/click/utils.py").read_text().endswith(
            "def echo(message=None):\n    return str(message)\n\ndef size(message):\n    return len(str(message))\n")
    finally:
        ws.close()


@pytest.mark.parametrize("edit, fragment", [
    ({"path": "../evil.py", "operation": "create", "content": "x"}, "invalid repository path"),
    ({"path": "tests/test_u.py", "operation": "replace", "search": "pass", "replace": "x"}, "outside permitted"),
    ({"path": "src/click/conftest.py", "operation": "create", "content": "x"}, "outside permitted"),
    ({"path": "src/click/utils.py", "operation": "replace", "search": "nope", "replace": "x"}, "occurs 0 times"),
    ({"path": "src/click/utils.py", "operation": "replace", "search": "message", "replace": "m"}, "occurs 2 times"),
    ({"path": "src/click/utils.py", "operation": "replace", "search": "    return message\n",
      "replace": "    return (\n"}, "syntax error"),
    ({"path": "src/click/utils.py", "operation": "create", "content": "x = 1\n"}, "already exists"),
])
def test_workspace_rejects_unsafe_or_invalid_edits(repo, tmp_path, edit, fragment):
    root, sha = repo
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        with pytest.raises((EditError, ValueError), match=fragment):
            ws.apply([edit])
    finally:
        ws.close()


def test_workspace_rejects_empty_patch(repo, tmp_path):
    root, sha = repo
    ws = Workspace.create(root, sha, tmp_path / "ws")
    try:
        with pytest.raises(EditError, match="empty patch"):
            ws.diff()
    finally:
        ws.close()


# ------------------------------------------------------------------ state machine


def test_state_transitions_and_mechanical_pass_guard():
    c = M.Candidate(id="gen-x", capability="utilities", proposal=proposal())
    with pytest.raises(M.TransitionError):
        M.transition(c, M.PACKAGED, "skip ahead")
    for state in (M.SCREENED, M.SPECIFIED, M.TESTS_GENERATED, M.SOLUTION_GENERATED, M.PACKAGED, M.MECHANICAL_RUNNING):
        M.transition(c, state, "ok")
    with pytest.raises(M.TransitionError):
        M.transition(c, M.MECHANICAL_PASS, "model says so")
    c.task_id, c.package_digest = "gen-x", "d1"
    M.mark_mechanical(c, {"verdict": "MECHANICAL_PASS", "task_id": "gen-x", "package_digest": "OTHER"})
    assert c.state == M.MECHANICAL_FAIL  # verdict for a different package digest is not accepted


def test_mark_mechanical_accepts_matching_verdict():
    c = M.Candidate(id="gen-x", capability="u", proposal=proposal(), state=M.MECHANICAL_RUNNING,
                    task_id="gen-x", package_digest="d1")
    M.mark_mechanical(c, {"verdict": "MECHANICAL_PASS", "task_id": "gen-x", "package_digest": "d1"})
    assert c.state == M.MECHANICAL_PASS


@pytest.mark.parametrize("verdict, expected", [
    ({"failed_gates": ["G07"]}, (M.BLOCKED, M.ENVIRONMENT_FAILURE)),
    ({"unresolved_gates": ["G16"]}, (M.BLOCKED, M.EVIDENCE_INCONSISTENCY)),
    ({"failed_gates": ["G08", "G10"]}, (M.REJECTED, M.FEATURE_EXISTS)),
    ({"failed_gates": ["G14"]}, (M.REJECTED, M.REGRESSION_FAILURE)),
    ({"failed_gates": ["G12", "G13"]}, (M.REJECTED, M.ORACLE_FAILURE)),
    ({}, (M.BLOCKED, M.EVIDENCE_INCONSISTENCY)),
])
def test_mechanical_failure_routing(verdict, expected):
    assert M.route_mechanical_failure(verdict) == expected


# ------------------------------------------------------------------ orchestrator (stubbed)


class StubClient:
    requests_made = 0
    sink = None

    def describe(self):
        return {"model": "SIMULATED"}


def stub_run(tmp_path, count=1, repair_limit=2, max_candidates=4):
    run = object.__new__(GenerationRun)
    run.cfg = type("Cfg", (), {"intelligence_cache_dir": tmp_path / "cache" / "intelligence"})()
    run.rec = RunRecorder(tmp_path / "runs")
    run.client = StubClient()
    run.s = GenerationSettings(count=count, repair_limit=repair_limit, max_candidates=max_candidates)
    run.calls = 0
    run.intel = type("I", (), {"upstream": {"sha": "u" * 40}})()
    run.baseline = type("B", (), {"base_commit": "b" * 40})()
    run.candidates = [M.Candidate(id=f"gen-c{i}", capability=f"area{i % 2}", proposal=proposal(title=f"T{i}"),
                                  state=M.SCREENED) for i in range(3)]
    return run


def _pass(run, cand):
    for state in (M.SPECIFIED, M.TESTS_GENERATED, M.SOLUTION_GENERATED, M.PACKAGED, M.MECHANICAL_RUNNING):
        run._move(cand, state, "simulated")
    cand.task_id, cand.package_digest = cand.id, "d"
    run._event(M.mark_mechanical(cand, {"verdict": "MECHANICAL_PASS", "task_id": cand.id, "package_digest": "d"}))
    run._move(cand, M.PENDING_AUDIT, "simulated")
    audit_event = M.apply_audit_result(cand, {"decision": "VERIFIED", "audit_run": "audit-test"})
    run._event(audit_event)


def test_partial_completion_is_incomplete_and_sealed(tmp_path, monkeypatch):
    run = stub_run(tmp_path, count=2, max_candidates=2)
    outcomes = iter(["pass", "reject"])

    def fake_process(cand):
        if next(outcomes) == "pass":
            _pass(run, cand)
        else:
            run._move(cand, M.REJECTED, "simulated oracle failure")
    monkeypatch.setattr(run, "process", fake_process)
    code = run.run()
    summary = json.loads((run.rec.root / "summary.json").read_text())
    assert code == 3 and summary["status"] == "incomplete" and summary["achieved"] == 1
    assert summary["counts"]["attempted_candidates"] == 2
    assert sum(c.state == M.SCREENED for c in run.candidates) == 1  # max_candidates respected
    assert verify_manifest(run.rec.root).ok
    events = [json.loads(line) for line in (run.rec.root / "events.jsonl").read_text().splitlines()]
    assert any(e.get("to") == M.PENDING_AUDIT for e in events)


def test_complete_run_exit_zero(tmp_path, monkeypatch):
    run = stub_run(tmp_path, count=1)
    monkeypatch.setattr(run, "process", lambda cand: _pass(run, cand))
    assert run.run() == 0


def test_solution_repair_limit_and_disclosure(tmp_path, monkeypatch):
    run = stub_run(tmp_path, repair_limit=2)
    cand = run.candidates[0]
    for state in (M.SPECIFIED, M.TESTS_GENERATED):
        run._move(cand, state, "simulated")
    calls = []

    def failing_attempt(c, spec, files, bundle, filename, source, ids, adir, diagnostics, **kwargs):
        calls.append(diagnostics)
        return {"ok": False, "category": M.ORACLE_FAILURE, "disclosed": ["feature failure: t.py::a (failed): boom"],
                "diagnostics": "Failing checks: t.py::a"}
    monkeypatch.setattr(run, "_solution_attempt", failing_attempt)
    monkeypatch.setattr("anything_can_traceable.generation.pipeline.source_excerpts", lambda *a, **k: {})
    run.intel = type("I", (), {"context": lambda self, **k: {"symbols": []}, "upstream": {}})()
    cand.notes["validated_source_references"] = []
    run._solution_and_verify(cand, SPEC, "instr", "test_q.py", "src", ["t.py::a"], {})
    assert len(calls) == 3 and calls[0] is None and calls[1] == "Failing checks: t.py::a"
    assert cand.state == M.REJECTED and len(cand.repairs) == 3
    assert cand.repairs[0]["disclosed_test_information"] == ["feature failure: t.py::a (failed): boom"]


def test_resume_restarts_interrupted_candidates(tmp_path):
    run = stub_run(tmp_path)
    a, b, c = run.candidates
    run._move(a, M.REJECTED, "simulated")
    run._move(b, M.SPECIFIED, "simulated interruption point")
    _pass(run, c)
    run._save_state()
    candidates, settings = load_previous(run.rec.root)
    states = {x.id: (x.state, x.revision) for x in candidates}
    assert states == {"gen-c0": (M.REJECTED, 1), "gen-c1": (M.SCREENED, 2), "gen-c2": (M.VERIFIED, 1)}
    revisited, _ = load_previous(run.rec.root, revisit_rejected=True)
    states = {x.id: (x.state, x.revision) for x in revisited}
    assert states["gen-c0"] == (M.SCREENED, 2)
    assert revisited[0].test_attempts == revisited[0].solution_attempts == 0
    assert settings.count == 1
