"""Frozen task specifications and agent-facing instructions."""

from __future__ import annotations

import json

from ..llm import prompts
from ..llm.schemas import SPEC_SCHEMA, SchemaError
from .models import sha256_json


def check_spec(spec: dict) -> None:
    ids = [ac["id"] for ac in spec["acceptance_criteria"]]
    if len(ids) != len(set(ids)):
        raise SchemaError("acceptance criterion ids must be unique")
    for text in json.dumps(spec).lower().split("```")[1::2]:
        if "def " in text or "class " in text:
            raise SchemaError("specification must not contain implementation code")


def generate_spec(candidate: dict, bundle: dict, client) -> tuple[dict, list]:
    return client.complete_json("specification", prompts.specification(candidate, bundle), SPEC_SCHEMA, check_spec)


def freeze(spec: dict) -> tuple[dict, str]:
    frozen = json.loads(json.dumps(spec, sort_keys=True))
    return frozen, sha256_json(frozen)


def render_instruction(spec: dict) -> str:
    """Agent-visible requirement text: behaviour only, never tests or reference code."""
    lines = [f"# {spec['title']}", "", spec["problem_statement"].strip(), "", "## Current behaviour", "",
             spec["current_behaviour"].strip(), "", "## Required behaviour", "", spec["required_behaviour"].strip(),
             "", "## Public interface", ""]
    for item in spec["public_interface"]:
        signature = item["signature"].strip().removeprefix("def ").removeprefix("class ").rstrip(":")
        lines.append(f"- `{signature}`: {item['description'].strip()}")
    lines += ["", "## Acceptance criteria", ""]
    lines += [f"{i}. {ac['text'].strip()}" for i, ac in enumerate(spec["acceptance_criteria"], start=1)]
    for title, key in (("Boundary conditions", "boundary_conditions"), ("Error behaviour", "error_behaviour"),
                       ("Backward compatibility", "backward_compatibility"), ("Out of scope", "out_of_scope")):
        if spec.get(key):
            lines += ["", f"## {title}", ""] + [f"- {x.strip()}" for x in spec[key]]
    lines += ["", "Existing Click behaviour and tests must remain unchanged unless stated above.", ""]
    return "\n".join(lines)
