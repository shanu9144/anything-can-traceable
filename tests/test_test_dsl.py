import ast

import pytest

from anything_can_traceable.generation.identifiers import evidence_id
from anything_can_traceable.generation.test_dsl import compile_plan, validate_plan
from anything_can_traceable.generation.test_generator import relevant_test_symbols
from anything_can_traceable.llm.schemas import SchemaError


SPEC = {"acceptance_criteria": [{"id": "AC01", "text": "returns the value"}]}
SYMBOLS = {"S-abc": {"module": "click", "qualname": "click.echo"}}


def test_dsl_compiles_deterministically_with_mapping_and_coverage_comment():
    plan = {"scenarios": [{"criteria": ["AC01"], "steps": [
        {"op": "call", "target_id": "S-abc", "args": ["hello"], "store": "result"},
        {"op": "assert_return", "actual": "result", "expected": None},
    ]}]}
    first, mapping = compile_plan(plan, SPEC, SYMBOLS)
    second, _ = compile_plan(plan, SPEC, SYMBOLS)
    assert first == second
    assert "# Covers: AC01" in first
    assert mapping == {"AC01": ["test_t01"]}
    compile(first, "<generated>", "exec")
    ast.parse(first)


def test_dsl_rejects_unknown_symbol_and_unsupported_expression():
    plan = {"scenarios": [{"criteria": ["AC01"], "steps": [
        {"op": "call", "target_id": "not-host-assigned", "args": [], "store": "result"},
    ]}]}
    with pytest.raises(SchemaError, match="unknown host symbol"):
        validate_plan(plan, {"AC01"}, set(SYMBOLS))
    plan["scenarios"][0]["steps"][0]["target_id"] = "S-abc"
    plan["scenarios"][0]["steps"][0]["args"] = [{"ref": "__import__('os')"}]
    with pytest.raises(SchemaError):
        validate_plan(plan, {"AC01"}, set(SYMBOLS))


def test_exception_assertion_compiles_the_bounded_call():
    plan = {"scenarios": [{"criteria": ["AC01"], "steps": [
        {"op": "assert_raises", "exception": "ValueError",
         "call": {"target_id": "S-abc", "args": ["bad"]}},
    ]}]}
    source, _ = compile_plan(plan, SPEC, SYMBOLS)
    assert "pytest.raises(ValueError)" in source
    assert "click.echo('bad')" in source


def test_evidence_ids_are_stable_and_kind_scoped():
    assert evidence_id("symbol", "click.echo") == evidence_id("symbol", "click.echo")
    assert evidence_id("symbol", "click.echo") != evidence_id("file", "click.echo")


def test_test_generation_exposes_only_symbols_relevant_to_frozen_interface():
    bundle = {"symbols": [
        {"id": "click.decorators.help_option", "is_public": True},
        {"id": "click.core.Context.get_help", "is_public": True},
        {"id": "click.core.Option", "is_public": True},
        {"id": "click.core.Option.is_bool_flag", "is_public": True},
        {"id": "click.core.Option._parse_decls", "is_public": False},
    ]}
    spec = {"public_interface": [{"name": "Option.is_bool_flag"}]}
    refs = relevant_test_symbols(bundle, spec)
    assert {symbol["id"] for symbol in refs.values()} == {"click.core.Option", "click.core.Option.is_bool_flag"}
