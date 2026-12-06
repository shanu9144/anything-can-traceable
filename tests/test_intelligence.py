"""Repository-intelligence tests against a tiny REAL git repository built in tmp (synthetic content, real git).

The Phase 0 run created here is SYNTHETIC test input, not execution evidence.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from anything_can_traceable.config import config_from_dict
from anything_can_traceable.evidence import RunRecorder, verify_manifest, write_manifest
from anything_can_traceable.intelligence import Intelligence, IntelligenceError, index_repository, load_intelligence
from anything_can_traceable.intelligence import verify_bundle
from anything_can_traceable.intelligence.ast_index import index_module, module_name
from anything_can_traceable.intelligence.docs_index import index_changelog, index_markdown
from anything_can_traceable.intelligence.gitsource import CommitSnapshot, GitSourceError, validate_repo_path
from anything_can_traceable.intelligence.inventory import build_inventory, categories
from anything_can_traceable.intelligence.relations import CONFIRMED, HEURISTIC, Resolver, build_dependency_index
from anything_can_traceable.intelligence.upstream import acquire, snapshot_index

CORE = '''\
from __future__ import annotations

import typing as t

from .utils import echo


class BaseCommand:
    def invoke(self, ctx):
        return None


class Command(BaseCommand):
    """A command."""

    @property
    def name(self) -> str:
        return "x"

    def invoke(self, ctx: "Context", *args: int, flag: bool = False, **kw) -> int:
        echo("hi")
        return self.helper(1)

    def helper(self, n=2, /):
        return n

    class Inner:
        def deep(self):
            def nested():
                return 1
            return nested()


class Context:
    def run(self):
        cmd = Command()
        return cmd.invoke(self)


async def fetch(url: str = "x") -> None:
    """Async thing."""


@t.overload
def command(name: str) -> int: ...
@t.overload
def command(name: None) -> str: ...
def command(name=None):
    return Command()
'''

FILES = {
    "src/click/__init__.py": '"""Mini click."""\nfrom .core import Context as Context\n'
                             "from .core import command as command\nfrom .utils import echo as echo\n",
    "src/click/core.py": CORE,
    "src/click/utils.py": 'def echo(message=None, file=None, nl=True):\n    """Print a message."""\n'
                          "    return message\n",
    "tests/test_core.py": dedent("""\
        import click
        from click.core import Command


        def test_invoke_runs():
            assert Command().invoke(None) == 2


        def test_echo_basic():
            click.echo("x")


        class TestContext:
            def test_run(self):
                ctx = click.Context()
                assert ctx.run() == 2
        """),
    "docs/api.md": dedent("""\
        # API

        ```{currentmodule} click
        ```

        ## Context

        ```{eval-rst}
        .. autoclass:: Context
           :members:
        ```

        Use {meth}`Command.invoke` to run. The `echo` function prints. Pass `--verbose`.

        ```python
        click.echo("hi")
        ```

        ## Utilities

        Plain text about `format_filename`.
        """),
    "CHANGES.md": "## Version 1.0.1\n\nUnreleased\n\n- Add {meth}`Context.run`. {pr}`12`\n- Fix echo on\n"
                  "  windows. {issue}`7`\n",
    "pyproject.toml": '[project]\nname = "click"\nversion = "1.0"\nrequires-python = ">=3.10"\n',
    "LICENSE.txt": "BSD\n",
}
NODE_IDS = ["tests/test_core.py::test_invoke_runs", "tests/test_core.py::test_echo_basic",
            "tests/test_core.py::TestContext::test_run", "tests/test_core.py::test_echo_basic[param]"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> tuple[Path, str]:
    root = tmp_path / "mini"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    git(root, "config", "core.autocrlf", "false")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root, git(root, "rev-parse", "HEAD")


def phase0_run(tmp_path: Path, sha: str) -> Path:
    run = tmp_path / "phase0" / "run-synthetic"
    b = run / "baseline"
    b.mkdir(parents=True)
    (b / "summary.json").write_text(json.dumps({"status": "verified", "verified": True,
                                                "docker_image": {"base": "python@sha256:" + "a" * 64}}))
    (b / "repository.json").write_text(json.dumps({"repository_url": "https://example.invalid/click.git",
                                                   "commit_sha": sha, "release_tag": "1.0", "license": "BSD"}))
    (b / "test_inventory.json").write_text(json.dumps({"test_ids": NODE_IDS}))
    cases = "".join(f'<testcase classname="tests.test_core{"." + n.split("::")[1] if n.count("::") == 2 else ""}" '
                    f'name="{n.split("::")[-1]}"/>' for n in NODE_IDS)
    (b / "pytest.xml").write_text(f"<testsuites><testsuite tests='4'>{cases}</testsuite></testsuites>")
    (b / "test-requirements.lock.txt").write_text("pytest==9.0.2\n")
    write_manifest(run)
    return run


def make_cfg(tmp_path, repo_path, run, **extra):
    data = {"repository": {"path": str(repo_path)}, "output": {"runs_dir": str(tmp_path / "runs")},
            "verification": {"baseline_run": str(run)},
            "intelligence": {"cache_dir": str(tmp_path / "cache"), "upstream_enabled": False, **extra}}
    return config_from_dict(data, tmp_path)


# ------------------------------------------------------------------- AST


def _core():
    return index_module("src/click/core.py", CORE)


def _sym(record, ident):
    return next(s for s in record.symbols if s.id == ident)


def test_module_names():
    assert module_name("src/click/core.py") == "click.core"
    assert module_name("src/click/__init__.py") == "click"
    assert module_name("tests/test_x.py") == "tests.test_x"
    assert module_name("examples/my-app/app.py") is None


def test_node_id_split_with_colons_inside_parameters():
    from anything_can_traceable.intelligence.testmap import split_node_id
    assert split_node_id("tests/test_compat.py::test_strip[\\x1b[1;38:2::255:0:0m]") == (
        "tests/test_compat.py", ["test_strip"], "[\\x1b[1;38:2::255:0:0m]")
    assert split_node_id("tests/t.py::TestA::test_b") == ("tests/t.py", ["TestA", "test_b"], None)


def test_classes_methods_nested_and_async():
    r = _core()
    kinds = {s.id: s.kind for s in r.symbols}
    assert kinds["click.core.Command"] == "class"
    assert kinds["click.core.Command.invoke"] == "method"
    assert kinds["click.core.Command.Inner"] == "class"
    assert kinds["click.core.Command.Inner.deep.<locals>.nested"] == "function"
    assert kinds["click.core.fetch"] == "async_function"
    assert _sym(r, "click.core.Command.Inner.deep").parent == "click.core.Command.Inner"


def test_signatures_parameters_and_annotations():
    inv = _sym(_core(), "click.core.Command.invoke")
    assert inv.signature == "def invoke(self, ctx: 'Context', *args: int, flag: bool=False, **kw) -> int"
    kinds = [(p.name, p.kind, p.annotation, p.default) for p in inv.parameters]
    assert kinds == [("self", "positional_or_keyword", None, None), ("ctx", "positional_or_keyword", "'Context'", None),
                     ("args", "var_positional", "int", None), ("flag", "keyword_only", "bool", "False"),
                     ("kw", "var_keyword", None, None)]
    helper = _sym(_core(), "click.core.Command.helper")
    assert helper.parameters[1].kind == "positional_only" and helper.parameters[1].default == "2"


def test_decorators_docstrings_and_line_ranges():
    r = _core()
    name = _sym(r, "click.core.Command.name")
    assert name.decorators == ["property"] and name.start_line == name.def_line - 1
    cmd = _sym(r, "click.core.Command")
    lines = CORE.splitlines()
    assert lines[cmd.def_line - 1].startswith("class Command(BaseCommand)")
    assert cmd.docstring == "A command." and cmd.bases == ["BaseCommand"]
    assert lines[cmd.end_line - 1].strip() == "return nested()"


def test_overloads_primary_id_is_runtime_definition():
    r = _core()
    primary = _sym(r, "click.core.command")
    assert not primary.is_overload and primary.decorators == []
    stubs = [s for s in r.symbols if s.qualname == "click.core.command" and s.id != "click.core.command"]
    assert len(stubs) == 2 and all(s.is_overload and "@" in s.id for s in stubs)


def test_imports_and_reexports():
    init = index_module("src/click/__init__.py", FILES["src/click/__init__.py"])
    assert init.reexports == {"Context": "click.core.Context", "command": "click.core.command", "echo": "click.utils.echo"}
    core = _core()
    assert any(i.target == "click.utils.echo" and i.level == 1 for i in core.imports)
    assert any(i.alias == "t" and i.target == "typing" for i in core.imports)


def test_syntax_error_is_recorded_not_raised():
    r = index_module("src/click/bad.py", "def broken(:\n")
    assert r.parse_status == "syntax_error" and "line 1" in r.diagnostic and r.symbols == []


# ------------------------------------------------------------- relations


def _records():
    return [index_module(p, t) for p, t in FILES.items() if p.endswith(".py")]


def test_resolver_and_dependency_index():
    records = _records()
    res = Resolver(records)
    assert res.canonical("click.Context") == "click.core.Context"
    assert res.resolve("click.core", "click.core.Command.invoke", "echo") == ("click.utils.echo", CONFIRMED)
    assert res.resolve("click.core", "click.core.Command.invoke", "self.helper") == ("click.core.Command.helper",
                                                                                    HEURISTIC)
    dep = build_dependency_index([r for r in records if r.path.startswith("src/")], ("click",))
    assert {"class": "click.core.Command", "base": "BaseCommand", "resolved": "click.core.BaseCommand",
            "type": CONFIRMED, "path": "src/click/core.py", "line": 13} in dep["inheritance"]
    calls = {(e["source"], e["target"], e["type"]) for e in dep["references"] if e["is_call"]}
    assert ("click.core.Context.run", "click.core.Command", CONFIRMED) in calls
    edges = {(e["source"], e["target"], e["internal"]) for e in dep["module_imports"]}
    assert ("click.core", "click.utils", True) in edges and ("click.core", "typing", False) in edges
    assert dep["public_api"]["click.Context"] == "click.core.Context"


# ----------------------------------------------------------------- docs


def test_markdown_sections_refs_examples_and_options():
    sections = index_markdown("docs/api.md", FILES["docs/api.md"], "click")
    ctx = next(s for s in sections if s["title"] == "Context")
    assert ctx["heading_path"] == ["API", "Context"] and ctx["level"] == 2
    assert ctx["api_refs"][0]["target"] == "Context" and ctx["api_refs"][0]["module"] == "click"
    assert ctx["role_refs"][0]["target"] == "Command.invoke"
    assert [c["language"] for c in ctx["code_examples"]] == ["{eval-rst}", "python"]
    assert {o["token"] for o in ctx["options"]} == {"--verbose"}
    lines = FILES["docs/api.md"].splitlines()
    assert lines[ctx["start_line"] - 1] == "## Context" and lines[ctx["own_end_line"]] == "## Utilities"


def test_changelog_entries():
    entries = index_changelog("CHANGES.md", FILES["CHANGES.md"])
    assert [e["version"] for e in entries] == ["1.0.1", "1.0.1"]
    assert entries[1]["text"] == "Fix echo on windows. {issue}`7`" and entries[1]["end_line"] == 7
    assert entries[0]["role_refs"] == [{"role": "meth", "target": "Context.run"}] and entries[0]["issues"] == ["pr:12"]


# ------------------------------------------------------- git snapshot


def test_snapshot_reads_commit_not_working_tree(repo):
    root, sha = repo
    (root / "src/click/utils.py").write_text("def echo():\n    return 'LOCAL CHANGE'\n")
    (root / "src/click/untracked.py").write_text("x = 1\n")
    snap = CommitSnapshot(root, sha)
    assert "LOCAL CHANGE" not in snap.text("src/click/utils.py")
    assert "src/click/untracked.py" not in snap.entries()
    assert snap.lines("src/click/utils.py", 1, 1) == "def echo(message=None, file=None, nl=True):\n"


def test_snapshot_rejects_bad_inputs(repo):
    root, sha = repo
    with pytest.raises(GitSourceError):
        CommitSnapshot(root, sha[:12])
    snap = CommitSnapshot(root, sha)
    with pytest.raises(GitSourceError):
        snap.lines("src/click/utils.py", 0, 2)
    with pytest.raises(GitSourceError):
        snap.read("does/not/exist.py")


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x.py", "a/../b.py", "a//b", "a\\b", "", "./a"])
def test_invalid_repo_paths(bad):
    with pytest.raises(ValueError):
        validate_repo_path(bad)


def test_inventory_categories_hashes_and_exclusions(repo):
    root, sha = repo
    inv = build_inventory(CommitSnapshot(root, sha))
    files = {f["path"]: f for f in inv["files"]}
    assert files["src/click/__init__.py"]["categories"] == ["python_source", "package_init"]
    assert files["tests/test_core.py"]["categories"] == ["test"]
    assert files["CHANGES.md"]["categories"] == ["changelog"]
    assert files["docs/api.md"]["categories"] == ["documentation"]
    assert "license" in files["LICENSE.txt"]["categories"]
    assert "dependency_definition" in files["pyproject.toml"]["categories"]
    import hashlib
    assert files["src/click/utils.py"]["sha256"] == hashlib.sha256(FILES["src/click/utils.py"].encode()).hexdigest()
    assert files["src/click/utils.py"]["line_count"] == 3 and files["src/click/utils.py"]["baseline_commit"] == sha
    assert categories(".github/workflows/x.yaml") == ["project_config"]


def test_inventory_skips_credentials_and_excluded_paths(repo):
    root, _ = repo
    (root / ".env").write_text("X=1\n")
    (root / "notes.txt").write_text("OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "secrets")
    inv = build_inventory(CommitSnapshot(root, git(root, "rev-parse", "HEAD")))
    skipped = {s["path"]: s["reason"] for s in inv["skipped"]}
    assert skipped[".env"].startswith("excluded_pattern") and skipped["notes.txt"] == "possible_credential"
    assert ".env" not in {f["path"] for f in inv["files"]}


# -------------------------------------------------------------- upstream


def test_missing_upstream_is_recorded_not_assumed(repo):
    root, sha = repo
    status = acquire(root, CommitSnapshot(root, sha), "main", fetch=True, timeout=30)
    assert status["access"] == "unavailable" and status["sha"] is None
    assert status["fetch"]["status"] in ("failed", "environment_error")


def test_upstream_snapshot_classifies_changes(repo):
    root, sha = repo
    base = CommitSnapshot(root, sha)
    git(root, "checkout", "-q", "-b", "up")
    (root / "src/click/utils.py").write_text(FILES["src/click/utils.py"] + "\n\ndef pluralize(n):\n    return n\n")
    (root / "CHANGES.md").write_text(FILES["CHANGES.md"] + "- Add pluralize helper.\n")
    git(root, "commit", "-qam", "upstream work")
    git(root, "update-ref", "refs/remotes/origin/main", git(root, "rev-parse", "HEAD"))
    git(root, "checkout", "-q", "-")
    status = acquire(root, base, "main", fetch=False)
    assert status["access"] == "stale_local_ref" and status["commits_only_in_upstream"] == 1
    records = [index_module(p, t) for p, t in FILES.items() if p.startswith("src/")]
    baseline_symbols = {s.id: {"signature": s.signature, "bases": s.bases} for r in records for s in r.symbols}
    snap = snapshot_index(root, base, baseline_symbols, {e["text"] for e in index_changelog("CHANGES.md",
                                                                                          FILES["CHANGES.md"])}, status)
    states = {s["id"]: s["state"] for s in snap["symbols"]}
    assert states["click.utils.pluralize"] == "added_upstream" and states["click.utils.echo"] == "same_as_baseline"
    assert [e["text"] for e in snap["changelog_entries"] if e["state"] == "added_upstream"] == ["Add pluralize helper."]
    assert {"status": "M", "path": "src/click/utils.py"} in snap["changed_files"]
    assert git(root, "rev-parse", "HEAD") == sha  # baseline checkout untouched


# ---------------------------------------------------------- engine/cache


@pytest.fixture
def indexed(tmp_path, repo):
    root, sha = repo
    run = phase0_run(tmp_path, sha)
    cfg = make_cfg(tmp_path, root, run)
    summary = index_repository(cfg, RunRecorder(cfg.runs_dir))
    return cfg, summary, root, sha


def test_index_builds_artifacts_and_sealed_evidence(indexed):
    cfg, summary, root, sha = indexed
    assert summary["cache_status"] == "miss" and summary["evidence_manifest_ok"]
    run_dir = Path(cfg.runs_dir) / summary["run_id"]
    assert verify_manifest(run_dir).ok
    stats = summary["stats"]
    assert stats["test_nodes_indexed"] == 4 and stats["pass_to_pass"] == 4 and stats["parse_failures"] == 0
    assert stats["upstream"]["access"] == "disabled"
    (run_dir / "repository-intelligence/symbol_index.json").write_text("{}")
    assert not verify_manifest(run_dir).ok


def test_test_index_associations(indexed):
    cfg, _, root, _ = indexed
    artifact_dir, _ = load_intelligence(cfg)
    tests = {t["node_id"]: t for t in json.loads((artifact_dir / "test_index.json").read_text())["tests"]}
    run = tests["tests/test_core.py::TestContext::test_run"]
    assert {"symbol": "click.core.Context", "type": "static_reference"} in run["associations"]
    # `ctx.run()` goes through a local variable: not statically resolvable, so no association is claimed.
    assert not any(a["symbol"] == "click.core.Context.run" for a in run["associations"])
    echo = tests["tests/test_core.py::test_echo_basic"]
    assert {"symbol": "click.utils.echo", "type": "static_reference"} in echo["associations"]
    param = tests["tests/test_core.py::test_echo_basic[param]"]
    assert param["parametrized"] and param["function"] == "test_echo_basic" and param["location"]["start_line"] == 9
    assert {"symbol": "click.core", "type": "heuristic_file_name"} in run["associations"]


def test_sealed_index_run_can_be_used_without_cache_pointer(indexed):
    cfg, summary, _, _ = indexed
    (Path(cfg.intelligence_cache_dir) / "current.json").unlink()
    artifact_dir, stored = load_intelligence(cfg)
    assert artifact_dir == Path(cfg.runs_dir) / summary["run_id"] / "repository-intelligence"
    assert stored["_key"] == summary["cache_key"]


def test_cache_hit_tamper_and_invalidation(indexed, tmp_path):
    cfg, first, root, _ = indexed
    second = index_repository(cfg, RunRecorder(cfg.runs_dir))
    assert second["cache_status"] == "hit" and second["cache_key"] == first["cache_key"]
    (Path(first["cache_dir"]) / "test_index.json").write_text("{}")
    with pytest.raises(IntelligenceError):
        load_intelligence(cfg)
    third = index_repository(cfg, RunRecorder(cfg.runs_dir))
    assert third["cache_status"] == "invalid_rebuilt" and verify_manifest(Path(third["cache_dir"])).ok
    caps = tmp_path / "caps.toml"
    caps.write_text('[[capability]]\nid = "x"\ntitle = "X"\nsymbols = ["click.utils.*"]\n')
    cfg2 = make_cfg(tmp_path, root, cfg.baseline_run, capabilities_file=str(caps))
    fourth = index_repository(cfg2, RunRecorder(cfg2.runs_dir))
    assert fourth["cache_status"] == "miss" and fourth["cache_key"] != first["cache_key"]


def test_cache_rejects_other_baseline(indexed, tmp_path):
    cfg, _, root, _ = indexed
    (root / "src/click/utils.py").write_text("def echo():\n    return 2\n")
    git(root, "commit", "-qam", "next")
    other_run = phase0_run(tmp_path / "other", git(root, "rev-parse", "HEAD"))
    with pytest.raises(IntelligenceError):
        load_intelligence(make_cfg(tmp_path, root, other_run))


# ------------------------------------------------------------ retrieval


@pytest.fixture
def intel(indexed):
    cfg, _, root, _ = indexed
    artifact_dir, _ = load_intelligence(cfg)
    return Intelligence(artifact_dir, root)


def test_inspect_symbol(intel):
    data = intel.inspect("click.Context", include_source=True)
    assert data["resolved"] == "click.core.Context" and data["public_names"] == ["click.Context"]
    assert data["source"]["text"].startswith("class Context:")
    assert any(t["node_id"].endswith("TestContext::test_run") for t in data["tests"])
    assert any(d["title"] == "Context" for d in data["documentation"])
    with pytest.raises(KeyError):
        intel.inspect("click.DoesNotExist")


def test_context_bundle_is_traceable_and_verified(intel):
    bundle = intel.context(symbol="click.Context", max_chars=20000)
    ids = [s["id"] for s in bundle["symbols"]]
    assert ids[0] == "click.core.Context" and bundle["symbols"][0]["representation"] == "full_source"
    assert "click.core.Command" in ids  # one-hop static relation
    assert any(t["node_id"] == "tests/test_core.py::TestContext::test_run" for t in bundle["tests"])
    assert any(d["title"] == "Context" for d in bundle["documentation"])
    report = verify_bundle(bundle, intel, set(NODE_IDS))
    assert report["ok"], report["summary"]


def test_context_stable_ordering(intel):
    a = intel.context(query="invoke command context", max_chars=8000)
    b = intel.context(query="invoke command context", max_chars=8000)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_context_budget_and_outline(intel):
    bundle = intel.context(symbol="click.core.Command", max_chars=1000)
    assert bundle["budget"]["used_chars"] <= 1000
    included = {s["id"]: s for s in bundle["symbols"]}
    omitted = {o["id"] for o in bundle["omitted"]}
    # The requested symbol is never silently dropped: it is included (full or labelled outline) or listed as omitted.
    assert ("click.core.Command" in included) != ("click.core.Command" in omitted)
    cmd = included.get("click.core.Command")
    if cmd is not None and cmd["representation"] == "outline":
        assert cmd["text"].startswith("class Command") and "omitted" in cmd["note"]
    assert verify_bundle(bundle, intel, set(NODE_IDS))["ok"]


def test_context_excludes_overload_stubs_and_shares_budget(intel):
    bundle = intel.context(module="click.core", max_chars=6000)
    ids = [s["id"] for s in bundle["symbols"]]
    assert "click.core.command" in ids and not any("@" in i for i in ids)
    assert bundle["budget"]["used_chars"] <= 6000
    assert bundle["tests"] and set(bundle["budget"]["section_used"]) == {"symbols", "related", "tests",
                                                                         "documentation"}
    explicit = intel.context(symbol=next(s for s in intel.symbols if s.startswith("click.core.command@")))
    assert "@" in explicit["symbols"][0]["id"]


def test_context_detects_tampered_snippet(intel):
    bundle = intel.context(symbol="click.Context", max_chars=20000)
    bundle["symbols"][0]["text"] = bundle["symbols"][0]["text"].replace("Command()", "Evil()")
    assert not verify_bundle(bundle, intel, set(NODE_IDS))["ok"]


def test_context_unknown_inputs(intel):
    with pytest.raises(KeyError):
        intel.context(category="no-such-capability")
    with pytest.raises(ValueError):
        intel.context()


def test_capability_index_reports_unmatched(intel):
    cap = intel.capabilities["shell-completion"]
    assert cap["evidence_status"] == "no_source_evidence" and cap["symbols"] == []
    assert "click.shell_completion.*" in cap["unmatched_patterns"]
    utils = intel.capabilities["utilities"]
    assert any(s["qualname"] == "click.utils.echo" for s in utils["symbols"])


def test_screen_without_upstream(intel):
    result = intel.screen(["pluralize"])
    assert result["upstream_sha"] is None and "NOT screened" in result["status"]
