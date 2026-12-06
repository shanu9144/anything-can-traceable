# Anything Can Traceable

A traceable coding-task factory for the Innodata AI Hackathon, Track 1. It targets [Click](https://github.com/pallets/click) and packages tasks for Harbor 0.25.x.

## Prototype status

Phases 0–4 are implemented. Phase 4 adds a standalone, read-only semantic auditor. The prototype has not yet met the final generation target: no automatically generated task has passed mechanical verification, and five valid generated tasks remain outstanding.

| Demonstration | Recorded result |
|---|---|
| Click 8.5.1 baseline | Verified at `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` |
| Positive development fixture | `MECHANICAL_PASS`; NOP 0.0, Oracle 1.0; all G01–G18 pass |
| Negative development fixture | `MECHANICAL_FAIL`; G12 and G13 fail; audit blocked before any model request |
| Real positive-fixture audit | `PENDING_AUDIT`; local `qwen3.5:4b` returned malformed dimension IDs twice |
| Latest generation attempt | Incomplete: 0 of 1 requested tasks reached mechanical pass |

The real audit used the same model identity as generation (`SAME_MODEL`) with a fresh context; it was not cross-model review. See [prototype status](docs/prototype-status.md) for run IDs, evidence paths, test results, and limitations. The system never treats fixtures as generated submissions or lets an AI audit override a mechanical failure.

## What the project does

1. **Establishes a reproducible baseline.** Acquires a pinned upstream commit, builds an isolated container, runs its test suite, and seals the result with a SHA-256 manifest.
2. **Builds task packages.** Uses the Harbor task format and validates package metadata, instructions, tests, and solution artifacts.
3. **Verifies tasks mechanically.** Runs Harbor NOP and Oracle trials, reconciles per-test outcomes independently, and evaluates gates G01–G18.
4. **Indexes repository intelligence.** Extracts deterministic source, test, documentation, and upstream signals from the verified baseline.
5. **Generates candidate tasks.** Uses bounded model calls and isolated sandbox checks. A candidate only passes the mechanical stage through the existing verifier.
6. **Audits eligible tasks.** Checks mechanical evidence first, then asks a model to review a bounded evidence context. Audit requests and outcomes are stored in a separate sealed run.

For details, see [architecture](docs/architecture.md), [requirements](docs/requirements.md), and [decisions](docs/decisions.md).

## Requirements

- Python 3.11 or newer.
- Git.
- Docker or Podman with Linux containers for baseline execution, sandboxing, and Harbor verification.
- Harbor 0.25.x for real task verification.
- A configured OpenAI-compatible model endpoint for generation or semantic auditing. Ollama is supported. Model calls are optional for baseline, indexing, packaging, and tests.

The repository includes a [Dev Container](.devcontainer/devcontainer.json) with Python and Docker-in-Docker. On Windows, the tested Docker/Harbor workflow runs in WSL Ubuntu; use the scripts under `scripts/` to sync and invoke the WSL environment.

## Install

In Linux or WSL, from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev,harbor]"
cp config.example.toml config.toml
```

On Windows PowerShell, create the environment with `py -3.13 -m venv .venv`, then install with `\.venv\Scripts\python.exe -m pip install -e ".[dev,harbor]"`.

Edit `config.toml` for the local repository paths, container engine, baseline run, and model settings. Keep API credentials in environment variables or an ignored `.env` file; never place secrets in TOML, task packages, or evidence. `.env.example` shows the variable names used by the prototype.

The checked-in `configs/click-8.5.1.toml` is the project-specific prototype configuration. It references local baseline and cache paths; use `config.example.toml` to set up a fresh checkout. Repository-intelligence commands default to this project config. Pass `--config config.toml` only after setting `[verification].baseline_run` to a verified Phase 0 run in that config.

## Common commands

Run commands from the repository root with the project environment active:

```bash
# Environment check
python -m anything_can_traceable preflight --json

# Establish and verify the configured upstream baseline
python -m anything_can_traceable baseline verify --config config.toml

# Build and validate a Harbor task package
python -m anything_can_traceable task build --spec fixtures/dev/fixture-001/spec.toml --baseline-run runs/<baseline-run> --out build/tasks
python -m anything_can_traceable task validate --task build/tasks/dev-fixture-001 --baseline-run runs/<baseline-run>

# Verify evidence integrity
python -m anything_can_traceable evidence verify --run runs/<run-id>

# Index and inspect the verified baseline
python -m anything_can_traceable repo index
python -m anything_can_traceable repo inspect --symbol click.Context
python -m anything_can_traceable repo context --query "parameter validation"

# Generate candidates (completion requires a candidate to pass all existing checks)
python -m anything_can_traceable generate --config config.toml --count 1

# Semantically audit a mechanically verified run
python -m anything_can_traceable audit --config config.toml --run runs/<verification-run>

# Run unit tests
python -m pytest -q -p no:cacheprovider
```

The CLI is also installed as `anything-can-traceable`. Run `python -m anything_can_traceable --help` for all commands.

### Demonstrations

The development fixtures exercise infrastructure and are not generated submission tasks. Build them and run the real Phase 1 integration in Linux/WSL with Docker and Harbor available:

```bash
bash scripts/phase1_integration.sh
```

The positive fixture should pass; the deliberately incorrect Oracle fixture should fail. To audit an existing verification run:

```bash
python -m anything_can_traceable audit --config config.toml --run runs/<verification-run>
```

The command skips AI execution if the verdict, gates, package hash, baseline evidence, reconciliation, or source manifest fails eligibility. An unavailable or malformed model result stays pending.

## Evidence and integrity

Each run is written beneath `runs/<run-id>/` and sealed with a manifest. Verification runs preserve the task package, mechanical verdict, gate results, agent reconciliations, and hashes. Audit runs are separate and include the source run reference, bounded context, redacted LLM call records, structured response, decision, and their own manifest.

A manifest detects changed, missing, or unexpected files. It supports traceability but does not independently prove that a recorded command executed. Model responses are untrusted input; deterministic validation and the orchestrator set the final decision.

## Submission hygiene

Local environments, credentials, downloaded repositories, caches, generated runs, build outputs, and test artifacts are excluded by `.gitignore`. Do not commit `.env`, `config.toml`, `.venv/`, `runs/`, `repositories/`, `cache/`, or `build/`. Keep source code, tests, fixtures, scripts, example configuration, and project documentation in the submission.

## Known limitations

- Phase 3 has not produced a generated task that passes the existing feature tests, the full 2,434-test pass-to-pass set, and Harbor NOP/Oracle verification.
- The observed `qwen3.5:4b` generator is inconsistent at implementing Click changes. The real positive-fixture audit also returned invalid structured output, so it remains pending.
- The current audit configuration uses the same model identity as generation. Configure a different model to demonstrate cross-model review.
- Semantic novelty is a review signal, not proof. A `VERIFIED` audit decision does not itself publish a task.
- The complete local test run had two Harbor package-validation failures because Harbor was not importable in that Windows environment; see [prototype status](docs/prototype-status.md).
