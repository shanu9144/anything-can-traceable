from types import SimpleNamespace

import pytest

from anything_can_traceable.generation.risk import DEFAULT_WEIGHTS, score_candidate, validate_weights


def make_intel(incoming=0, tests=0, imports=0, inheritance=0, public=True):
    symbols = {"click.utils.echo": {"id": "click.utils.echo", "path": "src/click/utils.py",
                                    "start_line": 1, "end_line": 10, "is_public": public}}
    dependency = {
        "references": [{"source": f"click.core.Context.use{i}", "target": "click.utils.echo"}
                       for i in range(incoming)],
        "module_imports": [{"source": "click.core", "target": "click.utils"} for _ in range(imports)],
        "inheritance": [{"class": f"click.core.Child{i}", "resolved": "click.utils.echo"}
                        for i in range(inheritance)],
    }
    return SimpleNamespace(resolve_symbol=lambda name: name if name in symbols else None,
                            symbols=symbols, dependency=dependency,
                            symbol_tests={"click.utils.echo": [(f"tests/test_echo.py::test_{i}", "static")
                                                               for i in range(tests)]})


PROPOSAL = {
    "title": "Add an isolated echo utility",
    "source_references": [{"symbol": "click.utils.echo"}],
    "public_api_changes": [{"name": "click.utils.new_echo", "kind": "new_function"}],
    "target_files": ["src/click/utils.py"],
}


def test_risk_scoring_is_deterministic_and_penalizes_coupling():
    low = score_candidate(PROPOSAL, make_intel())
    high = score_candidate(PROPOSAL, make_intel(incoming=50, tests=20, imports=20, inheritance=5))
    assert low == score_candidate(PROPOSAL, make_intel())
    assert high["score"] > low["score"]
    assert high["heuristic"] is True
    assert "not a complete dependency analysis" in high["method"]


def test_risk_weights_are_configurable_but_bounded():
    assert validate_weights({"incoming_references": 50})["incoming_references"] == 50
    with pytest.raises(ValueError):
        validate_weights({"unreviewed_factor": 10})
    with pytest.raises(ValueError):
        validate_weights({"symbol_size": -1})


def test_unknown_symbols_are_explicitly_high_risk():
    proposal = {**PROPOSAL, "source_references": [{"symbol": "click.missing"}]}
    result = score_candidate(proposal, make_intel())
    assert result["factors"]["public_api_exposure"] == 1.0
    assert result["evidence"]["symbols"] == []
