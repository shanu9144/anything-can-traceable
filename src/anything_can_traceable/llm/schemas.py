"""Minimal structural validation for model JSON outputs (a small JSON-Schema subset; no extra dependency)."""

from __future__ import annotations

import json
import re
from typing import Any


class SchemaError(ValueError):
    pass


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def validate(value: Any, schema: dict, path: str = "$") -> None:
    expected = schema.get("type")
    if expected:
        py = _TYPES[expected]
        if not isinstance(value, py) or (expected in ("integer", "number") and isinstance(value, bool)):
            raise SchemaError(f"{path}: expected {expected}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaError(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise SchemaError(f"{path}: string shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise SchemaError(f"{path}: string longer than {schema['maxLength']}")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise SchemaError(f"{path}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise SchemaError(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise SchemaError(f"{path}: more than {schema['maxItems']} items")
        for i, item in enumerate(value):
            if "items" in schema:
                validate(item, schema["items"], f"{path}[{i}]")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                raise SchemaError(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in value:
                validate(value[key], sub, f"{path}.{key}")
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                raise SchemaError(f"{path}: unexpected keys {sorted(extra)}")
        if isinstance(schema.get("additionalProperties"), dict):
            for key, item in value.items():
                if key not in props:
                    validate(item, schema["additionalProperties"], f"{path}.{key}")


def extract_json(text: str) -> Any:
    """Parse a JSON object from a model reply, tolerating a surrounding ```json fence or leading prose."""
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\}|\[.*\])\s*```", stripped, re.DOTALL)
    if fence:
        stripped = fence.group(1)
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(stripped[start:end + 1])
            except json.JSONDecodeError as exc:
                raise SchemaError(f"reply is not valid JSON: {exc}") from exc
        raise SchemaError("reply contains no JSON object")


S = {"type": "string", "minLength": 1}
STR_LIST = {"type": "array", "items": S}
SOURCE_REF = {"type": "object", "required": ["evidence_id", "claim"], "additionalProperties": False,
              "properties": {"evidence_id": S, "claim": S}}

CANDIDATES_SCHEMA = {
    "type": "object", "required": ["candidates"],
    "properties": {"candidates": {"type": "array", "minItems": 0, "maxItems": 6, "items": {
        "type": "object",
        "required": ["title", "capability", "motivation", "current_behaviour", "proposed_behaviour",
                     "source_references", "public_api_changes", "acceptance_criteria", "backward_compatibility",
                     "complexity", "novelty_justification", "regression_risks", "target_files"],
        "properties": {
            "title": {"type": "string", "minLength": 8, "maxLength": 120}, "capability": S, "motivation": S,
            "current_behaviour": S, "proposed_behaviour": S,
            "source_references": {"type": "array", "minItems": 1, "maxItems": 8, "items": SOURCE_REF},
            "public_api_changes": {"type": "array", "minItems": 1, "maxItems": 4, "items": {
                "type": "object", "required": ["name", "kind", "description"],
                "properties": {"name": S, "kind": {"type": "string", "enum": [
                    "new_function", "new_parameter", "new_method", "new_class", "new_attribute",
                    "behaviour_change"]}, "description": S}}},
            "acceptance_criteria": {"type": "array", "minItems": 2, "maxItems": 8, "items": S},
            "backward_compatibility": S,
            "complexity": {"type": "string", "enum": ["low", "medium", "high"]},
            "novelty_justification": S, "regression_risks": STR_LIST,
            "target_files": {"type": "array", "minItems": 1, "maxItems": 4, "items": S},
            "documentation_deliverables": STR_LIST,
            "depends_on_other_tasks": {"type": "boolean"},
            "requires_network_or_credentials": {"type": "boolean"},
        }}}}}

NOVELTY_REVIEW_SCHEMA = {
    "type": "object", "required": ["verdict", "reasoning", "concerns"],
    "properties": {"verdict": {"type": "string", "enum": ["novel", "already_exists", "uncertain"]},
                   "reasoning": S, "concerns": {"type": "array", "items": S}}}

SPEC_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["proposed_behaviour", "requirements", "boundary_conditions", "error_behaviour",
                 "backward_compatibility", "out_of_scope", "documentation_deliverables"],
    "properties": {
        "proposed_behaviour": S,
        "requirements": {"type": "array", "minItems": 2, "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["candidate_requirement", "acceptance_requirement", "scenario", "expected_outcome"],
            "properties": {"candidate_requirement": S, "acceptance_requirement": S,
                           "scenario": S, "expected_outcome": S}}},
        "boundary_conditions": STR_LIST, "error_behaviour": STR_LIST,
        "backward_compatibility": STR_LIST, "out_of_scope": STR_LIST,
        "documentation_deliverables": STR_LIST}}

TESTS_SCHEMA = {
    "type": "object", "required": ["filename", "source", "criteria_mapping"],
    "properties": {
        "filename": {"type": "string", "pattern": r"test_[a-z0-9_]{1,60}\.py"},
        "source": {"type": "string", "minLength": 50, "maxLength": 40000},
        "criteria_mapping": {"type": "object", "additionalProperties": {"type": "array", "minItems": 1,
                                                                         "items": S}}}}

TEST_PLAN_SCHEMA = {
    "type": "object", "required": ["scenarios"], "additionalProperties": False,
    "properties": {
        "scenarios": {"type": "array", "minItems": 1, "maxItems": 10, "items": {
            "type": "object", "required": ["criteria", "steps"], "additionalProperties": False,
            "properties": {
                "criteria": {"type": "array", "minItems": 1, "items": S},
                "steps": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                    "type": "object", "required": ["op"], "properties": {
                        "op": {"type": "string", "enum": sorted(["call", "construct", "method", "assert_return",
                            "assert_output", "assert_exit_code", "assert_raises", "assert_attribute", "cli"])},
                        "target_id": S, "args": {"type": "array"}, "kwargs": {"type": "object"},
                        "store": S, "method": S, "actual": S, "attribute": S, "exception": S, "expected": {},
                    }},
                }},
            },
        },
    },
}

EDITS_SCHEMA = {
    "type": "object", "required": ["edits", "summary"],
    "properties": {
        "summary": S,
        "edits": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
            "type": "object", "required": ["operation"],
            "properties": {"path": S, "operation": {"type": "string", "enum": ["replace", "create",
                                                                                     "replace_function_body",
                                                                                     "insert_after_symbol",
                                                                                     "insert_class_member",
                                                                                     "add_parameter"]},
                           "search": {"type": "string"}, "replace": {"type": "string"},
                           "content": {"type": "string"}, "symbol_id": S, "body": {"type": "string"},
                           "block": {"type": "string"}, "parameter": S, "default": {},
                           "annotation": S}}}}}
