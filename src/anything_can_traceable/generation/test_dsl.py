"""Validated, non-executable test plan DSL and deterministic pytest compiler."""
from __future__ import annotations

import ast
import keyword
import math
import re
from typing import Any

from ..llm.schemas import SchemaError

PRIMITIVES = {"call", "construct", "method", "assert_return", "assert_output", "assert_exit_code",
              "assert_raises", "assert_attribute", "cli"}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def _value(value: Any, path: str) -> None:
    if value is None or isinstance(value, (str, int, bool)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaError(f"{path}: non-finite numbers are not supported")
        return
    if isinstance(value, list):
        for i, item in enumerate(value):
            _value(item, f"{path}[{i}]")
        return
    if isinstance(value, dict) and set(value) == {"ref"}:
        if isinstance(value["ref"], str) and _IDENT.fullmatch(value["ref"]):
            return
        raise SchemaError(f"{path}: ref must contain one valid local identifier")
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for k, v in value.items():
            _value(v, f"{path}.{k}")
        return
    raise SchemaError(f"{path}: unsupported value; use JSON literals or {{'ref': local_name}}")


def validate_plan(plan: Any, criteria: set[str], symbol_ids: set[str]) -> None:
    if not isinstance(plan, dict) or set(plan) != {"scenarios"} or not isinstance(plan["scenarios"], list):
        raise SchemaError("plan must contain only a scenarios array")
    scenarios = plan["scenarios"]
    if not 1 <= len(scenarios) <= 10:
        raise SchemaError("scenarios must contain 1..10 entries")
    covered: set[str] = set()
    for i, scenario in enumerate(scenarios, 1):
        p = f"scenarios[{i-1}]"
        if not isinstance(scenario, dict) or set(scenario) != {"criteria", "steps"}:
            raise SchemaError(f"{p}: expected criteria and steps")
        ids = scenario["criteria"]
        if not isinstance(ids, list) or not ids or any(x not in criteria for x in ids):
            raise SchemaError(f"{p}: unknown or missing acceptance criterion id")
        covered.update(ids)
        steps = scenario["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
            raise SchemaError(f"{p}: steps must contain 1..12 operations")
        locals_: set[str] = set()
        for j, step in enumerate(steps):
            q = f"{p}.steps[{j}]"
            if not isinstance(step, dict) or step.get("op") not in PRIMITIVES:
                raise SchemaError(f"{q}: unsupported operation")
            op = step["op"]
            allowed = {"op", "target_id", "args", "kwargs", "store", "method", "actual", "attribute",
                       "exception", "expected", "call"}
            if set(step) - allowed:
                raise SchemaError(f"{q}: unsupported fields {sorted(set(step)-allowed)}")
            target = step.get("target_id")
            required = {
                "call": {"target_id"}, "construct": {"target_id"}, "cli": {"target_id"},
                "method": {"target_id", "method"}, "assert_return": {"actual", "expected"},
                "assert_output": {"actual", "expected"}, "assert_exit_code": {"actual", "expected"},
                "assert_attribute": {"actual", "attribute", "expected"},
                "assert_raises": {"exception", "call"},
            }[op]
            if not required <= set(step):
                raise SchemaError(f"{q}: missing required fields {sorted(required - set(step))}")
            if op in {"call", "construct", "cli"} and target not in symbol_ids:
                raise SchemaError(f"{q}: unknown host symbol id {target!r}")
            if op == "method" and target not in locals_:
                raise SchemaError(f"{q}: method target must reference a constructed local")
            if "args" in step:
                if not isinstance(step["args"], list):
                    raise SchemaError(f"{q}.args must be an array")
                _value(step["args"], f"{q}.args")
            if "kwargs" in step:
                if not isinstance(step["kwargs"], dict):
                    raise SchemaError(f"{q}.kwargs must be an object")
                if any(not isinstance(k, str) or not _IDENT.fullmatch(k) or keyword.iskeyword(k)
                       for k in step["kwargs"]):
                    raise SchemaError(f"{q}.kwargs keys must be Python keyword identifiers")
                _value(step["kwargs"], f"{q}.kwargs")
            if "expected" in step:
                _value(step["expected"], f"{q}.expected")
            def check_refs(value: Any) -> None:
                if isinstance(value, dict) and set(value) == {"ref"}:
                    if value["ref"] not in locals_:
                        raise SchemaError(f"{q}: reference to unknown local {value['ref']!r}")
                elif isinstance(value, (list, dict)):
                    for child in (value.values() if isinstance(value, dict) else value):
                        check_refs(child)
            for key in ("args", "kwargs", "expected"):
                if key in step:
                    check_refs(step[key])
            if op in {"call", "construct", "method", "cli"}:
                store = step.get("store")
                if store is not None:
                    if not isinstance(store, str) or not _IDENT.fullmatch(store) or keyword.iskeyword(store):
                        raise SchemaError(f"{q}.store must be a local identifier")
                    if store in locals_:
                        raise SchemaError(f"{q}.store cannot overwrite an existing local")
                    locals_.add(store)
            if op in {"assert_return", "assert_output", "assert_exit_code", "assert_raises", "assert_attribute"}:
                if "expected" not in step and op not in {"assert_raises"}:
                    raise SchemaError(f"{q}: {op} requires expected")
                actual = step.get("actual", "result")
                if op != "assert_raises" and (not isinstance(actual, str) or not _IDENT.fullmatch(actual)):
                    raise SchemaError(f"{q}.actual must be a local identifier")
                if op != "assert_raises" and actual not in locals_:
                    raise SchemaError(f"{q}: actual must name a prior local result")
                if op == "assert_output" and not isinstance(step.get("expected"), str):
                    raise SchemaError(f"{q}.expected must be a string for output assertions")
                if op == "assert_exit_code" and (not isinstance(step.get("expected"), int) or
                        isinstance(step["expected"], bool)):
                    raise SchemaError(f"{q}.expected must be an integer for exit-code assertions")
            if op == "method" and (not isinstance(step.get("method"), str) or not _IDENT.fullmatch(step["method"])
                                     or step["method"].startswith("_")):
                raise SchemaError(f"{q}.method must be a simple method name")
            if op == "cli":
                if step.get("kwargs"):
                    raise SchemaError(f"{q}: CLI invocation accepts positional string args only")
                if any(not isinstance(v, str) for v in step.get("args", [])):
                    raise SchemaError(f"{q}: CLI args must all be strings")
            if op == "assert_attribute" and (not isinstance(step.get("attribute"), str) or
                                               not _IDENT.fullmatch(step["attribute"]) or
                                               step["attribute"].startswith("_")):
                raise SchemaError(f"{q}.attribute must be a simple attribute name")
            if op == "assert_raises":
                exc = step.get("exception")
                if exc not in {"ValueError", "TypeError", "RuntimeError", "KeyError", "LookupError"}:
                    raise SchemaError(f"{q}: unsupported exception type")
                call = step.get("call")
                if not isinstance(call, dict) or set(call) - {"target_id", "args", "kwargs"}:
                    raise SchemaError(f"{q}: assert_raises needs a bounded call object")
                if call.get("target_id") not in symbol_ids:
                    raise SchemaError(f"{q}: unknown symbol in exception call")
                if not isinstance(call.get("args", []), list) or not isinstance(call.get("kwargs", {}), dict):
                    raise SchemaError(f"{q}: exception call args/kwargs have invalid types")
                _value(call.get("args", []), f"{q}.call.args")
                _value(call.get("kwargs", {}), f"{q}.call.kwargs")
                check_refs(call.get("args", [])); check_refs(call.get("kwargs", {}))
    missing = criteria - covered
    if missing:
        raise SchemaError(f"acceptance criteria without scenarios: {sorted(missing)}")


def compile_plan(plan: dict, spec: dict, symbols: dict[str, dict]) -> tuple[str, dict[str, list[str]]]:
    criteria = {x["id"] for x in spec["acceptance_criteria"]}
    validate_plan(plan, criteria, set(symbols))
    body: list[ast.stmt] = [ast.Import(names=[ast.alias(name="click")]),
                            ast.ImportFrom(module="click.testing", names=[ast.alias(name="CliRunner")], level=0),
                            ast.Import(names=[ast.alias(name="pytest")])]
    roots = {symbols[sid]["module"].split(".")[0]
             for scenario in plan["scenarios"] for step in scenario["steps"]
             for sid in ([step["target_id"]] if step["op"] in {"call", "construct", "cli"} else []) +
                        ([step["call"]["target_id"]] if step["op"] == "assert_raises" else [])}
    for root in sorted(roots - {"click"}):
        body.append(ast.Import(names=[ast.alias(name=root)]))
    mapping: dict[str, list[str]] = {x: [] for x in sorted(criteria)}
    for i, scenario in enumerate(plan["scenarios"], 1):
        # The host assigns stable test identifiers from scenario order.
        name = f"test_t{i:02d}"
        mapping.update({c: mapping[c] + [name] for c in scenario["criteria"]})
        lines = [ast.Expr(value=ast.Constant(value="Covers: " + ", ".join(scenario["criteria"])))]
        for step in scenario["steps"]:
            op = step["op"]
            if op in {"call", "construct", "cli"}:
                sym = symbols[step["target_id"]]
                module, qual = sym["module"], sym.get("qualname") or sym.get("name") or sym["id"]
                root = module.split(".")[0]
                expr: ast.expr = ast.Name(id=root, ctx=ast.Load())
                for part in (qual.removeprefix(module + ".")).split(".") if qual != module else []:
                    if part and part != "<locals>":
                        expr = ast.Attribute(value=expr, attr=part, ctx=ast.Load())
                args = [_expr(v) for v in step.get("args", [])]
                kwargs = [ast.keyword(arg=k, value=_expr(v)) for k, v in step.get("kwargs", {}).items()]
                if op == "cli":
                    cli_args = ast.List(elts=args, ctx=ast.Load())
                    call = ast.Call(func=ast.Attribute(value=ast.Call(func=ast.Name(id="CliRunner", ctx=ast.Load()),
                        args=[], keywords=[]), attr="invoke", ctx=ast.Load()),
                        args=[expr], keywords=[ast.keyword(arg="args", value=cli_args)])
                else:
                    call = ast.Call(func=expr, args=args, keywords=kwargs)
                if "store" in step:
                    lines.append(ast.Assign(targets=[ast.Name(id=step["store"], ctx=ast.Store())], value=call))
                else:
                    lines.append(ast.Expr(value=call))
            elif op == "method":
                call = ast.Call(func=ast.Attribute(value=ast.Name(id=step["target_id"], ctx=ast.Load()),
                    attr=step["method"], ctx=ast.Load()), args=[_expr(v) for v in step.get("args", [])],
                    keywords=[ast.keyword(arg=k, value=_expr(v)) for k, v in step.get("kwargs", {}).items()])
                lines.append(ast.Assign(targets=[ast.Name(id=step["store"], ctx=ast.Store())], value=call)
                             if step.get("store") else ast.Expr(value=call))
            else:
                lines.append(_assertion(step, symbols))
        body.append(ast.FunctionDef(name=name, args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[],
            kw_defaults=[], defaults=[]), body=lines or [ast.Pass()], decorator_list=[]))
    module = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    source = ast.unparse(module) + "\n"
    for i, scenario in reversed(list(enumerate(plan["scenarios"], 1))):
        marker = f"def test_t{i:02d}():"
        source = source.replace(marker, f"# Covers: {', '.join(scenario['criteria'])}\n{marker}")
    ast.parse(source); compile(source, "<generated-tests>", "exec")
    return source, mapping


def _expr(value: Any) -> ast.expr:
    if isinstance(value, dict) and set(value) == {"ref"}:
        return ast.Name(id=value["ref"], ctx=ast.Load())
    if value is None or isinstance(value, (str, int, float, bool)):
        return ast.Constant(value=value)
    if isinstance(value, list):
        return ast.List(elts=[_expr(x) for x in value], ctx=ast.Load())
    if isinstance(value, dict):
        return ast.Dict(keys=[ast.Constant(value=k) for k in value], values=[_expr(v) for v in value.values()])
    raise SchemaError("unsupported literal")


def _assertion(step: dict, symbols: dict[str, dict]) -> ast.stmt:
    op = step["op"]
    actual = ast.Name(id=step.get("actual", "result"), ctx=ast.Load())
    expected = _expr(step.get("expected"))
    if op == "assert_attribute":
        actual = ast.Attribute(value=actual, attr=step["attribute"], ctx=ast.Load())
    if op == "assert_exit_code":
        actual = ast.Attribute(value=actual, attr="exit_code", ctx=ast.Load())
    if op == "assert_output":
        actual = ast.Attribute(value=actual, attr="output", ctx=ast.Load())
        comparison = ast.Compare(left=actual, ops=[ast.In()], comparators=[expected])
    elif op == "assert_raises":
        call_spec = step["call"]
        sym = symbols[call_spec["target_id"]]
        module, qual = sym["module"], sym.get("qualname") or sym.get("name") or sym["id"]
        root = module.split(".")[0]
        func: ast.expr = ast.Name(id=root, ctx=ast.Load())
        for part in qual.removeprefix(module + ".").split(".") if qual != module else []:
            if part and part != "<locals>":
                func = ast.Attribute(value=func, attr=part, ctx=ast.Load())
        call_expr = ast.Call(func=func, args=[_expr(v) for v in call_spec.get("args", [])],
            keywords=[ast.keyword(arg=k, value=_expr(v)) for k, v in call_spec.get("kwargs", {}).items()])
        exc = step["exception"]
        return ast.With(items=[ast.withitem(context_expr=ast.Call(func=ast.Attribute(
            value=ast.Name(id="pytest", ctx=ast.Load()), attr="raises", ctx=ast.Load()),
            args=[ast.Name(id=exc, ctx=ast.Load())], keywords=[]))], body=[ast.Expr(value=call_expr)])
    else:
        comparison = ast.Compare(left=actual, ops=[ast.Eq()], comparators=[expected])
    return ast.Assert(test=comparison, msg=None)
