"""Frozen task specifications and agent-facing instructions."""

from __future__ import annotations

import json
import re

from ..llm import prompts
from ..llm.schemas import SPEC_SCHEMA, SchemaError
from .models import sha256_json


def check_spec(spec: dict, candidate: dict | None = None) -> None:
    ids = [ac["id"] for ac in spec["acceptance_criteria"]]
    if len(ids) != len(set(ids)):
        raise SchemaError("acceptance criterion ids must be unique")
    for text in json.dumps(spec).lower().split("```")[1::2]:
        if "def " in text or "class " in text:
            raise SchemaError("specification must not contain implementation code")
    if candidate:
        # Keep additions anchored to the discovered API contract. In particular, a parameter
        # addition must name its owning callable and parameter; naming only the enclosing class
        # makes the implementation edit ambiguous (and invites class-as-function patches).
        for change in candidate.get("public_api_changes", []):
            target = change.get("name", "")
            if ":" not in target:
                continue
            owner, parameter = target.rsplit(":", 1)
            owner_tail = ".".join(owner.split(".")[-2:])
            found = any(
                item.get("name", "").split(":", 1)[0].removeprefix("click.").endswith(owner_tail)
                for item in spec["public_interface"]
            )
            if not found:
                raise SchemaError(f"public_interface must preserve the new parameter contract "
                                  f"and owning callable for {owner}:{parameter}")
        text = " ".join([spec.get("required_behaviour", ""),
                         *(item.get("text", "") for item in spec.get("acceptance_criteria", []))]).lower()
        if re.search(r"\b(document|documentation|documented)\b", text):
            raise SchemaError("runtime feature specifications must use source-code behavior criteria; "
                              "documentation changes are outside the permitted implementation files")


def finalize_spec(candidate: dict, response: dict, host_contract: dict) -> dict:
    """Compose the frozen task envelope from host-verified facts and model behavior proposals."""
    required = candidate.get("acceptance_criteria", [])
    requirements = response.get("requirements", [])
    echoed = [item.get("candidate_requirement") for item in requirements]
    if len(echoed) != len(required) or sorted(echoed) != sorted(required):
        raise SchemaError("specification requirements must preserve every candidate acceptance criterion exactly once")
    if response.get("documentation_deliverables"):
        raise SchemaError("documentation deliverables are prohibited by the source-only implementation policy")
    if not host_contract.get("baseline_commit") or not host_contract.get("source_references"):
        raise SchemaError("host contract requires a verified baseline identity and source references")
    criteria = []
    for index, item in enumerate(requirements, 1):
        if re.search(r"\b(document|documentation|documented)\b", item["acceptance_requirement"].lower()):
            raise SchemaError("runtime acceptance requirements must describe executable behavior, not documentation")
        criteria.append({"id": f"AC{index:02d}", "text": item["acceptance_requirement"].strip() +
                         f" Scenario: {item['scenario'].strip()} Expected outcome: {item['expected_outcome'].strip()}"})
    spec = {
        "title": candidate["title"],
        "problem_statement": candidate.get("motivation", candidate["current_behaviour"]),
        "current_behaviour": candidate["current_behaviour"],
        "required_behaviour": response["proposed_behaviour"],
        "public_interface": host_contract["public_interface"],
        "acceptance_criteria": criteria,
        "boundary_conditions": response["boundary_conditions"],
        "error_behaviour": response["error_behaviour"],
        "backward_compatibility": [candidate.get("backward_compatibility", "")] + response["backward_compatibility"],
        "out_of_scope": response["out_of_scope"],
        "host_contract": host_contract,
        "documentation_policy": "source_only; documentation deliverables are prohibited",
        "documentation_deliverables": [],
        "acceptance_requirements": requirements,
    }
    check_spec(spec, candidate)
    return spec


def generate_spec(candidate: dict, bundle: dict, client, host_contract: dict) -> tuple[dict, list]:
    response, records = client.complete_json("specification", prompts.specification(candidate, bundle, host_contract),
                                             SPEC_SCHEMA)
    return finalize_spec(candidate, response, host_contract), records


def freeze(spec: dict) -> tuple[dict, str]:
    frozen = json.loads(json.dumps(spec, sort_keys=True))
    # Criterion references belong to the host. A model may suggest labels, but they cannot
    # collide, disappear, or change between the frozen specification and test generation.
    for index, criterion in enumerate(frozen["acceptance_criteria"], 1):
        criterion["id"] = f"AC{index:02d}"
    return frozen, sha256_json(frozen)


def render_instruction(spec: dict) -> str:
    """Agent-visible requirement text: behaviour only, never tests or reference code."""
    lines = [f"# {spec['title']}", "", spec["problem_statement"].strip(), "", "## Current behaviour", "",
             spec["current_behaviour"].strip(), "", "## Required behaviour", "", spec["required_behaviour"].strip(),
             "", "## Public interface", ""]
    for item in spec["public_interface"]:
        signature = item["signature"].strip().removeprefix("def ").removeprefix("class ").rstrip(":")
        lines.append(f"- `{signature}`: {item['description'].strip()}")
    contract = spec.get("host_contract", {})
    lines += ["", "## Implementation boundaries", "",
              f"Baseline: `{contract.get('baseline_commit', 'unknown')}`"]
    for symbol in contract.get("symbols", []):
        lines.append(f"- `{symbol['id']}` ({symbol['symbol_kind']}): `{symbol.get('signature') or '(no signature)'}`; "
                     f"permitted edits: {', '.join(symbol['permitted_operations']) or 'none'}")
    for path in contract.get("implementation_boundaries", []):
        lines.append(f"- Change only `{path}`")
    lines += ["", "## Acceptance criteria", ""]
    lines += [f"{i}. {ac['text'].strip()}" for i, ac in enumerate(spec["acceptance_criteria"], start=1)]
    for title, key in (("Boundary conditions", "boundary_conditions"), ("Error behaviour", "error_behaviour"),
                       ("Backward compatibility", "backward_compatibility"), ("Out of scope", "out_of_scope")):
        if spec.get(key):
            lines += ["", f"## {title}", ""] + [f"- {x.strip()}" for x in spec[key]]
    lines += ["", "Existing Click behaviour and tests must remain unchanged unless stated above.", ""]
    return "\n".join(lines)
