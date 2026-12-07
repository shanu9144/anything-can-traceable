# Decisions

## D1: Package name `anything_can_traceable`
A hyphenated directory isn't importable, so the package is `src/anything_can_traceable`. The CLI is
`python -m anything_can_traceable`, which takes the place of the `python -m benchforge` example in the brief.

## D2: Standard library plus `packaging`
The config uses `tomllib` and dataclasses instead of pydantic. `packaging` handles PEP 440 version ranges.

## D3: Baseline release selection
The baseline is the highest final `X.Y.Z` tag. Pre-release and dev tags are excluded. A config can pin
`release_tag` and/or `baseline_sha`. If both are set they must agree.

## D4: Build from `git archive`, not the worktree
The worktree is used to inspect files and check cleanliness. The image is built from a `git archive` of the SHA.
This means uncommitted or untracked files can never reach the image.

## D5: Test dependencies from the release's own `uv.lock`
Click 8.5.x declares test dependencies in `[dependency-groups].tests` and locks them in `uv.lock`. The pipeline
works out the transitive closure for that group and installs it with `pip --require-hashes`. The `pip freeze`
from inside the image is recorded.

## D6: Python version from the release's tox `env_list`
The highest CPython in `env_list` that satisfies `requires-python` is used. Click 8.5.1 gives 3.14. The base image
is resolved to a digest before the build.

## D7: Documented test command
`[tool.tox.env_run_base].commands`: `pytest -v --tb=short --basetemp=...`. We add `-p no:cacheprovider` and a
JUnit output. The release's default `addopts = -m 'not stress'` is kept and disclosed, because that is the documented
default run.

## D8: Test container isolation
The test container runs with `--network none`, `--cap-drop ALL` and `no-new-privileges`, as a non-root user. No env passthrough, no bind
mounts and no Docker socket. JUnit is copied out with `docker cp`.

## D9: Exit codes
0 ok, 1 verification failed, 2 usage/config error, 3 blocked by environment.

## D10: Docker or Podman
Docker may be blocked by organizational policy, so the engine is configurable (`auto`, `docker` or `podman`).
Both engines build the same Dockerfile into an OCI image and accept the same `pull`, `build`, `run`, `cp`
and `inspect` arguments. The only difference is that podman doesn't take `--progress`. Image references are
fully qualified (`docker.io/library/...`) so podman never prompts for a short-name registry. The engine used
is recorded in `environment.json` and `summary.json`.

## D11: Harbor CLI probe
The `harbor.exe` launcher can be blocked by endpoint policy ("Access is denied"). Preflight verifies the CLI
through its declared entry point, `harbor.cli.main:app`, using the venv interpreter. The launcher's status is
recorded separately.

## D12: `less` in the baseline image
The first real run (`runs/20261206T074252Z-5ae03f99`) failed: 24 `test_echo_via_pager[...-less]` cases got empty
pager output because `python:3.14-slim` doesn't include `less`. Click's CI (`ubuntu-latest`) does include it, so the
environment was incomplete; Click itself isn't broken. The image installs `less` instead of excluding those tests or
changing Click. The failed run is kept as evidence.

## D13: Phase 1 runs in WSL; `scripts/wsl.sh` bridges from Windows
Docker Engine is only available in WSL Ubuntu, and `harbor.exe` is blocked on Windows. `scripts/wsl.sh` copies the
checkout into WSL without deleting anything and runs commands there. No Windows security control is bypassed.

## D14: Repository metadata in `[metadata]`
Harbor 0.25 `TaskConfig.metadata` is `dict[str, Any]`, so `base_commit`, `repository_url`, `license` and the others
go there. There's no `[task]` section, so Harbor's `task_name` is the directory name (= task ID). Keys Harbor doesn't
define are rejected (G02).

## D15: Shared verifier container
Harbor runs the verifier in the agent's container unless `[verifier.environment]` is set. NOP and Oracle need the
verifier to see the agent's changes to `/app`, so the default is kept (see the limitations in `architecture.md`).

## D16: Independent claim/raw reconciliation
The in-container verifier records exact per-test outcomes with a pytest plugin. The host trusts none of it: outcomes
are derived again from raw JUnit XML (Phase 0 showed JUnit-derived IDs match collected IDs exactly, 2459/2459) and
the reward is recomputed by a separate implementation.

## D17: PASS_TO_PASS = tests that passed in the verified Phase 0 run
There are 2434 of them. The baseline's 24 Windows-only skips and 1 xfail are excluded rather than counted as passing;
Click's default `-m 'not stress'` deselection is kept.

## D18: Feature tests access the new API inside the test body
This keeps collection clean on the baseline (G10 rejects collection errors). Absence of the feature then shows up as
a call-phase failure, for example `AttributeError: pluralize`.

## D19: Bug found by the first real run (kept as evidence)
`runs/20261206T082416Z-305cd924` failed G17 because the in-container verifier stripped the leading space of
`git status --porcelain` output, so the host read `rc/click/utils.py`. I fixed both sides and added a regression
test. The re-run (`runs/20261206T082832Z-2d5a4750`) passes all 18 gates.

## D20: Repository intelligence reads git objects, not the working tree
`CommitSnapshot` reads only `git ls-tree`/`git cat-file` of the verified SHA, so uncommitted or untracked local
changes can't influence the index. This is covered by a unit test.

## D21: Stdlib `ast` only; confirmed vs. heuristic relations
The engine doesn't use an external analysis framework, graph DB or vector DB. Name resolution through imports and
explicit re-exports (`from .core import Context as Context`) is `confirmed_static`. Everything else is labelled
heuristic or left unresolved; 6142 references were left unresolved in the real index, and none were guessed.

## D22: Duplicate definitions
For `@overload` stubs plus the implementation, the plain ID goes to the runtime definition. Stubs get `qualname@line`
and are only retrieved when requested explicitly.

## D23: Cache key covers every immutable input, including the extractor source hash
Retrieval code is excluded from the hash, so changing it doesn't rebuild the index. Changing an extractor did produce
a real cache miss (`b8979442…` became `cafcb8cc…` after the node-ID split fix). Invalid caches are quarantined,
not deleted.

## D24: Node IDs split before the parameter bracket
The first real index left 2 of 2459 node IDs unmapped: their parameters contain `::`
(`[\x1b[1;38:2::255:0:0m]`). After the fix all 2459 map.

## D25: Context budget shares
In the first real retrievals, symbols used the whole budget, so bundles had no tests or documentation. The budget is
now split 50/5/25/20 (symbols/related/tests/docs), with leftovers returned to symbols. An explicitly requested
symbol may use the full budget. Tests are ranked by focus (fewer associated symbols) and name match.

## D26: One provider protocol, stdlib transport
The client speaks OpenAI-compatible Chat Completions over `urllib`, with no SDK dependency. The provider actually
used is OpenRouter's free router (`openrouter/free`), which currently resolves to a model with a `:free` lane. The
previous `particle-ai/particle-1:free` fixed model and the briefly tested Experiential gateway are no longer selected.
The Experiential key stays in `.env` but is unused; the OpenRouter key stays in `LLM_API_KEY`.

## D27: Reasoning budget
The first real run (`runs/20261206T095153Z-a8e72543`, stopped) returned empty replies because the model spent all
8000 output tokens on hidden reasoning. `reasoning_effort = "low"` with exclusion and a larger output budget fixed
that run, and the client reports this condition explicitly. A later OpenRouter/free trial still exhausted the
constrained profile's 2,500-token specification budget and failed reference generation under the standard profile;
see [prototype status](prototype-status.md) for the sealed runs. The free route passed a minimal structured probe and
did not return a rate-limit error during these attempts.

## D28: Sandbox pre-checks before Harbor
Generated tests and patches are first run in the Phase 0 image with `--network none`, so model mistakes are found in
seconds rather than minutes of Harbor runs. Only the Phase 1 verifier decides `MECHANICAL_PASS`.

## D29: Test-first with context isolation
Spec → tests (no solution) → freeze → solution (no tests). Repairs disclose failing test IDs and messages only, and
every disclosure is recorded. A test correction can only happen before freezing, or as a new revision.

## D30: Bounded edits instead of model-written diffs
The model returns exact `search`/`replace` or `create` operations. Deterministic code applies them in a temporary
worktree and produces the patch with `git diff`, so the patch always applies to the baseline by construction.

## D31: G18 leakage heuristic excludes interface declarations
In real run `runs/20261206T095930Z-766e0d10`, two sandbox-verified candidates were rejected because `instruction.md`
contained patch lines such as `force_posix: bool = False,`. Those lines are parameter declarations of the required
public interface, which the requirements must state, so they are not leaks. The heuristic now skips decorator,
signature-header, class-header and parameter-declaration lines. Implementation lines, including one-line function
bodies, are still checked. Replaying the corrected check on that run's recorded evidence found no leaks. The
REJECTED records stay as they are; the candidates were not revived.

## D32: Experiential gateway was tested but not adopted
The gateway catalogue mapped the old particle model and supported `gpt-6-luna`, but its smoke call returned HTTP 402
`card_required` before inference. Per the user's instruction, no retry was attempted and the project returned to
OpenRouter's `openrouter/free` router. The smoke succeeded with `usage.cost=0`.

## D33: Requested generation count means fully verified tasks
The CLI `generate --count N` completes only when N automatically generated candidates reach `VERIFIED`. Mechanical
passes, pending audits, rejected candidates, and development fixtures have separate counts. A budget-limited run is
sealed as incomplete and can be resumed.

## D34: Mutation testing is an additional acceptance policy
AST mutations are targeted to changed implementation lines and run in the existing Docker sandbox. Mutation score
is `KILLED / (KILLED + SURVIVED)`; invalid, unresolved, timeout, and environment-error mutants do not enter the
denominator. Mutation remains distinct from G01–G18 and is only a publication prerequisite when configured as
required.

## D35: Reports and exports consume sealed evidence
Reporting reads and verifies source manifests, records run IDs and manifest hashes, and writes a separate sealed
report run. Publication revalidates package identity and every configured mandatory evidence gate, then exports only
generated `VERIFIED` packages. Fixtures and pending work are excluded.

## D36: WSL owns execution artifacts
The Windows checkout is the editable source; WSL owns the runtime environment, baseline/repository clones, caches,
and run evidence. `scripts/wsl.sh` syncs code without deleting or replacing WSL-owned data or credentials.
