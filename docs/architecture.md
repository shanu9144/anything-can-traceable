# Architecture

## Target pipeline (later phases)

```mermaid
flowchart LR
  G[Generation] --> F[Frozen artifacts]
  F --> M[Mechanical verification]
  M -->|pass| A[Independent AI audit]
  M -->|fail| R[Repair]
  A -->|accept| P[Publication]
  A -->|reject| R
  R --> F
```

1. **Generation**: proposes a feature task, a reference solution and tests against the frozen baseline SHA.
2. **Frozen artifacts**: the candidate is hashed into a manifest. Everything downstream refers to those hashes.
3. **Mechanical verification**: deterministic gates run in Docker, for example "tests fail on the baseline" and "tests pass with the reference". The verdict comes from real exit codes and JUnit artifacts.
4. **Independent AI audit**: a configured auditor reviews the frozen artifacts in a fresh, bounded context. It may use a distinct model or an explicitly configured same-model mode, which is labelled separately.
5. **Acceptance or repair**: a repair creates a new artifact set. All previous verification is invalidated.
6. **Publication**: only candidates with passing gates and audit, plus reproducible evidence, are packaged as Harbor tasks.

## Design principles
- Deterministic gates take precedence over AI verdicts. An auditor cannot override a failed gate.
- Auditors are read-only.
- Failed candidates cannot publish themselves. Publication is a separate step that checks the evidence.
- Any repair invalidates prior verification.
- Every accepted task has reproducible evidence: baseline SHA, image digest, commands, logs, JUnit and a manifest.
- Model-generated text is never treated as proof of execution.

## Phase 0 components
| Module | Responsibility |
|---|---|
| `config.py` | Validated TOML configuration. Unknown top-level sections are kept for later phases. Credential-like keys are rejected |
| `execution.py` | Runs commands from argument vectors only (no shell). Handles timeouts and redaction, and separates `failed`, `timeout` and `environment_error` |
| `preflight.py` | Real probes for Python, Git, the Docker CLI, the daemon, container runs, disk space and Harbor |
| `baseline.py` | Clone, tag selection, SHA resolution, detached worktree, uv.lock pinning, Docker build and pytest run |
| `pytest_report.py` | Parses JUnit XML and `--collect-only` output and applies the baseline acceptance rules |
| `evidence/` | Unique run directories, the event log, the SHA-256 manifest and its verification |

## Phase 1: mechanical verification core

```mermaid
flowchart LR
  P[Task package] --> V[Static validation G01-G06, G18]
  V --> S[Frozen copy + package digest]
  S --> N[harbor run -a nop]
  S --> O[harbor run -a oracle]
  N --> R[Reconciliation: claims vs raw JUnit, reward recompute]
  O --> R
  R --> G[Gates G07-G17]
  G --> D[Mechanical verdict]
  D --> M[Sealed SHA-256 manifest]
```

| Module | Responsibility |
|---|---|
| `packaging/models.py` | `TaskSpec`, `BaselineInfo`, `Resources`: the structured inputs that later AI-generated artifacts will use |
| `packaging/builder.py` | Deterministic templates (`templates/task/`). Loads baseline facts only from verified, untampered Phase 0 evidence. Packages are immutable once built |
| `packaging/integrity.py` | Static validation: structure, Harbor `TaskConfig`, metadata, inventories, protected paths, credentials, leakage heuristics. Package snapshot digest |
| `verification/harbor_runner.py` | Real `harbor run` with a scrubbed environment, a unique jobs dir, artifact discovery, reward extraction and environment-error classification |
| `verification/pytest_results.py` | Readers for in-container claims, plus outcomes derived independently from raw JUnit XML |
| `verification/rewards.py` | The official reward rule as a pure function, with tolerance `1e-9` |
| `verification/reconciliation.py` | Read-only comparison of task ID, base commit, inventories, outcomes, counts, rewards and package digest |
| `verification/gates.py` | Gate model (PASS/FAIL/BLOCKED/ERROR/NOT_RUN) and the verdict rule |
| `verification/verifier.py` | Orchestration (`verify`) and the pure `evaluate_gates` |
| `templates/task/tests/verifier.py` | In-container verifier: collects first, runs only collected IDs, records per-test outcomes via `act_pytest_recorder.py`, writes `reward.txt` |

### Test classification
- **FAIL_TO_PASS** (feature) tests live in the package `tests/`. They run with `--rootdir=/tests` and Click's
  `pyproject.toml`, and their IDs look like `test_feature.py::test_x`.
- **PASS_TO_PASS** (regression) tests are Click's own tests that **passed** in the verified Phase 0 run (2434).
  The 24 platform skips and 1 xfail at baseline are excluded explicitly; the default `-m 'not stress'`
  deselection is unchanged.
- Every requested ID is collected first. IDs that weren't collected are recorded as `missing` or `collection_error`
  and never run. pytest's exit code is recorded but never used on its own as a verdict.

### Mechanical gates
| Gate | Passes when |
|---|---|
| G01 | All mandatory files are present and non-empty; no symlinks or path escapes; metadata complete; patch is a `diff --git`; no credentials |
| G02 | The installed Harbor `TaskConfig` accepts `task.toml` and every key is a Harbor-defined field |
| G03 | Metadata `repository_url` and `base_commit` equal the verified Phase 0 baseline |
| G04 | The Phase 0 run's manifest verifies and its summary is `verified` |
| G05 | `git apply --check` succeeds on the clean baseline worktree |
| G06 | Inventories are non-empty, unique and disjoint, with valid IDs; PASS_TO_PASS ⊆ baseline-passed tests |
| G07 / G11 | Harbor exited 0, exactly one trial, no `exception_info`, numeric reward, in-container verifier status `ok` |
| G08 / G12 | Harbor reward **and** independently recomputed reward equal 0.0 (NOP) / 1.0 (Oracle) |
| G09 | Every PASS_TO_PASS test passes under NOP, matching baseline evidence |
| G10 | Every FAIL_TO_PASS test fails under NOP in its call phase, with no broken-test error type |
| G13 / G14 | Every FAIL_TO_PASS / PASS_TO_PASS test passes under Oracle (raw JUnit-derived) |
| G15 | Harbor and in-container rewards equal the host recomputation (both runs) |
| G16 | Package digest unchanged; all non-reward reconciliation checks pass |
| G17 | The patch touches no protected paths (`tests/`, `conftest.py`, `pyproject.toml`, ...); NOP changes nothing; Oracle changes only patch paths |
| G18 | Static isolation heuristics find no solution or verifier leakage |

Verdict: any FAIL gives `MECHANICAL_FAIL`; otherwise any BLOCKED, ERROR, NOT_RUN or missing gate gives `INCOMPLETE`;
only if all 18 pass is the result `MECHANICAL_PASS`. Gate code that raises an exception produces ERROR, never PASS.
This is not a global acceptance decision.

### Evidence reconciliation
The in-container verifier's output (`*-results.json`, `verifier-summary.json`) is treated as **claims**. The host
independently:
- derives per-test outcomes from the raw JUnit XML;
- recomputes the reward with its own implementation of the rule;
- compares task ID, base commit (claimed and observed `HEAD`), required inventories, per-test outcomes,
  claimed and observed counts, Harbor, verifier and recomputed rewards, and the package digest before and after.

Any missing, malformed or inconsistent item fails a check. Reconciliation only reads raw evidence.

### Error handling
An environmental failure (Harbor error, trial exception, null reward, verifier infrastructure error) fails G07 or G11 and
sets the dependent gates to NOT_RUN, so it can never count as a legitimate NOP failure. If preflight is missing a
container engine or Harbor, the gates are BLOCKED. Failed runs are kept; every run uses a new directory.

### Known limitations
- **Static leakage detection (G18) is heuristic.** It looks for duplicated hidden files, marker strings in
  `environment/` and verbatim patch lines in `instruction.md`. It can't detect paraphrased leaks or semantic hints.
- **The G10 broken-test check is heuristic** (a list of crash types). It can't prove a failure reflects the intended
  behaviour.
- **Network isolation:** `network_mode = "no-network"` is configured and accepted by Harbor. Its enforcement is
  Harbor's egress control; I haven't verified it independently.
- **The in-container verifier runs as root in the agent's container.** A malicious agent could in principle tamper
  with the verifier. That's acceptable for NOP and Oracle, but agent evaluation should use a separate verifier
  environment.
- `--no-delete` (participant guide) leaves trial containers running; clean them up with `docker ps -a`.
- Hashes detect later modification; they don't prove that execution happened.

## Phase 2: repository intelligence engine

```mermaid
flowchart LR
  C[Verified baseline commit<br/>git ls-tree / cat-file] --> I[File inventory]
  C --> A[AST index<br/>stdlib ast, no execution]
  A --> D[Dependency index<br/>confirmed vs heuristic]
  P0[Phase 0 pytest inventory<br/>+ JUnit outcomes] --> T[Test index]
  A --> T
  C --> M[Docs + changelog index]
  CFG[capabilities.toml] --> K[Capability index]
  A --> K
  T --> K
  M --> K
  U[origin/main, read-only] --> S[Upstream snapshot]
  I & A & D & T & M & K & S --> X[(Sealed cache<br/>keyed by immutable inputs)]
  X --> R[Retrieval: context bundles<br/>re-verified against the commit]
```

| Module (`intelligence/`) | Responsibility |
|---|---|
| `gitsource.py` | `CommitSnapshot`: file list and blob content of one exact commit; verbatim line ranges; path validation |
| `inventory.py` | Categories, size, SHA-256, git blob, line count; excludes caches, venvs, build output, credential files and content flagged as a credential |
| `ast_index.py` | Modules, classes, functions, async functions, methods, nested scopes (`<locals>`), signatures, parameters, defaults, annotations, decorators, docstrings, imports, bases, `__all__`, explicit re-exports, references; parse failures recorded |
| `relations.py` | Name resolution through imports, module scope and re-exports (`confirmed_static`); `self`/`cls` dispatch through the class hierarchy (`heuristic`) |
| `testmap.py` | Phase 0 node IDs mapped to test functions; associations `static_reference` / `heuristic_self_dispatch` / `heuristic_test_name` / `heuristic_file_name` |
| `docs_index.py` | MyST heading sections, fenced examples, `{eval-rst}` autodoc targets, `{class}`/`{meth}` roles, inline options, `CHANGES.md` entries |
| `capabilities.py` | Configurable categories (`templates/intelligence/capabilities.toml`) matched against real symbols; unmatched patterns are reported |
| `upstream.py` | Read-only snapshot of `origin/<ref>`: SHA, merge base, ahead/behind, changed files, symbol and changelog state vs. the baseline |
| `engine.py` | Artifact build, cache key, integrity-checked cache reuse and quarantine, evidence run, statistics recomputed from the artifacts |
| `retrieval.py` | Deterministic scoring, one-hop traversal, budget shares, outlines instead of truncation, bundle verification |

### How later phases use it
Feature discovery, generation and auditing will get **context bundles** rather than raw files. Every snippet carries
its path, line range and SHA-256, and `verify_bundle` re-checks it against the commit. The `test_index.pass_to_pass`
list (2434 IDs) is the same regression inventory Phase 1 uses. Upstream screening results go with each candidate
feature as **signals for review**, never as proof of novelty.

### Known limitations (Phase 2)
- **Not a runtime call graph.** Calls through local variables (`ctx = Context(); ctx.run()`), `getattr`, callbacks,
  fixtures and dynamic dispatch are not resolved. `self.x` resolution is labelled heuristic because subclasses may
  override it.
- **Coarse parametrized tests.** A parametrized node ID maps to its shared test function; per-parameter behaviour
  is not distinguished.
- **Heuristic doc mentions.** These are inline-code tokens that resolve to exactly one public symbol. Autodoc
  directives and roles are the confirmed links.
- **Keyword-based upstream screening** can miss renamed or semantically equivalent features.

## Phase 3: autonomous task generation

```mermaid
stateDiagram-v2
  [*] --> DISCOVERED
  DISCOVERED --> SCREENED: scope + source refs + deterministic novelty
  DISCOVERED --> REJECTED
  SCREENED --> SPECIFIED: model review + spec frozen (sha256)
  SPECIFIED --> TESTS_GENERATED: collect + clean baseline failure (sandbox)
  TESTS_GENERATED --> SOLUTION_GENERATED: patch + feature/regression pass (sandbox)
  TESTS_GENERATED --> REPAIR_PENDING
  REPAIR_PENDING --> SOLUTION_GENERATED
  SOLUTION_GENERATED --> PACKAGED: Phase 1 builder + validation
  PACKAGED --> MECHANICAL_RUNNING: Phase 1 verifier (real Harbor)
  MECHANICAL_RUNNING --> MECHANICAL_PASS: verdict.json for this package digest
  MECHANICAL_RUNNING --> MECHANICAL_FAIL
  MECHANICAL_FAIL --> REJECTED
  MECHANICAL_FAIL --> BLOCKED: environment / evidence
  MECHANICAL_PASS --> PENDING_AUDIT
```

| Module | Responsibility |
|---|---|
| `llm/client.py` | OpenAI-compatible and native Ollama clients; bounded retries and global request budget across routed clients; redacted per-call records with raw response, model completion status, latency, and usage; local Ollama routing releases inactive configured models before switching stages |
| `llm/schemas.py` | Small JSON-schema validator plus the candidate, novelty, spec, tests and edits schemas |
| `llm/prompts.py` | Per-stage prompts; the test prompt has no solution input, the solution prompt has no test input |
| `generation/discovery.py` | Area selection from the capability index, candidate validation against the intelligence index, similarity |
| `generation/novelty.py` | Deterministic baseline/upstream/duplicate checks; labelled model semantic review |
| `generation/specification.py` | Behavioral response validation; host composition of baseline, source, callable, signature, edit, boundary, acceptance-ID, and documentation-policy facts; freezing (SHA-256) and instruction rendering |
| `generation/test_generator.py`, `generation/test_dsl.py` | Typed test-plan validation, deterministic AST-based pytest compilation, static checks, baseline-failure classification |
| `generation/identifiers.py` | Stable host-assigned IDs for source symbols, files, and existing tests |
| `generation/solution_generator.py` | Temporary worktree; host-resolved symbol body and insertion edits plus bounded legacy edits; source identity, AST boundary, scope and size checks; `git diff` patch |
| `generation/sandbox.py` | Docker pre-checks in the Phase 0 baseline image (`--network none`, all capabilities dropped, memory and PID limits) and a network probe |
| `generation/models.py` | States, legal transitions, the guarded MECHANICAL_PASS path, failure routing |
| `generation/pipeline.py` | Orchestration, repair budget, persistence and resume, evidence, optional cleanup of only this run's containers |

### Security model
- **Generated code is untrusted.** On the host it is only parsed (`ast`) and written as text. It runs only inside
  Docker: in the sandbox, and in Harbor trials. The model credential never enters any container or package.
- **Network isolation.** The sandbox's `--network none` was **probed and confirmed** in each run (`Network is
  unreachable`). Harbor's `no-network` is configured but not independently probed.
- **Not adversarially isolated.** The Harbor verifier shares the agent's container (see the Phase 1 limitations).

### Known limitations (Phase 3)
- **Weak free model.** The free reasoning model is slow and sometimes returns invalid JSON or spends its output
  budget on hidden reasoning. Retries and the request budget bound the cost.
- **No auto-repair after packaging.** A failure in the Harbor run is not repaired automatically, because the sandbox
  pre-checks should catch the same issues first.
- **Novelty can't be proven.** Model review supplements deterministic screening; it is not proof.
- **Basic diversity policy:** round-robin across capability areas, low complexity first.

### Phase 3.1: structured generation reliability

Ollama test generation returns a typed JSON scenario plan. The host validates references, literals, operation fields and
acceptance coverage, then compiles deterministic `test_tNN` functions and criterion mappings. Tests still have to
collect and fail cleanly in the baseline Docker image, and implementations still have to pass feature and full
pass-to-pass regression checks before packaging. Implementation edits may target a stable symbol ID; the host resolves
its path and checks the indexed source hash and AST boundary before applying a body replacement or insertion.
Separate local models can be configured as `[generation.models]` entries for discovery, test generation, and
implementation. A real candidate run is required to establish end-to-end reliability; unit tests alone do not count.

## Phase 4: independent semantic audit

The standalone `audit` command reads a sealed mechanical verification run, confirms the mandatory gates, verdict,
package digest, baseline identity and NOP/Oracle reconciliation, then creates a separate sealed audit evidence run.
The auditor uses the existing LLM client and verified repository intelligence retrieval. Its bounded context includes
the task instruction and frozen acceptance criteria, test mapping where available, feature tests, reference patch,
retrieved baseline and upstream evidence, gate results, reconciled outcomes and artifact hashes. The prompt marks all
supplied artifact text as untrusted. No filesystem mutation or command tool is exposed to the model. Failed or
unavailable mechanical evidence cannot reach the model client.

The response is validated against dimensions A01–A10, finding severity and known evidence references. The final
decision is set by the orchestrator:

| Mechanical evidence | Semantic audit | Decision |
|---|---|---|
| Explicit verdict or gate failure | Not run | `REJECTED_MECHANICAL` |
| Missing or incomplete evidence | Not run | `PENDING_AUDIT` |
| Pass | `FAIL` | `REJECTED_SEMANTIC` |
| Pass | unavailable, malformed, inconclusive, or any required dimension incomplete | `PENDING_AUDIT` |
| Pass | `PASS`, all ten dimensions pass, no high/medium finding | `VERIFIED` |

`VERIFIED` is an audit decision, not publication; a later publication step must still check evidence. Development
fixtures can be audited for demonstration but are excluded from generated-task counts. The generation state machine
uses the orchestrator-owned `apply_audit_result` bridge after mechanical verification and any configured mandatory
mutation policy. The standalone `audit` command remains available for existing verification runs.

The current configuration routes discovery and test generation to local Ollama `qwen2.5-coder:3b`, and novelty,
specification and implementation to local Ollama `qwen3:8b`. The auditor also uses local `qwen3:8b`; an audit of a
task generated by this configuration would therefore be same-model, not `CROSS_MODEL`. The stage router unloads
inactive configured models before local model switches to fit WSL memory. See
[prototype status](prototype-status.md) for current execution results and limits.

## Phase 5: integrated production workflow

### Generation and acceptance

`generate` uses one of three bounded profiles (`constrained`, `standard`, `advanced`) for candidate pool, complexity,
context, edit size, request budget, repairs, and deadline. These controls only bound work; all verification gates
remain mandatory. Candidate specifications and feature tests are frozen before solution generation. Edits apply in a
detached worktree at the verified baseline SHA, with exact unique anchors, allowed source paths, syntax parsing,
file/byte caps, and a runtime-behaviour check. Git creates the patch from that baseline.

The state machine is orchestrator-owned. A candidate must pass Harbor mechanics before mutation and audit. If
mutation is mandatory by config, its quality policy must pass before the candidate enters audit. An unavailable,
invalid, incomplete, or inconclusive audit leaves the candidate `PENDING_AUDIT`. Only a validated semantic pass can
produce `VERIFIED`. The requested generation count counts `VERIFIED` candidates; mechanical passes and pending work
are reported separately. The run is sequential and bounded, and sealed candidate state can be resumed.

Deterministic duplicate screening compares behaviour and public API changes against fixtures, prior registry entries,
and candidates in the current batch. Model-assisted novelty review is separately labelled and is not proof of
uniqueness. Queue ordering rotates across capability areas and prefers lower-complexity candidates.

### Phase 3.2: risk-aware recovery

Discovery starts with additive utilities, configuration defaults, parameter types, tests, and help extensions. The
constrained profile bounds its candidate pool and implementation edits, and screens proposals with a deterministic
0–100 estimate based on the repository intelligence index: source size, incoming static references, associated
tests, module imports, inheritance edges, public exposure, expected changed symbols, and files. Each factor and its
evidence are recorded with the candidate. Weights and the maximum accepted score are configurable under
`[generation.risk]`. This estimate is a prioritization heuristic; it is not a complete dependency graph or a guarantee
of correctness.

Novelty review receives retrieved source, documentation, tests, and upstream evidence. A model verdict of
`uncertain` rejects the candidate, and identical or unclear current/requested behavior is rejected deterministically.
Implementation prompts receive only selected source symbols, their related interfaces and dependencies, and relevant
documentation, with host-assigned symbol IDs. The patch gate checks changed symbol scope and count in addition to
file and byte limits. Repair diagnostics identify failed criteria or group regressions by module and changed symbol.

Intermediate implementation validation is progressive: patch/syntax checks, generated feature tests, related baseline
tests, then the complete regression inventory. A failed mandatory stage stops later test stages, which are recorded as
`NOT_RUN`; Harbor runs only after the complete regression inventory passes. Final Harbor acceptance still requires the
unchanged G01–G18 gates and full regression inventory.

### Mutation evidence

`verification/mutation.py` generates AST mutants only from implementation lines touched by the frozen reference patch.
Supported operators include comparison substitution, boolean operator substitution, condition inversion, and
controlled primitive return changes. Mutants run through the Docker sandbox against feature tests and the baseline
regression suite. A kill requires complete feature-test outcomes with assertion failures; skips, collection issues,
missing results, timeouts, and environment failures cannot inflate the score. The score denominator is `KILLED +
SURVIVED`; equivalence remains unassessed unless independently established. Mutation policy is configurable and
reported separately from gates G01–G18.

### Reports and publication

`report` consumes sealed generation, verification, audit, and mutation evidence read-only. It records source run IDs,
manifest hashes, explicit denominators, fixture exclusions, and missing evidence. Outputs are `summary.json`,
`report.html`, `task_matrix.csv`, `failure_analysis.json`, `model_usage.json`, `sources.json`, and `reproduction.md`.
The HTML file is standalone. A report is a derived run with its own manifest.

`publish` copies only generated `VERIFIED` packages to a separate export directory. It rechecks the generation run,
baseline, package digest, package validation, exact G01–G18 verdict, audit evidence and configured mutation policy.
The export manifest lists task classification, hashes, source evidence, and baseline identity. Fixtures and pending
tasks are never included.

### Remaining execution boundary

Task tests and mutants run in Docker with `--network none`. The code records actual sandbox probe results where
available. Harbor's configured `no-network` mode has not been independently probed, and the verifier shares the
agent container. This workflow does not claim adversarial isolation. WSL is the primary execution environment;
`scripts/wsl.sh` syncs source without overwriting WSL-owned runs, repositories, local config, or environments.

## Credits
The evidence-gate and path-isolated audit design is inspired by VeriLoop. Its ideas were the inspiration;
this implementation is our own and no VeriLoop code was copied:
- https://github.com/shangliy/VeriLoop
- https://arxiv.org/abs/2611.38363
